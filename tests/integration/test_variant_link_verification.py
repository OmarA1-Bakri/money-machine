"""Verify isolated fixture links through the released A08 publication handoff."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4, uuid5

import pytest
from sqlalchemy import select, update

from money_machine.application import variant_link_verification as link_probe
from money_machine.application.fixture_provider import restore_probe
from money_machine.application.variant_build_evidence import SNAPSHOT
from money_machine.domain.enums import JobStatus
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.persistence import tables as t
from tests.integration.test_variant_handoff import (
    ReleasedVariant,
    _dispatch,  # pyright: ignore[reportPrivateUsage]
    _event,  # pyright: ignore[reportPrivateUsage]
    _publication,  # pyright: ignore[reportPrivateUsage]
)
from tests.integration.test_variant_handoff import (
    claimed_qa as claimed_qa,
)
from tests.integration.test_variant_handoff import (
    claimed_variant as claimed_variant,
)
from tests.integration.test_variant_handoff import (
    released_variant as released_variant,
)
from tests.integration.test_variant_handoff import (
    verified_claim as verified_claim,
)

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from money_machine.application.variant_build_dispatch import VerifiedVariantBuildCompletion
    from money_machine.integrations.notion.domain import NotionPage
    from money_machine.integrations.notion.fixture_adapter import FixtureNotionAdapter


@pytest.fixture
async def pending_publication(
    released_variant: ReleasedVariant, session_factory: async_sessionmaker[AsyncSession]
) -> UUID:
    async with session_factory.begin() as session:
        (job_id,) = await _dispatch(session, released_variant)
        return job_id


async def _database(session: AsyncSession) -> list[object]:
    return [
        (await session.execute(select(model.__table__).order_by(model.id))).all()
        for model in (
            t.Job,
            t.JobDependency,
            t.Event,
            t.AgentRun,
            t.WorkflowRun,
            t.Product,
            t.NotionBuild,
            t.Artifact,
            t.ProductVariant,
            t.AssetLink,
        )
    ]


def _evidence(released: ReleasedVariant) -> dict[str, bytes]:
    return {
        str(path.relative_to(released.evidence_root)): path.read_bytes()
        for path in released.evidence_root.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("ready", [False, True])
async def test_reads_every_fixture_link_twice_without_writes(
    ready: bool,
    pending_publication: UUID,
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    if ready:
        async with session_factory.begin() as session:
            await promote_due_jobs(session, now=released.released_at)
    evidence = _evidence(released)

    async with session_factory.begin() as session:
        before = await _database(session)
        job = await session.get_one(t.Job, pending_publication)
        assert job.status == (JobStatus.READY if ready else JobStatus.PENDING)
        first = await link_probe.verify_simulation_variant_links(
            session, job_id=pending_publication, evidence_root=released.evidence_root
        )
        second = await link_probe.verify_simulation_variant_links(
            session, job_id=pending_publication, evidence_root=released.evidence_root
        )
        assert first == second

    async with session_factory() as session:
        assert await _database(session) == before
        saved_links = await session.execute(
            select(t.AssetLink.variant_id, t.AssetLink.link_reference)
        )
        fingerprints = {variant_id: reference for variant_id, reference in saved_links.tuples()}

    assert _evidence(released) == evidence
    assert first.job_id == pending_publication
    assert first.parent_job_id == released.job_id
    assert first.workflow_id == released.workflow_id
    assert first.product_id == released.product_id
    assert first.agent_run_id == released.agent_run_id
    assert first.build_result_id == released.build_result_id
    assert first.spec_id == released.spec.spec_id
    assert first.spec_version == released.spec.version
    assert first.artifact_id == released.artifact_id
    assert first.build_version > 0
    assert first.manifest_sha256 == sha256(released.artifact_path.read_bytes()).hexdigest()
    assert len(first.variants) > 1
    assert tuple(row.variant_id for row in first.variants) == tuple(
        uuid5(released.build_result_id, f"variant:{token.name}")
        for token in released.spec.palette_tokens
    )
    assert {row.variant_id: row.link_fingerprint for row in first.variants} == fingerprints
    assert len(set(fingerprints.values())) == len(first.variants)
    assert "notion.site" not in repr(first)


@pytest.mark.parametrize(
    "fault", ["pin", "event", "dependency", "status", "mode", "fingerprint", "bytes", "missing_job"]
)
async def test_rejects_altered_committed_handoff_or_evidence(
    fault: str,
    pending_publication: UUID,
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    private_value = "https://fixture.notion.site/private-evidence"
    async with session_factory.begin() as session:
        job, event, dependency = await _publication(session, released)
        if fault == "pin":
            # ORM comparisons equate True with 1. Force the distinct JSON type to disk.
            await session.execute(
                update(t.Job)
                .where(t.Job.id == job.id)
                .values(input={**job.input, "spec_version": True})
            )
        elif fault == "event":
            # Events are append-only. A conflicting event can be linked by payload alone.
            alias = _event(
                released, dedupe_key=f"variant-probe-test:{event.id}", aggregate_id=uuid4()
            )
            alias.job_id = None
            alias.agent_run_id = None
            alias.payload = {"artifact_id": str(released.artifact_id), "private": private_value}
            session.add(alias)
        elif fault == "dependency":
            dependency.satisfied_at = None
        elif fault == "status":
            job.status = JobStatus.RUNNING
        elif fault == "mode":
            job.allowed_mode = "live"
        elif fault == "fingerprint":
            link = (
                await session.scalars(select(t.AssetLink).order_by(t.AssetLink.id).limit(1))
            ).one()
            link.link_reference = private_value
        elif fault == "bytes":
            snapshot = released.artifact_path.with_name(SNAPSHOT)
            snapshot.write_bytes(snapshot.read_bytes() + private_value.encode())

    job_id = uuid4() if fault == "missing_job" else pending_publication
    evidence = _evidence(released)
    async with session_factory.begin() as session:
        before = await _database(session)
        with pytest.raises(link_probe.VariantLinkVerificationError) as caught:
            await link_probe.verify_simulation_variant_links(
                session, job_id=job_id, evidence_root=released.evidence_root
            )
        assert private_value not in str(caught.value)
        assert caught.value.__suppress_context__
    async with session_factory() as session:
        assert await _database(session) == before
    assert _evidence(released) == evidence


@pytest.mark.parametrize("fault", ["url", "flag", "alias", "mutation", "private_error"])
async def test_fails_closed_when_disposable_fixture_probe_disagrees(
    fault: str,
    pending_publication: UUID,
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_value = "https://fixture.notion.site/private-fixture-error"

    def altered_probe(data: bytes) -> FixtureNotionAdapter:
        probe = restore_probe(data)
        for page in probe.pages.values():
            if page.is_published:
                if fault == "url":
                    page.public_url = private_value
                elif fault == "flag":
                    page.search_indexing = True

        duplicate = probe.duplicate_page

        async def altered_duplicate(page_id: str) -> NotionPage:
            if fault == "alias":
                return probe.pages[page_id]
            if fault == "private_error":
                raise ValueError(private_value)
            copy = await duplicate(page_id)
            if fault == "mutation":
                probe.pages[page_id].title = private_value
            return copy

        monkeypatch.setattr(probe, "duplicate_page", altered_duplicate)
        return probe

    monkeypatch.setattr(link_probe, "restore_probe", altered_probe)
    evidence = _evidence(released_variant)
    async with session_factory.begin() as session:
        before = await _database(session)
        with pytest.raises(link_probe.VariantLinkVerificationError) as caught:
            await link_probe.verify_simulation_variant_links(
                session, job_id=pending_publication, evidence_root=released_variant.evidence_root
            )
        assert private_value not in str(caught.value)
        assert caught.value.__suppress_context__
    async with session_factory() as session:
        assert await _database(session) == before
    assert _evidence(released_variant) == evidence


async def test_rejects_snapshot_changed_after_completion_readback(
    pending_publication: UUID,
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual_verify = link_probe.verify_variant_build_completion
    snapshot = released_variant.artifact_path.with_name(SNAPSHOT)
    altered_bytes = snapshot.read_bytes() + b" "
    checks = []

    async def replace_after_readback(
        session: AsyncSession,
        *,
        job: t.Job,
        payload: dict[str, object],
        occurred_at: datetime,
        evidence_root: Path,
    ) -> VerifiedVariantBuildCompletion:
        result = await actual_verify(
            session, job=job, payload=payload, occurred_at=occurred_at, evidence_root=evidence_root
        )
        snapshot.write_bytes(altered_bytes)
        checks.append(result.build_result_id)
        return result

    monkeypatch.setattr(link_probe, "verify_variant_build_completion", replace_after_readback)
    async with session_factory.begin() as session:
        before = await _database(session)
        with pytest.raises(link_probe.VariantLinkVerificationError):
            await link_probe.verify_simulation_variant_links(
                session, job_id=pending_publication, evidence_root=released_variant.evidence_root
            )
    assert checks == [released_variant.build_result_id]
    assert snapshot.read_bytes() == altered_bytes
    async with session_factory() as session:
        assert await _database(session) == before
