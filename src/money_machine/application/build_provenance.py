"""Inspect durable product build lineage for an attributed listing version."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.config.settings import AgentCommissioningState
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, JobStatus, SideEffectClass
from money_machine.domain.services.publication_attribution import ListingVersionIdentity
from money_machine.persistence import tables as t
from money_machine.persistence.tables import A07RunExecutionContext


class BuildProvenanceReason(StrEnum):
    """Evidence boundary reached while tracing the persisted build."""

    VERSION_MISSING = "VERSION_MISSING"
    VERSION_MISMATCH = "VERSION_MISMATCH"
    PACKAGE_MISMATCH = "PACKAGE_MISMATCH"
    QA_MISSING = "QA_MISSING"
    QA_MISMATCH = "QA_MISMATCH"
    BUILD_MISMATCH = "BUILD_MISMATCH"
    JOB_MISMATCH = "JOB_MISMATCH"
    RUN_MISSING = "RUN_MISSING"
    RUN_LINK_MISSING = "RUN_LINK_MISSING"
    RUN_MISMATCH = "RUN_MISMATCH"
    FIXTURE_EXECUTION = "FIXTURE_EXECUTION"
    MANUAL_EXECUTION = "MANUAL_EXECUTION"
    MOCK_EXECUTION = "MOCK_EXECUTION"
    UNSUPPORTED_EXECUTION = "UNSUPPORTED_EXECUTION"
    DELIVERY_MISSING = "DELIVERY_MISSING"
    DELIVERY_MISMATCH = "DELIVERY_MISMATCH"
    NON_LIVE_JOB = "NON_LIVE_JOB"
    COMMISSIONING_EVIDENCE_MISSING = "COMMISSIONING_EVIDENCE_MISSING"
    COMMISSIONING_EVIDENCE_MISMATCH = "COMMISSIONING_EVIDENCE_MISMATCH"
    COMMISSIONING_CHECKS_BYPASSED = "COMMISSIONING_CHECKS_BYPASSED"
    START_EVIDENCE_MISSING = "START_EVIDENCE_MISSING"
    START_EVIDENCE_INVALID = "START_EVIDENCE_INVALID"
    EXECUTION_UNATTESTED = "EXECUTION_UNATTESTED"


@dataclass(frozen=True, slots=True)
class PersistedBuildLineage:
    """Resolved database identities, current configuration and durable start evidence.

    ``allowed_mode`` and ``commissioning_state`` are the *current* job ceiling and
    database definition state. They are displayed separately and never decide
    authority, because both can change after a run started.

    ``agent_run_id`` is the saved producer link. For a legacy build with no link, the
    unique eligible run supplies historical diagnostics only. Its identity is not
    attributed to the build.

    ``start_evidence`` is the A07 execution context persisted before the run executed.
    ``historical_commissioning_state`` and ``historical_allowed_mode`` are
    read from that immutable context. They are ``None`` when the context is absent or
    unusable: unknown is not evidence of commissioning, and the current configuration
    must not fill the gap.
    """

    identity: ListingVersionIdentity
    job_id: UUID
    agent_run_id: UUID | None
    agent_definition_id: UUID
    delivery_artifact_ids: tuple[UUID, ...]
    qa_completed_at: datetime
    version_created_at: datetime
    allowed_mode: AutonomyMode
    commissioning_state: AgentCommissioningState
    start_evidence: A07RunExecutionContext | None
    historical_commissioning_state: AgentCommissioningState | None
    historical_allowed_mode: AutonomyMode | None


@dataclass(frozen=True, slots=True)
class BuildProvenanceInspection:
    """The reason provenance is insufficient and the structural lineage, when resolved."""

    reason: BuildProvenanceReason
    lineage: PersistedBuildLineage | None = None


async def inspect_build_provenance(
    session: AsyncSession, identity: ListingVersionIdentity
) -> BuildProvenanceInspection:
    """Trace a PRIMARY Notion build through its A07 ProductBuildJob and leased run.

    Read persisted columns with autoflush disabled. The package digest is matched to
    the immutable listing row. The build, its run, the QA-covered delivery producer and
    each delivery artifact must all be complete by the saved QA verdict. Delivery
    membership comes from the listing and QA relations.

    Run attribution requires the saved producer link to identify the sole eligible
    run. Legacy builds with no link retain diagnostics under ``RUN_LINK_MISSING``.
    For a linked run, authority depends on the recorded A07 start context. The current
    job ceiling and agent definition state are returned for display. Even a fully
    commissioned, gated, live-ceiling start context is
    only ``EXECUTION_UNATTESTED``: no durable evidence of the run's actual effects
    exists, so it cannot establish that live execution happened.
    """
    version, listing, qa, build, job = (
        t.ListingVersion,
        t.EtsyListing,
        t.QaResult,
        t.NotionBuild,
        t.Job,
    )
    product, spec, workflow = t.Product, t.ProductSpec, t.WorkflowRun
    row = (
        await session.execute(
            select(
                and_(
                    version.listing_id == identity.listing_id,
                    listing.product_id == identity.product_id,
                    version.product_id == identity.product_id,
                    version.spec_id == identity.spec_id,
                    version.listing_version == identity.listing_version,
                    product.shop_id == listing.shop_id,
                ).label("version_matches"),
                version.package_sha256,
                version.qa_result_id,
                qa.completed_at.label("qa_completed_at"),
                version.created_at.label("version_created_at"),
                and_(qa.outcome == "PASS", qa.completed_at <= version.created_at).label(
                    "qa_passes"
                ),
                and_(
                    build.id == identity.build_id,
                    build.build_kind == "PRIMARY",
                    build.variant_id.is_(None),
                    build.build_version == identity.build_version,
                    build.product_id == identity.product_id,
                    build.spec_id == identity.spec_id,
                    build.completed_at >= build.created_at,
                    build.completed_at <= qa.completed_at,
                ).label("build_matches"),
                build.completed_at,
                build.agent_run_id,
                and_(
                    job.job_type == "ProductBuildJob",
                    job.owner_agent_id == "A07",
                    job.status == JobStatus.SUCCEEDED,
                    job.side_effect_class == SideEffectClass.EXTERNAL_WRITE,
                    job.object_type == "products",
                    job.object_id == identity.product_id,
                    job.workflow_id == spec.workflow_id,
                    workflow.shop_id == listing.shop_id,
                ).label("job_matches"),
                job.id.label("job_id"),
                job.workflow_id,
                job.attempt,
                job.allowed_mode,
                select(t.AgentRun.id).where(t.AgentRun.job_id == job.id).exists().label("has_runs"),
            )
            .select_from(version)
            .join(listing, listing.id == version.listing_id)
            .join(product, product.id == version.product_id)
            .join(spec, spec.id == version.spec_id)
            .outerjoin(qa, qa.id == version.qa_result_id)
            .outerjoin(build, build.id == qa.build_id)
            .outerjoin(job, job.id == build.job_id)
            .outerjoin(workflow, workflow.id == job.workflow_id)
            .where(version.id == identity.listing_version_id)
            .execution_options(autoflush=False)
        )
    ).one_or_none()
    if row is None:
        return BuildProvenanceInspection(BuildProvenanceReason.VERSION_MISSING)
    if not row.version_matches:
        return BuildProvenanceInspection(BuildProvenanceReason.VERSION_MISMATCH)
    if row.package_sha256 != identity.package_sha256:
        return BuildProvenanceInspection(BuildProvenanceReason.PACKAGE_MISMATCH)
    if row.qa_result_id is None:
        return BuildProvenanceInspection(BuildProvenanceReason.QA_MISSING)
    if row.qa_result_id != identity.qa_result_id or not row.qa_passes:
        return BuildProvenanceInspection(BuildProvenanceReason.QA_MISMATCH)
    if not row.build_matches:
        return BuildProvenanceInspection(BuildProvenanceReason.BUILD_MISMATCH)
    if not row.has_runs:
        reason = (
            BuildProvenanceReason.RUN_MISSING
            if row.job_matches
            else BuildProvenanceReason.JOB_MISMATCH
        )
        return BuildProvenanceInspection(reason)

    run, definition = t.AgentRun, t.AgentDefinition
    runs = (
        await session.execute(
            select(
                run.id,
                run.output,
                run.model,
                run.execution_context,
                definition.id.label("definition_id"),
                definition.commissioning_state,
                and_(
                    run.agent_id == "A07",
                    run.job_attempt == row.attempt,
                    run.lease_owner != "",
                    run.completed_at >= row.completed_at,
                    run.started_at <= row.completed_at,
                    run.completed_at <= row.qa_completed_at,
                ).label("run_matches"),
            )
            .join(definition, definition.id == run.agent_definition_id)
            .where(
                run.job_id == row.job_id,
                run.status == AgentRunStatus.SUCCESS,
                or_(run.job_attempt == row.attempt, run.job_attempt.is_(None)),
            )
            .limit(2)
            .execution_options(autoflush=False)
        )
    ).all()
    if len(runs) != 1 or (row.agent_run_id is not None and runs[0].id != row.agent_run_id):
        reason = (
            BuildProvenanceReason.RUN_MISMATCH
            if row.job_matches
            else BuildProvenanceReason.JOB_MISMATCH
        )
        return BuildProvenanceInspection(reason)
    agent = runs[0]
    if not isinstance(agent.output, dict):
        return BuildProvenanceInspection(BuildProvenanceReason.UNSUPPORTED_EXECUTION)
    excluded = _excluded_execution(agent.output.get("execution_kind"), agent.model)
    if excluded is not None:
        return BuildProvenanceInspection(excluded)
    if not row.job_matches:
        return BuildProvenanceInspection(BuildProvenanceReason.JOB_MISMATCH)
    if not agent.run_matches:
        return BuildProvenanceInspection(BuildProvenanceReason.RUN_MISMATCH)

    deliveries = await _delivery_membership(session, identity, row.workflow_id, row.qa_completed_at)
    if isinstance(deliveries, BuildProvenanceReason):
        return BuildProvenanceInspection(deliveries)

    mode = AutonomyMode(row.allowed_mode)
    commissioning_state = AgentCommissioningState(agent.commissioning_state)
    reason, start_evidence = _authority_boundary(agent.execution_context)
    if row.agent_run_id is None:
        reason = BuildProvenanceReason.RUN_LINK_MISSING
    return BuildProvenanceInspection(
        reason,
        PersistedBuildLineage(
            identity=identity,
            job_id=row.job_id,
            agent_run_id=row.agent_run_id,
            agent_definition_id=agent.definition_id,
            delivery_artifact_ids=deliveries,
            qa_completed_at=row.qa_completed_at,
            version_created_at=row.version_created_at,
            allowed_mode=mode,
            commissioning_state=commissioning_state,
            start_evidence=start_evidence,
            historical_commissioning_state=_historical_state(start_evidence),
            historical_allowed_mode=(
                start_evidence.allowed_mode_ceiling if start_evidence is not None else None
            ),
        ),
    )


def _authority_boundary(
    raw_context: object,
) -> tuple[BuildProvenanceReason, A07RunExecutionContext | None]:
    """Classify the durable A07 start context without consulting current configuration.

    A NULL context is unknown, never retrospectively commissioned. Malformed or forged
    JSON is refused. A valid context must have been captured under a live ceiling with
    the commissioning gate applied, both recorded commissioning states equal and
    COMMISSIONED, and both evidence digests present and equal before it can support a
    determination. Even then the result is ``EXECUTION_UNATTESTED``: start evidence is
    an authorization record, not proof that live effects occurred.
    """
    if raw_context is None:
        return BuildProvenanceReason.START_EVIDENCE_MISSING, None
    try:
        context = A07RunExecutionContext.model_validate(raw_context)
    except ValidationError:
        return BuildProvenanceReason.START_EVIDENCE_INVALID, None
    if context.allowed_mode_ceiling != AutonomyMode.LIVE:
        return BuildProvenanceReason.NON_LIVE_JOB, context
    if not context.commissioning_checks_applied:
        return BuildProvenanceReason.COMMISSIONING_CHECKS_BYPASSED, context
    if (
        not context.commissioning_agrees
        or context.registry_commissioning_state != context.database_commissioning_state
    ):
        return BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISMATCH, context
    if (
        context.registry_commissioning_state != AgentCommissioningState.COMMISSIONED
        or context.database_commissioning_state != AgentCommissioningState.COMMISSIONED
    ):
        return BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISSING, context
    if (
        context.registry_commissioning_evidence_sha256 is None
        or context.database_commissioning_evidence_sha256 is None
    ):
        return BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISSING, context
    if (
        context.registry_commissioning_evidence_sha256
        != context.database_commissioning_evidence_sha256
    ):
        return BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISMATCH, context
    return BuildProvenanceReason.EXECUTION_UNATTESTED, context


def _historical_state(
    context: A07RunExecutionContext | None,
) -> AgentCommissioningState | None:
    """The recorded start state, or ``None`` when start evidence is absent or disagrees."""
    if context is None or (
        context.registry_commissioning_state != context.database_commissioning_state
    ):
        return None
    return context.registry_commissioning_state


def _excluded_execution(kind: object, model: str | None) -> BuildProvenanceReason | None:
    if kind == "deterministic_fixture_library":
        return BuildProvenanceReason.FIXTURE_EXECUTION
    if kind == "operator_assisted_codex_session":
        return BuildProvenanceReason.MANUAL_EXECUTION
    if model and model.casefold().startswith(("fake", "mock")):
        return BuildProvenanceReason.MOCK_EXECUTION
    if kind is not None:
        return BuildProvenanceReason.UNSUPPORTED_EXECUTION
    return None


async def _delivery_membership(
    session: AsyncSession,
    identity: ListingVersionIdentity,
    workflow_id: UUID,
    qa_completed_at: datetime,
) -> tuple[UUID, ...] | BuildProvenanceReason:
    member, checked, artifact = t.ListingVersionArtifact, t.QaResultArtifact, t.Artifact
    rows = (
        await session.execute(
            select(
                member.artifact_id,
                member.role,
                and_(
                    checked.id.is_not(None),
                    artifact.media_type == "application/pdf",
                    artifact.byte_size > 0,
                    artifact.created_at >= t.AgentRun.started_at,
                    artifact.created_at <= qa_completed_at,
                    t.AgentRun.job_id == artifact.producing_job_id,
                    t.AgentRun.completed_at <= qa_completed_at,
                    t.AgentRun.status == AgentRunStatus.SUCCESS,
                    t.Job.workflow_id == workflow_id,
                    t.Job.status == JobStatus.SUCCEEDED,
                ).label("linked"),
            )
            .join(artifact, artifact.id == member.artifact_id)
            .join(t.AgentRun, t.AgentRun.id == artifact.producing_agent_run_id)
            .join(t.Job, t.Job.id == artifact.producing_job_id)
            .outerjoin(
                checked,
                and_(
                    checked.artifact_id == member.artifact_id,
                    checked.qa_result_id == identity.qa_result_id,
                ),
            )
            .where(
                member.listing_version_id == identity.listing_version_id,
                member.role.in_(("delivery_pdf", "free_gift_pdf")),
            )
            .order_by(member.role, member.ordinal)
            .execution_options(autoflush=False)
        )
    ).all()
    if not any(row.role == "delivery_pdf" for row in rows):
        return BuildProvenanceReason.DELIVERY_MISSING
    if not all(row.linked for row in rows):
        return BuildProvenanceReason.DELIVERY_MISMATCH
    return tuple(row.artifact_id for row in rows)
