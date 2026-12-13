"""Inspect durable product build lineage for an attributed listing version."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.config.settings import AgentCommissioningState
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, JobStatus, SideEffectClass
from money_machine.domain.services.publication_attribution import ListingVersionIdentity
from money_machine.persistence import tables as t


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
    RUN_MISMATCH = "RUN_MISMATCH"
    FIXTURE_EXECUTION = "FIXTURE_EXECUTION"
    MANUAL_EXECUTION = "MANUAL_EXECUTION"
    MOCK_EXECUTION = "MOCK_EXECUTION"
    UNSUPPORTED_EXECUTION = "UNSUPPORTED_EXECUTION"
    DELIVERY_MISSING = "DELIVERY_MISSING"
    DELIVERY_MISMATCH = "DELIVERY_MISMATCH"
    NON_LIVE_JOB = "NON_LIVE_JOB"
    COMMISSIONING_EVIDENCE_MISSING = "COMMISSIONING_EVIDENCE_MISSING"
    EXECUTION_UNATTESTED = "EXECUTION_UNATTESTED"


@dataclass(frozen=True, slots=True)
class PersistedBuildLineage:
    """Resolved database identities, job mode ceiling and current commissioning state."""

    identity: ListingVersionIdentity
    job_id: UUID
    agent_run_id: UUID
    agent_definition_id: UUID
    delivery_artifact_ids: tuple[UUID, ...]
    qa_completed_at: datetime
    version_created_at: datetime
    allowed_mode: AutonomyMode
    commissioning_state: AgentCommissioningState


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
    membership comes from the listing and QA relations. The schema stores job permission
    and current commissioning references, but lacks an attestation of the run's actual
    mode or commissioning at execution.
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
                definition.id.label("definition_id"),
                definition.commissioning_state,
                definition.commissioning_evidence,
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
    if len(runs) != 1:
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
    if mode != AutonomyMode.LIVE:
        reason = BuildProvenanceReason.NON_LIVE_JOB
    elif (
        commissioning_state != AgentCommissioningState.COMMISSIONED
        or not agent.commissioning_evidence
    ):
        reason = BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISSING
    else:
        reason = BuildProvenanceReason.EXECUTION_UNATTESTED
    return BuildProvenanceInspection(
        reason,
        PersistedBuildLineage(
            identity=identity,
            job_id=row.job_id,
            agent_run_id=agent.id,
            agent_definition_id=agent.definition_id,
            delivery_artifact_ids=deliveries,
            qa_completed_at=row.qa_completed_at,
            version_created_at=row.version_created_at,
            allowed_mode=mode,
            commissioning_state=commissioning_state,
        ),
    )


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
