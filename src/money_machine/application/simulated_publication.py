"""Bind an isolated preflight to a run-local Etsy fixture draft."""

import os
import stat
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.application.fixture_run import FixtureDraftTransport
from money_machine.application.simulated_delivery_package import (
    _canonical_run,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.integrations.etsy.draft_client import DraftLedger, DraftSpec, EtsyDraftClient
from money_machine.integrations.storage.local import (
    _ensure_dirs,  # pyright: ignore[reportPrivateUsage]
    _open_dir,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.persistence import tables as t


def fixture_draft_id(run_id: UUID, version_id: UUID) -> int:
    return uuid5(run_id, str(version_id)).int % 10**15 + 1


async def bind_fixture_draft(
    session: AsyncSession,
    *,
    run_id: UUID,
    parent: t.Job,
    evidence_root: Path,
) -> str:
    """Bind only the verified simulation preflight's locked fixture listing."""
    if parent.job_type != "SimulationPreflight" or parent.allowed_mode != "simulation":
        raise ValueError("expected simulation preflight")
    workflow = await session.get_one(
        t.WorkflowRun, parent.workflow_id, populate_existing=True, with_for_update=True
    )
    shop = await session.get_one(
        t.Shop, workflow.shop_id, populate_existing=True, with_for_update=True
    )
    version = await session.get_one(t.ListingVersion, parent.object_id)
    listing = await session.get_one(t.EtsyListing, version.listing_id)
    spec = await session.get_one(t.ProductSpec, version.spec_id)
    numeric = run_id.int % 10**15 + 1
    if (
        shop.name != f"fixture:{run_id}"
        or shop.provider_shop_id != str(numeric)
        or shop.connection_state != "UNCONNECTED"
        or not shop.active
        or listing.shop_id != shop.id
        or listing.listing_state != "DRAFT"
        or listing.provider_listing_id is not None
        or listing.published_at is not None
        or listing.deactivated_at is not None
        or spec.workflow_id != workflow.id
        or spec.product_id != version.product_id
    ):
        raise ValueError("expected a fresh fixture draft")
    await _export_pdf(session, run_id, parent, version, evidence_root.resolve(strict=True))
    directory = evidence_root / str(run_id) / str(version.id)
    ledger = directory / "draft-ledger"
    ledger.mkdir(parents=True, exist_ok=True, mode=0o700)
    synthetic_id = fixture_draft_id(run_id, version.id)
    transport = FixtureDraftTransport(directory, synthetic_id)
    client = EtsyDraftClient(transport, DraftLedger(ledger))
    draft = client.create_draft(
        DraftSpec(
            product_id=version.product_id,
            spec_version=spec.version,
            shop_id=numeric,
            title=version.title,
            description=f"Simulation package {version.package_sha256}",
            price=str(version.price),
            quantity=version.quantity,
            who_made="i_did",
            when_made="2020_2026",
            taxonomy_id=2078,
        )
    )
    if draft.listing_id != synthetic_id or draft.state != "draft" or not draft.ready:
        raise ValueError("unexpected fixture draft receipt")
    provider_listing_id = str(draft.listing_id)
    listing.provider_listing_id = provider_listing_id
    return provider_listing_id


def _read_pdf(directory: int, name: str, source: t.Artifact) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != source.byte_size:
            raise ValueError("invalid fixture PDF file")
        data = stream.read(source.byte_size + 1)
    if len(data) != source.byte_size or sha256(data).hexdigest() != source.sha256:
        raise ValueError("fixture PDF bytes changed")
    return data


def _copy_pdf(root: Path, run_id: UUID, source: t.Artifact) -> Path:
    relative = Path(source.storage_reference)
    if relative.is_absolute() or len(relative.parts) != 2 or relative.name != "readme.pdf":
        raise ValueError("invalid delivery reference")
    directory = _open_dir(root, relative.parent.parts)
    try:
        data = _read_pdf(directory, relative.name, source)
    finally:
        os.close(directory)
    parts = (str(run_id), "e2e")
    _ensure_dirs(root, parts)
    directory = _open_dir(root, parts)
    try:
        name = "delivery.pdf"
        fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=directory)
        with os.fdopen(fd, "w+b") as stream:
            stream.write(data)
            stream.seek(0)
            if stream.read(len(data) + 1) != data:
                raise ValueError("fixture PDF copy mismatch")
            with suppress(FileExistsError):
                os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=directory)
        if _read_pdf(directory, name, source) != data:
            raise ValueError("fixture PDF copy mismatch")
    finally:
        os.close(directory)
    return root.joinpath(*parts, name)


async def _export_pdf(
    session: AsyncSession, run_id: UUID, parent: t.Job, version: t.ListingVersion, root: Path
) -> None:
    """Export the verified member without adding another output to the sealed render job."""
    source = (
        await session.scalars(
            select(t.Artifact)
            .join(t.ListingVersionArtifact)
            .join(t.QaResultArtifact, t.QaResultArtifact.artifact_id == t.Artifact.id)
            .where(
                t.ListingVersionArtifact.listing_version_id == version.id,
                t.ListingVersionArtifact.role == "delivery_pdf",
                t.ListingVersionArtifact.ordinal == 0,
                t.QaResultArtifact.qa_result_id == version.qa_result_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
    ).one()
    render = await session.get_one(t.AgentRun, source.producing_agent_run_id)
    producer = await session.get_one(t.Job, source.producing_job_id)
    if (
        render.job_id != producer.id
        or producer.object_id != version.product_id
        or producer.workflow_id != parent.workflow_id
        or producer.input.get("package_sha256") != version.package_sha256
        or render.output.get("sha256") != source.sha256
        or source.media_type != "application/pdf"
        or source.logical_role != "delivery_pdf"
    ):
        raise ValueError("fixture PDF provenance mismatch")
    identity = uuid5(run_id, f"delivery:{source.id}")
    job_id = uuid5(identity, "export")
    when = parent.scheduled_at
    job = t.Job(
        id=job_id,
        workflow_id=parent.workflow_id,
        object_type="products",
        object_id=version.product_id,
        job_type="SimulationEvidenceExport",
        owner_agent_id="A08",
        status="SUCCEEDED",
        allowed_mode="simulation",
        attempt=1,
        max_attempts=1,
        success_contract={},
        scheduled_at=when,
        created_at=when,
        updated_at=when,
        idempotency_key=str(job_id),
        side_effect_class="NONE",
        retry_class="NEVER",
        input={
            "run_id": str(run_id),
            "preflight_job_id": str(parent.id),
            "listing_version_id": str(version.id),
            "package_sha256": version.package_sha256,
            "source_artifact_id": str(source.id),
            "source_job_id": str(producer.id),
            "source_run_id": str(render.id),
        },
    )
    export = await _canonical_run(
        session, render, "A08", uuid5(identity, "run"), job_id, when, version.package_sha256
    )
    path = _copy_pdf(root, run_id, source)
    export.output = {
        "execution_kind": "deterministic_fixture_library",
        "artifact_id": str(identity),
        "sha256": source.sha256,
        "byte_size": source.byte_size,
    }
    for row in (
        job,
        export,
        t.Artifact(
            id=identity,
            logical_role=f"fixture:{run_id}:{path.name}",
            media_type=source.media_type,
            sha256=source.sha256,
            byte_size=source.byte_size,
            storage_reference=str(path),
            producing_job_id=job_id,
            producing_agent_run_id=export.id,
            retention_class="fixture_evidence",
            sensitivity=source.sensitivity,
            created_at=when,
        ),
    ):
        session.add(row)
        await session.flush()
    session.add_all(
        [
            t.Asset(
                id=uuid5(identity, "asset"),
                product_id=version.product_id,
                artifact_id=identity,
                asset_role="delivery_pdf",
                ordinal=0,
                created_at=when,
            ),
            t.ArtifactLineage(
                id=uuid5(identity, "lineage"), artifact_id=identity, parent_artifact_id=source.id
            ),
        ]
    )
    await session.flush()
