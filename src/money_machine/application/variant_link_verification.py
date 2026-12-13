"""Observe fixture delivery links for an exact, unclaimed A08 publication handoff."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid5

from sqlalchemy import or_, select
from sqlalchemy.exc import NoResultFound

from money_machine.agents.implementations.notion_progress import ProviderFailure
from money_machine.application.build_dispatch import strict_json_equal
from money_machine.application.fixture_provider import COLLECTION_TYPES, encode, restore_probe
from money_machine.application.variant_build_dispatch import verify_variant_build_completion
from money_machine.application.variant_build_evidence import (
    MANIFEST_PREFIX,
    SNAPSHOT,
    fingerprint,
    read_local,
    read_object,
)
from money_machine.domain.enums import AutonomyMode, JobStatus
from money_machine.domain.events import EventName
from money_machine.orchestration.successor_factory import SuccessorFactory
from money_machine.orchestration.variant_successor import (
    completion_payload,
    validate_publish_input,
    variant_publish_input,
    variant_publish_key,
    variants_completed_key,
)
from money_machine.persistence import tables as t

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.orchestration.variant_successor import VariantPublishPin


_PUBLISH_JOB = "VariantPublishJob"


class VariantLinkVerificationError(ValueError):
    """An exact simulation fixture observation could not be established."""


@dataclass(frozen=True, slots=True)
class FixtureVariantLinkObservation:
    """Fingerprint and observed behavior for one fixture delivery target."""

    variant_id: UUID
    link_fingerprint: str
    fixture_url_shape_accepted: Literal[True] = True
    duplicate_as_template_enabled: Literal[True] = True
    search_indexing_disabled: Literal[True] = True
    fixture_duplicate_created: Literal[True] = True


@dataclass(frozen=True, slots=True)
class SimulationVariantLinkVerification:
    """Observations bound to one stored A08 handoff and fixture manifest."""

    job_id: UUID
    parent_job_id: UUID
    workflow_id: UUID
    product_id: UUID
    agent_run_id: UUID
    build_result_id: UUID
    build_version: int
    spec_id: UUID
    spec_version: int
    artifact_id: UUID
    manifest_sha256: str
    variants: tuple[FixtureVariantLinkObservation, ...]


async def _require_handoff(
    session: AsyncSession, successor: t.Job, parent: t.Job, pin: VariantPublishPin
) -> dict[str, object]:
    expected_id = SuccessorFactory._derive_successor_job_id(  # pyright: ignore[reportPrivateUsage]
        workflow_id=parent.workflow_id, parent_job_id=parent.id, job_type=_PUBLISH_JOB
    )
    job_key = variant_publish_key(workflow_id=parent.workflow_id, parent_job_id=parent.id)
    if (
        successor.id != expected_id
        or successor.job_type != _PUBLISH_JOB
        or successor.status not in (JobStatus.PENDING, JobStatus.READY)
        or successor.allowed_mode != AutonomyMode.SIMULATION
        or successor.owner_agent_id != "A08"
        or successor.object_type != "products"
        or successor.object_id != parent.object_id
        or successor.workflow_id != parent.workflow_id
        or successor.success_contract != {"output_model": "AgentResult"}
        or successor.side_effect_class != "EXTERNAL_WRITE"
        or successor.retry_class != "RECONCILE_FIRST"
        or successor.attempt != 0
        or successor.max_attempts != 3
        or successor.lease_owner is not None
        or successor.lease_expires_at is not None
        or successor.heartbeat_at is not None
        or successor.idempotency_key != job_key
        or successor.scheduled_at != parent.updated_at
        or await session.scalar(
            select(t.AgentRun.id).where(t.AgentRun.job_id == successor.id).limit(1)
        )
        is not None
    ):
        raise VariantLinkVerificationError("publication job is outside the fixture probe scope")

    payload = completion_payload(
        agent_run_id=pin.agent_run_id,
        build_result_id=pin.build_result_id,
        artifact_id=pin.artifact_id,
    )
    event_key = variants_completed_key(job_id=parent.id, workflow_id=parent.workflow_id)
    events = (
        await session.scalars(
            select(t.Event)
            .where(
                or_(
                    t.Event.dedupe_key == event_key,
                    (t.Event.event_name == EventName.VARIANTS_COMPLETED)
                    & or_(
                        t.Event.job_id == parent.id,
                        (t.Event.aggregate_type == "Job") & (t.Event.aggregate_id == parent.id),
                        t.Event.agent_run_id == pin.agent_run_id,
                        (t.Event.aggregate_type == "products")
                        & (t.Event.aggregate_id == parent.object_id),
                        t.Event.payload["agent_run_id"].astext == str(pin.agent_run_id),
                        t.Event.payload["build_result_id"].astext == str(pin.build_result_id),
                        t.Event.payload["artifact_id"].astext == str(pin.artifact_id),
                    ),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    dependencies = (
        await session.scalars(
            select(t.JobDependency)
            .where(t.JobDependency.job_id == successor.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(events) != 1 or len(dependencies) != 1:
        raise VariantLinkVerificationError("publication requires one exact event and dependency")
    (event,) = events
    (dependency,) = dependencies
    if (
        event.event_name != EventName.VARIANTS_COMPLETED
        or event.dedupe_key != event_key
        or event.aggregate_type != "Job"
        or event.aggregate_id != parent.id
        or event.job_id != parent.id
        or event.workflow_id != parent.workflow_id
        or event.agent_run_id != pin.agent_run_id
        or event.occurred_at != parent.updated_at
        or not strict_json_equal(event.payload, payload)
        or dependency.depends_on_job_id != parent.id
        or dependency.satisfied_at != event.occurred_at
    ):
        raise VariantLinkVerificationError("publication requires one exact event and dependency")

    aliases = select(t.Job.id).where(
        t.Job.id != successor.id,
        t.Job.job_type == _PUBLISH_JOB,
        or_(
            t.Job.input["parent_job_id"].astext == str(parent.id),
            t.Job.input["agent_run_id"].astext == str(pin.agent_run_id),
            t.Job.input["build_result_id"].astext == str(pin.build_result_id),
            t.Job.input["artifact_id"].astext == str(pin.artifact_id),
            t.Job.input["spec_id"].astext == str(pin.spec_id),
            (t.Job.workflow_id == successor.workflow_id)
            & t.Job.input["parent_job_id"].astext.is_(None),
            select(t.JobDependency.id)
            .where(
                t.JobDependency.job_id == t.Job.id,
                t.JobDependency.depends_on_job_id == parent.id,
            )
            .exists(),
        ),
    )
    if await session.scalar(aliases.limit(1)) is not None:
        raise VariantLinkVerificationError("publication has conflicting fixture lineage")

    return payload


def _fixture_snapshot(root: Path, parent_id: UUID, run_id: UUID, artifact: t.Artifact) -> bytes:
    directory = root / "a08-variants" / str(parent_id)
    manifest_path = directory / f"{MANIFEST_PREFIX}{run_id}.json"
    if directory.resolve() != directory or artifact.storage_reference != str(manifest_path):
        raise VariantLinkVerificationError("fixture manifest is outside its evidence directory")
    manifest = read_local(manifest_path)
    if fingerprint(manifest) != {"sha256": artifact.sha256, "byte_size": artifact.byte_size}:
        raise VariantLinkVerificationError("fixture manifest changed during link verification")
    files = read_object(manifest).get("files")
    snapshot = read_local(directory / SNAPSHOT)
    if not isinstance(files, dict) or not strict_json_equal(
        files.get(SNAPSHOT), fingerprint(snapshot)
    ):
        raise VariantLinkVerificationError("fixture snapshot changed during link verification")
    return snapshot


async def _observe_fixture_link(
    snapshot: bytes, page_id: str, variant_id: UUID
) -> FixtureVariantLinkObservation:
    # Restore each target separately. The adapter shallow-copies properties and creates
    # page metadata only. Every scratch adapter is discarded after one duplicate.
    probe = restore_probe(snapshot)
    collections = {name: getattr(probe, name) for name in COLLECTION_TYPES}
    before = encode(collections)
    original_ids = set(probe.pages)
    page = await probe.inspect_page(page_id)
    url = f"https://fixture.notion.site/{page_id}"
    if (
        page.id != page_id
        or page.is_published is not True
        or page.duplicate_as_template is not True
        or page.search_indexing is not False
        or page.public_url != url
        or await probe.get_public_url(page_id) != url
        or await probe.verify_stranger_access(url) is not True
    ):
        raise VariantLinkVerificationError(
            "fixture page does not represent the expected delivery link"
        )

    duplicate = await probe.duplicate_page(page_id)
    expected = replace(
        page,
        id=duplicate.id,
        title=f"{page.title} (Copy)",
        is_published=False,
        public_url=None,
        created_at=duplicate.created_at,
        updated_at=duplicate.updated_at,
    )
    if (
        not duplicate.id
        or duplicate.id in original_ids
        or set(probe.pages) != original_ids | {duplicate.id}
        or probe.pages.get(duplicate.id) is not duplicate
        or duplicate.properties is page.properties
        or not strict_json_equal(encode(duplicate), encode(expected))
    ):
        raise VariantLinkVerificationError("fixture did not create the expected scratch duplicate")

    unchanged_pages = {key: value for key, value in probe.pages.items() if key != duplicate.id}
    after = encode(
        {**{name: getattr(probe, name) for name in COLLECTION_TYPES}, "pages": unchanged_pages}
    )
    if not strict_json_equal(before, after):
        raise VariantLinkVerificationError("fixture duplication changed the restored snapshot")
    return FixtureVariantLinkObservation(
        variant_id=variant_id, link_fingerprint="sha256:" + sha256(url.encode()).hexdigest()
    )


async def verify_simulation_variant_links(
    session: AsyncSession, *, job_id: UUID, evidence_root: Path
) -> SimulationVariantLinkVerification:
    """Read back settled fingerprints and exercise fixture URL shape and metadata copies.

    This observation uses disposable in-memory fixtures. It makes no claim about
    live navigation, customer access, search indexing, or copying real page content.
    """
    try:
        with session.no_autoflush:
            return await _verify(session, job_id, evidence_root.resolve())
    except (
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        NoResultFound,
        OSError,
        ProviderFailure,
        RuntimeError,
    ):
        # Parsing and adapter failures can carry provider values or local paths.
        raise VariantLinkVerificationError(
            "simulation variant links could not be verified"
        ) from None


async def _verify(
    session: AsyncSession, job_id: UUID, root: Path
) -> SimulationVariantLinkVerification:
    candidate = await session.get_one(t.Job, job_id, populate_existing=True)
    pin = validate_publish_input(candidate.input)
    # Match dispatch lock order, then refresh the publication after obtaining its lock.
    parent = await session.get_one(
        t.Job, pin.parent_job_id, populate_existing=True, with_for_update=True
    )
    successor = await session.get_one(t.Job, job_id, populate_existing=True, with_for_update=True)
    if validate_publish_input(successor.input) != pin:
        raise VariantLinkVerificationError("publication pins changed during verification")
    payload = await _require_handoff(session, successor, parent, pin)
    build = await session.get_one(t.NotionBuild, pin.build_result_id, populate_existing=True)
    artifact = await session.get_one(t.Artifact, pin.artifact_id, populate_existing=True)
    completion = await verify_variant_build_completion(
        session, job=parent, payload=payload, occurred_at=parent.updated_at, evidence_root=root
    )
    spec = completion.spec
    if (
        (completion.job_id, completion.build_result_id, completion.artifact_id)
        != (parent.id, build.id, artifact.id)
        or spec.product_id != successor.object_id
        or spec.workflow_id != successor.workflow_id
        or not strict_json_equal(
            successor.input,
            variant_publish_input(spec=spec, parent_job_id=parent.id, payload=payload),
        )
    ):
        raise VariantLinkVerificationError("publication pins disagree with the stored build")

    # Completion readback already requires the exact persisted variant rows and link
    # fingerprints and refreshes the build and artifact above. Re-bind the bytes
    # used by this fixture exercise before making any further awaited calls.
    snapshot = _fixture_snapshot(root, parent.id, completion.agent_run_id, artifact)
    references = build.provider_object_references
    page_ids = tuple(
        references[f"variant_page_{index}"] for index in range(1, len(spec.palette_tokens) + 1)
    )
    if (
        not page_ids
        or any(type(page_id) is not str or not page_id for page_id in page_ids)
        or len(set(page_ids)) != len(page_ids)
        or references["page_id"] in page_ids
    ):
        raise VariantLinkVerificationError("build does not identify distinct fixture variant pages")

    variants: list[FixtureVariantLinkObservation] = []
    for page_id, token in zip(page_ids, spec.palette_tokens, strict=True):
        variant_id = uuid5(build.id, f"variant:{token.name}")
        variants.append(await _observe_fixture_link(snapshot, page_id, variant_id))
    return SimulationVariantLinkVerification(
        job_id=successor.id,
        parent_job_id=parent.id,
        workflow_id=successor.workflow_id,
        product_id=successor.object_id,
        agent_run_id=completion.agent_run_id,
        build_result_id=build.id,
        build_version=build.build_version,
        spec_id=spec.spec_id,
        spec_version=spec.version,
        artifact_id=artifact.id,
        manifest_sha256=artifact.sha256,
        variants=tuple(variants),
    )
