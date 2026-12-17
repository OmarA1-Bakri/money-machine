"""Observe fixture delivery links for an exact, unclaimed A08 publication handoff."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from json import dumps
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid5

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import aliased

from money_machine.agents.implementations.notion_fact_ledger import (
    ObservedFixtureProduct,
    read_observed_fixture_product,
)
from money_machine.agents.implementations.notion_progress import ProviderFailure
from money_machine.agents.implementations.simulated_product_qa import (
    _parse_checkpoint as parse_aesthetics_evidence,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.application.build_dispatch import strict_json_equal
from money_machine.application.fixture_provider import COLLECTION_TYPES, encode, restore_probe
from money_machine.application.variant_build_dispatch import verify_variant_build_completion
from money_machine.application.variant_build_evidence import (
    CHECKPOINT,
    MANIFEST_PREFIX,
    SNAPSHOT,
    fingerprint,
    read_local,
    read_object,
)
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, JobStatus, SideEffectClass
from money_machine.domain.events import EventName
from money_machine.domain.models.portfolio import IncidentResult
from money_machine.domain.models.product_spec import ProductSpec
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
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.orchestration.variant_successor import VariantPublishPin


_PUBLISH_JOB = "VariantPublishJob"
_OBSERVATION_FAILURES = (
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
    NoResultFound,
    OSError,
    ProviderFailure,
    RuntimeError,
)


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


@dataclass(frozen=True, slots=True)
class _VerifiedFixture:
    links: SimulationVariantLinkVerification
    spec: ProductSpec
    page_ids: tuple[str, ...]
    snapshot: bytes
    checkpoint_path: Path
    checkpoint_fingerprint: object


@dataclass(frozen=True, slots=True)
class SimulationIncidentLinkVerification:
    """A fresh fixture observation tied to the persisted incident resolution."""

    incident_id: UUID
    affected_link_id: UUID
    resolution_job_id: UUID
    resolution_run_id: UUID
    resolution_result_id: UUID
    resolved_at: datetime
    publication_job_id: UUID
    build_result_id: UUID
    manifest_sha256: str
    link: FixtureVariantLinkObservation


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


def _fixture_snapshot(
    root: Path, parent_id: UUID, run_id: UUID, artifact: t.Artifact
) -> tuple[bytes, Path, object]:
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
    return snapshot, directory / CHECKPOINT, files.get(CHECKPOINT)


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
    return (await _verify_fixture(session, job_id, evidence_root)).links


async def _verify_fixture(
    session: AsyncSession, job_id: UUID, evidence_root: Path
) -> _VerifiedFixture:
    try:
        with session.no_autoflush:
            return await _verify(session, job_id, evidence_root.resolve())
    except _OBSERVATION_FAILURES:
        # Parsing and adapter failures can carry provider values or local paths.
        raise VariantLinkVerificationError(
            "simulation variant links could not be verified"
        ) from None


async def verify_simulation_delivery_source(
    session: AsyncSession, *, job_id: UUID, evidence_root: Path
) -> tuple[SimulationVariantLinkVerification, ObservedFixtureProduct]:
    try:
        with session.no_autoflush:
            fixture = await _verify(session, job_id, evidence_root.resolve(), delivery=True)
        checkpoint = read_local(fixture.checkpoint_path)
        if not strict_json_equal(fixture.checkpoint_fingerprint, fingerprint(checkpoint)):
            raise VariantLinkVerificationError("fixture checkpoint changed during verification")
        observed = read_observed_fixture_product(
            restore_probe(fixture.snapshot),
            parse_aesthetics_evidence(checkpoint),
            fixture.spec,
            fixture.page_ids,
        )
        return fixture.links, observed
    except _OBSERVATION_FAILURES:
        raise VariantLinkVerificationError(
            "simulation delivery source could not be verified"
        ) from None


async def _verify(
    session: AsyncSession,
    job_id: UUID,
    root: Path,
    *,
    target_variant_id: UUID | None = None,
    delivery: bool = False,
) -> _VerifiedFixture:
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
    if delivery:
        await session.get_one(
            t.Artifact,
            UUID(parent.input["artifact_id"]),
            populate_existing=True,
            with_for_update={"read": True},
        )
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
    snapshot, checkpoint_path, checkpoint_fingerprint = _fixture_snapshot(
        root, parent.id, completion.agent_run_id, artifact
    )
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
        if target_variant_id is None or variant_id == target_variant_id:
            variants.append(await _observe_fixture_link(snapshot, page_id, variant_id))
    if not variants:
        raise VariantLinkVerificationError("affected variant is outside the settled build")
    links = SimulationVariantLinkVerification(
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
    return _VerifiedFixture(
        links, spec, page_ids, snapshot, checkpoint_path, checkpoint_fingerprint
    )


async def verify_simulation_incident_link(
    session: AsyncSession, *, incident_id: UUID, publication_job_id: UUID, evidence_root: Path
) -> SimulationIncidentLinkVerification:
    """Exercise the exact affected fixture link after reading its stored resolution.

    The resolved A09 result identifies the target. Each invocation then reads
    the settled fixture bytes and exercises that link in a fresh scratch adapter.
    """
    try:
        with session.no_autoflush:
            return await _verify_incident(session, incident_id, publication_job_id, evidence_root)
    except _OBSERVATION_FAILURES:
        raise VariantLinkVerificationError(
            "simulation incident link could not be verified"
        ) from None


async def _verify_incident(
    session: AsyncSession, incident_id: UUID, publication_job_id: UUID, evidence_root: Path
) -> SimulationIncidentLinkVerification:
    opener = aliased(t.Job)
    statement = (
        select(t.Incident, t.WorkflowRun, opener, t.Job, t.AgentRun, t.AssetLink)
        .select_from(t.Incident)
        .join(t.WorkflowRun, t.WorkflowRun.id == t.Incident.workflow_id)
        .join(opener, opener.id == t.Incident.opened_by_job_id)
        .join(t.Job, t.Job.id == t.Incident.resolved_by_job_id)
        .join(
            t.AgentRun,
            and_(t.AgentRun.job_id == t.Job.id, t.AgentRun.job_attempt == t.Job.attempt),
        )
        .join(t.AssetLink, t.AssetLink.id == t.Incident.affected_object_id)
        .where(t.Incident.id == incident_id)
        .execution_options(populate_existing=True)
        .limit(2)
    )
    rows = (await session.execute(statement)).tuples().all()
    if len(rows) != 1:
        raise VariantLinkVerificationError("incident requires one resolution run for its attempt")
    incident, workflow, opening, job, run, affected = rows[0]

    def resolution_state(
        row: tuple[t.Incident, t.WorkflowRun, t.Job, t.Job, t.AgentRun, t.AssetLink],
    ) -> tuple[object, ...]:
        return tuple(
            getattr(record, column.key) for record in row for column in record.__table__.columns
        )

    initial = resolution_state(rows[0])
    if (
        incident.incident_type != "BROKEN_LINK"
        or incident.incident_state != "RESOLVED"
        or incident.affected_object_type != "asset_links"
        or incident.resolved_at is None
        or incident.resolved_at < incident.opened_at
        or incident.resolved_by_job_id is None
        or incident.workflow_id is None
    ):
        raise VariantLinkVerificationError("expected a resolved variant link incident")

    if (
        workflow.shop_id != incident.shop_id
        or opening.workflow_id != workflow.id
        or opening.id == job.id
        or job.workflow_id != workflow.id
        or job.job_type != "LinkVerificationJob"
        or job.owner_agent_id != "A09"
        or job.object_type != "incidents"
        or job.object_id != incident.id
        or job.allowed_mode != AutonomyMode.SIMULATION
        or job.side_effect_class != SideEffectClass.EXTERNAL_READ
        or job.status != JobStatus.SUCCEEDED
        or job.attempt < 1
        or job.success_contract != {"output_model": "IncidentResult"}
        or job.updated_at != incident.resolved_at
    ):
        raise VariantLinkVerificationError("incident does not identify a simulation resolution job")

    if (
        run.agent_id != "A09"
        or run.status != AgentRunStatus.SUCCESS
        or run.error is not None
        or not incident.opened_at <= run.started_at <= incident.resolved_at
        or run.completed_at != incident.resolved_at
    ):
        raise VariantLinkVerificationError("resolution run does not match the incident timeline")

    result = IncidentResult.model_validate_json(dumps(run.output["incident_result"]))
    if (
        result.status != "RESOLVED"
        or job.input.get("resolution_result_id") != str(result.result_id)
        or result.incident_id != incident.id
        or result.incident_type != incident.incident_type
        or result.affected_object_type != incident.affected_object_type
        or result.affected_object_id != incident.affected_object_id
        or result.opening_job_id != incident.opened_by_job_id
        or result.opened_at != incident.opened_at
        or result.resolution_job_id != job.id
        or result.resolved_at != incident.resolved_at
    ):
        raise VariantLinkVerificationError("resolution result does not match the stored incident")

    if affected.variant_id is None:
        raise VariantLinkVerificationError("incident does not identify a variant delivery link")
    verification = (
        await _verify(
            session,
            publication_job_id,
            evidence_root.resolve(),
            target_variant_id=affected.variant_id,
        )
    ).links
    (link,) = verification.variants
    current = (await session.execute(statement)).tuples().all()
    if len(current) != 1 or not strict_json_equal(resolution_state(current[0]), initial):
        raise VariantLinkVerificationError("incident evidence changed during verification")
    if (
        verification.workflow_id != workflow.id
        or verification.build_version != result.affected_version
        or affected.id != uuid5(link.variant_id, "simulation-delivery-link")
        or affected.link_reference != link.link_fingerprint
        or affected.created_at > incident.opened_at
    ):
        raise VariantLinkVerificationError("fresh observation does not match the incident link")
    return SimulationIncidentLinkVerification(
        incident_id=incident.id,
        affected_link_id=affected.id,
        resolution_job_id=job.id,
        resolution_run_id=run.id,
        resolution_result_id=result.result_id,
        resolved_at=incident.resolved_at,
        publication_job_id=verification.job_id,
        build_result_id=verification.build_result_id,
        manifest_sha256=verification.manifest_sha256,
        link=link,
    )
