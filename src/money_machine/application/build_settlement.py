"""Validate and persist the evidence of a leased A07 primary simulation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import exists, or_, select

from money_machine.agents.implementations.notion_product_builder import (
    BUILD_KIND_PRIMARY,
    BUILD_PHASES,
    BUILD_VERSION,
)
from money_machine.agents.implementations.notion_variants import load_variant_checkpoint
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, JobStatus
from money_machine.domain.events import EventName
from money_machine.domain.models._base import (
    ContractModel,
    NonEmptyStr,
    NonNegativeInt,
    PositiveInt,
    Sha256Hex,
    UtcDatetime,
)
from money_machine.domain.models.common import ArtifactReference
from money_machine.domain.models.products import BuildResult
from money_machine.persistence import tables as t

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.domain.models.jobs import AgentResult
    from money_machine.domain.models.product_spec import ProductSpec

ROLLBACK_ERROR_CODE = "SETTLEMENT_ROLLED_BACK"
ROLLBACK_ERROR_MESSAGE = "simulation build completion dispatch rolled back"


class BuildSettlementError(ValueError):
    """A build lacks its current lease or matching simulation evidence."""


class _EvidenceDigest(ContractModel):
    """Byte identity of one immutable local evidence file."""

    byte_size: NonNegativeInt
    sha256: Sha256Hex


class _PinnedBuild(ContractModel):
    """The rolled-back build result that a retry must still be able to prove."""

    result_id: UUID
    artifact_id: UUID
    build_kind: Literal["PRIMARY"]
    build_version: PositiveInt
    checkpoint_names: tuple[NonEmptyStr, ...]
    provider_object_references: dict[str, NonEmptyStr]
    completed_at: UtcDatetime


class _BuildRollbackRecord(ContractModel):
    """Durable pin written beside the failed run that lost its dispatch transaction."""

    job_id: UUID
    job_attempt: NonNegativeInt
    agent_run_id: UUID
    spec_id: UUID
    spec_version: PositiveInt
    build: _PinnedBuild
    manifest: _EvidenceDigest
    times: _EvidenceDigest
    evidence: dict[str, _EvidenceDigest]
    run_started_at: UtcDatetime
    run_failed_at: UtcDatetime


@dataclass(frozen=True, slots=True)
class _VerifiedFile:
    name: str
    byte_size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class _VerifiedBuildEvidence:
    manifest_path: Path
    manifest_sha256: str
    manifest_byte_size: int
    times_path: Path
    times_sha256: str
    times_byte_size: int
    started_at: datetime
    completed_at: datetime
    evidence: tuple[_VerifiedFile, ...]


async def lock_build_lease(
    session: AsyncSession, *, job_id: UUID, worker_id: str, attempt: int
) -> t.Job:
    """Refresh the claim under a write lock before any terminal run change."""
    job = await session.get(t.Job, job_id, populate_existing=True, with_for_update=True)
    if (
        job is None
        or job.status != JobStatus.RUNNING
        or job.lease_owner != worker_id
        or job.attempt != attempt
        or job.job_type != "ProductBuildJob"
        or job.lease_expires_at is None
        or job.lease_expires_at <= datetime.now(UTC)
    ):
        raise BuildSettlementError("simulation build no longer holds its lease and attempt")
    return job


def _parse_build(job: t.Job, run_id: UUID, output: Mapping[str, object]) -> BuildResult:
    if (
        job.job_type != "ProductBuildJob"
        or job.owner_agent_id != "A07"
        or job.allowed_mode != AutonomyMode.SIMULATION
        or job.object_type != "products"
        or job.success_contract != {"output_model": "BuildResult"}
        or job.input.get("mode") != AutonomyMode.SIMULATION
        or output.get("execution_mode") != AutonomyMode.SIMULATION
        or output.get("inference_performed") is not False
    ):
        raise BuildSettlementError("build must have a persisted simulation ceiling and output")
    try:
        build = BuildResult.model_validate_json(json.dumps(output.get("build_result")))
    except (TypeError, ValidationError):
        raise BuildSettlementError("invalid BuildResult in simulation output") from None
    if (
        build.result_id != uuid5(run_id, "primary-build-result")
        or build.workflow_id != job.workflow_id
        or build.product_id != job.object_id
        or str(build.spec_id) != job.input.get("spec_id")
        or build.build_kind != BUILD_KIND_PRIMARY
        or build.build_version != BUILD_VERSION
        or build.checkpoint_names != BUILD_PHASES
        or len(build.artifacts) != 1
    ):
        raise BuildSettlementError("BuildResult does not describe the leased primary build")
    (artifact,) = build.artifacts
    if (
        artifact.artifact_id != uuid5(run_id, "primary-build-manifest")
        or artifact.producing_job_id != job.id
        or artifact.producing_agent_run_id != run_id
        or artifact.logical_role != "primary_build_manifest"
        or artifact.media_type != "application/json"
        or artifact.retention_class != AutonomyMode.SIMULATION
        or artifact.sensitivity != "INTERNAL"
        or artifact.created_at != build.completed_at
        or artifact.parent_artifact_ids
    ):
        raise BuildSettlementError("manifest artifact is not bound to the build job and run")
    return build


def _read_local(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise BuildSettlementError("simulation evidence must be a regular local file")
    try:
        return path.read_bytes()
    except OSError:
        raise BuildSettlementError("simulation evidence could not be read") from None


def _aware_datetime(value: object, name: str) -> datetime:
    if type(value) is not str:
        raise BuildSettlementError(f"run observation {name} must be an ISO datetime")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise BuildSettlementError(f"run observation {name} must be an ISO datetime") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise BuildSettlementError(f"run observation {name} must be timezone-aware")
    return parsed


def _parse_run_times(raw: bytes) -> tuple[datetime, datetime]:
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise BuildSettlementError("run observation is invalid") from None
    if type(payload) is not dict or set(payload) != {"started_at", "completed_at"}:
        raise BuildSettlementError("run observation is invalid")
    started_at = _aware_datetime(payload["started_at"], "start")
    completed_at = _aware_datetime(payload["completed_at"], "completion")
    if completed_at < started_at:
        raise BuildSettlementError("run observation ends before it starts")
    return started_at, completed_at


def _verify_manifest(
    job: t.Job,
    build: BuildResult,
    spec: ProductSpec,
    evidence_root: Path,
    *,
    run_started_at: datetime,
    run_completed_at: datetime,
) -> _VerifiedBuildEvidence:
    from money_machine.application.fixture_product import SPEC_BINDING

    (artifact,) = build.artifacts
    directory = evidence_root.resolve() / str(job.id)
    manifest = directory / f"primary-manifest-{artifact.producing_agent_run_id}.json"
    times = directory / f"primary-run-times-{artifact.producing_agent_run_id}.json"
    if directory.is_symlink() or artifact.storage_reference != str(manifest):
        raise BuildSettlementError("manifest does not use the worker's trusted local directory")
    raw = _read_local(manifest)
    manifest_sha256 = sha256(raw).hexdigest()
    if len(raw) != artifact.byte_size or manifest_sha256 != artifact.sha256:
        raise BuildSettlementError("manifest bytes disagree with their recorded digest")
    times_raw = _read_local(times)
    times_sha256 = sha256(times_raw).hexdigest()
    started_at, completed_at = _parse_run_times(times_raw)
    if artifact.created_at != build.completed_at or build.completed_at != completed_at:
        raise BuildSettlementError(
            "manifest artifact and build completion are not one observed time"
        )
    if not run_started_at <= started_at <= completed_at <= run_completed_at:
        raise BuildSettlementError("build observation is not inside its producing run")
    evidence: list[_VerifiedFile] = []
    for name in ("build-checkpoint.json", "fixture-notion.json", SPEC_BINDING):
        data = _read_local(directory / name)
        evidence.append(
            _VerifiedFile(name=name, byte_size=len(data), sha256=sha256(data).hexdigest())
        )
    evidence.append(
        _VerifiedFile(
            name=times.name,
            byte_size=len(times_raw),
            sha256=times_sha256,
        )
    )
    expected = {
        "execution_mode": AutonomyMode.SIMULATION.value,
        "inference_performed": False,
        "schema_version": 1,
        "producing_job_id": str(job.id),
        "producing_agent_run_id": str(artifact.producing_agent_run_id),
        "parent_job_id": job.input["parent_job_id"],
        "dedupe_result_id": job.input["dedupe_result_id"],
        "workflow_id": str(build.workflow_id),
        "product_id": str(build.product_id),
        "spec_id": str(build.spec_id),
        "spec_version": spec.version,
        "build_kind": build.build_kind,
        "checkpoint_names": list(build.checkpoint_names),
        "files": {
            entry.name: {"byte_size": entry.byte_size, "sha256": entry.sha256} for entry in evidence
        },
    }
    if raw != (json.dumps(expected, sort_keys=True, indent=2) + "\n").encode():
        raise BuildSettlementError("manifest identity or evidence files disagree with the build")
    if (
        _read_local(directory / SPEC_BINDING)
        != (json.dumps(spec.model_dump(mode="json"), sort_keys=True, indent=2) + "\n").encode()
    ):
        raise BuildSettlementError("manifest binds a different product specification")
    checkpoint, _ = load_variant_checkpoint(directory / "build-checkpoint.json")
    if (
        checkpoint.spec_id != str(spec.spec_id)
        or checkpoint.product_id != str(spec.product_id)
        or checkpoint.build_version != build.build_version
        or checkpoint.checkpoint_names != build.checkpoint_names
        or checkpoint.recorded_at > started_at
        or build.provider_object_references
        != {
            "workspace_id": checkpoint.workspace_id,
            "page_id": checkpoint.page_id,
            "shell_block_id": checkpoint.shell_block_id,
        }
    ):
        raise BuildSettlementError("BuildResult disagrees with the completed local checkpoint")
    return _VerifiedBuildEvidence(
        manifest_path=manifest,
        manifest_sha256=manifest_sha256,
        manifest_byte_size=len(raw),
        times_path=times,
        times_sha256=times_sha256,
        times_byte_size=len(times_raw),
        started_at=started_at,
        completed_at=completed_at,
        evidence=tuple(evidence),
    )


def _pinned_build_result(
    job: t.Job,
    spec: ProductSpec,
    run: t.AgentRun,
    record: _BuildRollbackRecord,
    evidence_root: Path,
) -> BuildResult:
    if (
        record.job_id != job.id
        or record.agent_run_id != run.id
        or record.job_attempt != run.job_attempt
        or record.spec_id != spec.spec_id
        or record.spec_version != spec.version
        or record.build.result_id != uuid5(run.id, "primary-build-result")
        or record.build.artifact_id != uuid5(run.id, "primary-build-manifest")
        or record.build.build_kind != "PRIMARY"
        or record.build.build_version != BUILD_VERSION
        or record.build.checkpoint_names != BUILD_PHASES
    ):
        raise BuildSettlementError("recorded build rollback pin does not match its job and run")
    directory = evidence_root.resolve() / str(job.id)
    manifest = directory / f"primary-manifest-{run.id}.json"
    artifact = ArtifactReference(
        artifact_id=record.build.artifact_id,
        logical_role="primary_build_manifest",
        media_type="application/json",
        sha256=record.manifest.sha256,
        byte_size=record.manifest.byte_size,
        storage_reference=str(manifest),
        producing_job_id=job.id,
        producing_agent_run_id=run.id,
        created_at=record.build.completed_at,
        sensitivity="INTERNAL",
        retention_class=AutonomyMode.SIMULATION.value,
        parent_artifact_ids=(),
    )
    return BuildResult(
        result_id=record.build.result_id,
        workflow_id=job.workflow_id,
        product_id=job.object_id,
        spec_id=spec.spec_id,
        build_version=record.build.build_version,
        build_kind=record.build.build_kind,
        artifacts=(artifact,),
        checkpoint_names=record.build.checkpoint_names,
        provider_object_references=record.build.provider_object_references,
        completed_at=record.build.completed_at,
    )


def _verify_pinned_rollback(
    job: t.Job,
    spec: ProductSpec,
    run: t.AgentRun,
    record: _BuildRollbackRecord,
    evidence_root: Path,
    *,
    run_started_at: datetime,
    run_completed_at: datetime,
) -> _VerifiedBuildEvidence:
    """Re-prove every byte that a recorded rollback says was immutable at failure."""
    try:
        build = _pinned_build_result(job, spec, run, record, evidence_root)
        verified = _verify_manifest(
            job,
            build,
            spec,
            evidence_root,
            run_started_at=run_started_at,
            run_completed_at=run_completed_at,
        )
    except BuildSettlementError:
        raise
    except Exception:
        raise BuildSettlementError("recorded build rollback evidence is invalid") from None
    expected_evidence = {
        entry.name: _EvidenceDigest(byte_size=entry.byte_size, sha256=entry.sha256)
        for entry in verified.evidence
    }
    if (
        record.run_started_at != run_started_at
        or record.run_failed_at != run_completed_at
        or record.manifest.sha256 != verified.manifest_sha256
        or record.manifest.byte_size != verified.manifest_byte_size
        or record.times.sha256 != verified.times_sha256
        or record.times.byte_size != verified.times_byte_size
        or record.build.completed_at != verified.completed_at
        or record.evidence != expected_evidence
    ):
        raise BuildSettlementError("recorded build rollback evidence changed after it was pinned")
    return verified


async def verify_prior_build_rollbacks(
    session: AsyncSession,
    *,
    job: t.Job,
    spec: ProductSpec,
    evidence_root: Path,
    current_attempt: int,
) -> tuple[UUID, ...]:
    """Fail closed unless every recorded rollback still proves its immutable evidence.

    Directory discovery cannot prove that no manifest was deleted. The run row's
    pinned record names the exact failed attempt and the digests observed while its
    settlement transaction was rolled back, so a retry can verify the missing bytes
    instead of silently treating them as a first build.
    """
    runs = (
        await session.scalars(
            select(t.AgentRun)
            .where(t.AgentRun.job_id == job.id)
            .order_by(t.AgentRun.started_at, t.AgentRun.id)
        )
    ).all()
    verified: list[UUID] = []
    for run in runs:
        error = run.error
        if not isinstance(error, dict) or error.get("code") != ROLLBACK_ERROR_CODE:
            continue
        attempt = run.job_attempt
        if (
            run.status != AgentRunStatus.FAILURE
            or run.completed_at is None
            or run.agent_id != "A07"
            or attempt is None
            or attempt >= current_attempt
            or run.output
        ):
            raise BuildSettlementError(
                "recorded build rollback is not a failed earlier simulation attempt"
            )
        raw_record = error.get("settlement_rollback")
        if not isinstance(raw_record, dict):
            raise BuildSettlementError("recorded build rollback lacks its durable evidence pin")
        try:
            record = _BuildRollbackRecord.model_validate_json(json.dumps(raw_record))
        except (TypeError, ValidationError):
            raise BuildSettlementError("recorded build rollback evidence pin is invalid") from None
        if record.job_id != job.id or record.agent_run_id != run.id:
            raise BuildSettlementError("recorded build rollback pin names another job or run")
        _verify_pinned_rollback(
            job,
            spec,
            run,
            record,
            evidence_root,
            run_started_at=run.started_at,
            run_completed_at=run.completed_at,
        )
        verified.append(run.id)
    return tuple(verified)


def _artifact_fields(reference: ArtifactReference) -> dict[str, object]:
    return {
        "logical_role": reference.logical_role,
        "media_type": reference.media_type,
        "sha256": reference.sha256,
        "byte_size": reference.byte_size,
        "storage_reference": reference.storage_reference,
        "producing_job_id": reference.producing_job_id,
        "producing_agent_run_id": reference.producing_agent_run_id,
        "created_at": reference.created_at,
        "sensitivity": reference.sensitivity,
        "retention_class": reference.retention_class,
    }


def _completion_payload(build: BuildResult) -> dict[str, object]:
    (manifest,) = build.artifacts
    return {
        "mode": AutonomyMode.SIMULATION.value,
        "agent_run_id": str(manifest.producing_agent_run_id),
        "build_result_id": str(build.result_id),
        "artifact_id": str(manifest.artifact_id),
    }


def _rollback_record(
    *,
    job: t.Job,
    spec: ProductSpec,
    run: t.AgentRun,
    attempt: int,
    build: BuildResult,
    evidence: _VerifiedBuildEvidence,
    failed_at: datetime,
) -> dict[str, object]:
    """Pin the exact evidence a rolled-back dispatch verified before it was lost."""
    (artifact,) = build.artifacts
    record = _BuildRollbackRecord(
        job_id=job.id,
        job_attempt=attempt,
        agent_run_id=run.id,
        spec_id=spec.spec_id,
        spec_version=spec.version,
        build=_PinnedBuild(
            result_id=build.result_id,
            artifact_id=artifact.artifact_id,
            build_kind="PRIMARY",
            build_version=build.build_version,
            checkpoint_names=build.checkpoint_names,
            provider_object_references=build.provider_object_references,
            completed_at=build.completed_at,
        ),
        manifest=_EvidenceDigest(
            byte_size=evidence.manifest_byte_size,
            sha256=evidence.manifest_sha256,
        ),
        times=_EvidenceDigest(
            byte_size=evidence.times_byte_size,
            sha256=evidence.times_sha256,
        ),
        evidence={
            entry.name: _EvidenceDigest(byte_size=entry.byte_size, sha256=entry.sha256)
            for entry in evidence.evidence
        },
        run_started_at=run.started_at,
        run_failed_at=failed_at,
    )
    return record.model_dump(mode="json")


async def stage_primary_build(
    session: AsyncSession,
    *,
    job: t.Job,
    result: AgentResult,
    spec: ProductSpec,
    evidence_root: Path,
) -> dict[str, object]:
    """Stage primary build and artifact rows in the claimed job's terminal transaction."""
    build = _parse_build(job, result.agent_run_id, result.output)
    if result.artifacts != build.artifacts or result.emitted_events:
        raise BuildSettlementError("simulation result must describe only its build artifact")
    run = await session.get(t.AgentRun, result.agent_run_id, populate_existing=True)
    if (
        run is None
        or run.job_id != job.id
        or run.agent_id != "A07"
        or run.status != AgentRunStatus.SUCCESS
        or run.job_attempt != job.attempt
        or not run.lease_owner
        or run.completed_at is None
    ):
        raise BuildSettlementError("simulation result requires its successful leased run")
    await verify_prior_build_rollbacks(
        session,
        job=job,
        spec=spec,
        evidence_root=evidence_root,
        current_attempt=job.attempt,
    )
    evidence = _verify_manifest(
        job,
        build,
        spec,
        evidence_root,
        run_started_at=run.started_at,
        run_completed_at=run.completed_at,
    )
    started_at = evidence.started_at
    if await session.scalar(
        select(t.NotionBuild.id).where(t.NotionBuild.job_id == job.id).limit(1)
    ):
        raise BuildSettlementError("build job already has a persisted Notion build")
    (artifact,) = build.artifacts
    session.add(t.Artifact(id=artifact.artifact_id, **_artifact_fields(artifact)))
    session.add(
        t.NotionBuild(
            id=build.result_id,
            product_id=build.product_id,
            spec_id=build.spec_id,
            job_id=job.id,
            agent_run_id=result.agent_run_id,
            build_kind=build.build_kind,
            build_version=build.build_version,
            checkpoint_names=list(build.checkpoint_names),
            provider_object_references=build.provider_object_references,
            completed_at=build.completed_at,
            created_at=started_at,
        )
    )
    await session.flush()
    return _completion_payload(build)


async def stage_rolled_back_build_dispatch(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    attempt: int,
    lease_expires_at: datetime,
    result: AgentResult,
    run_completed_at: datetime,
    spec: ProductSpec,
    evidence_root: Path,
) -> None:
    """Account for a verified local dispatch failure after its transaction rolled back."""
    from money_machine.application.build_dispatch import load_dispatched_build_spec

    job = await lock_build_lease(session, job_id=job_id, worker_id=worker_id, attempt=attempt)
    if job.lease_expires_at != lease_expires_at:
        raise BuildSettlementError("simulation build lease changed after rollback")
    product = await session.get(t.Product, spec.product_id, with_for_update=True)
    if product is None or await load_dispatched_build_spec(session, job) != spec:
        raise BuildSettlementError("build authorization changed after rollback")

    run = await session.get(
        t.AgentRun, result.agent_run_id, populate_existing=True, with_for_update=True
    )
    execution = run.execution_context if run is not None else None
    if (
        run is None
        or run.job_id != job_id
        or run.agent_id != "A07"
        or run.job_attempt != attempt
        or run.lease_owner != worker_id
        or run.status != "RUNNING"
        or run.completed_at is not None
        or run.output
        or run.error is not None
        or execution is None
        or execution.get("allowed_mode_ceiling") != AutonomyMode.SIMULATION
        or execution.get("commissioning_checks_applied") is not False
    ):
        raise BuildSettlementError("dispatch rollback requires its exact active simulation run")

    await verify_prior_build_rollbacks(
        session,
        job=job,
        spec=spec,
        evidence_root=evidence_root,
        current_attempt=attempt,
    )
    build = _parse_build(job, run.id, result.output)
    evidence = _verify_manifest(
        job,
        build,
        spec,
        evidence_root,
        run_started_at=run.started_at,
        run_completed_at=run_completed_at,
    )
    conflicting_evidence = await session.scalar(
        select(
            or_(
                exists().where(
                    t.AgentRun.job_id == job_id,
                    t.AgentRun.id != run.id,
                    t.AgentRun.status.in_(("RUNNING", AgentRunStatus.SUCCESS)),
                ),
                exists().where(t.NotionBuild.job_id == job_id),
                exists().where(t.Artifact.producing_job_id == job_id),
                exists().where(
                    t.Event.event_name == EventName.BUILD_COMPLETED,
                    or_(t.Event.job_id == job_id, t.Event.aggregate_id == job_id),
                ),
                exists().where(t.JobDependency.depends_on_job_id == job_id),
                exists().where(
                    t.Job.job_type == "ProductQAJob",
                    or_(
                        t.Job.idempotency_key == f"ProductQAJob:{job.workflow_id}:{job_id}",
                        t.Job.input["parent_job_id"].astext == str(job_id),
                    ),
                ),
                exists().where(t.EffectAttempt.job_id == job_id),
                exists().where(t.Receipt.job_id == job_id),
            )
        )
    )
    failed_at = datetime.now(UTC)
    if conflicting_evidence or not run_completed_at <= failed_at < lease_expires_at:
        raise BuildSettlementError("dispatch rollback cannot be safely recorded")

    run.status = AgentRunStatus.FAILURE
    run.completed_at = failed_at
    run.error = {
        "code": ROLLBACK_ERROR_CODE,
        "message": ROLLBACK_ERROR_MESSAGE,
        "settlement_rollback": _rollback_record(
            job=job,
            spec=spec,
            run=run,
            attempt=attempt,
            build=build,
            evidence=evidence,
            failed_at=failed_at,
        ),
    }


async def verify_settled_primary_build(
    session: AsyncSession, *, job: t.Job, payload: dict[str, object]
) -> BuildResult:
    """Require durable build, run and artifact lineage before dispatching QA."""
    if (
        job.status != JobStatus.SUCCEEDED
        or job.lease_owner is not None
        or job.lease_expires_at is not None
    ):
        raise BuildSettlementError("BUILD_COMPLETED requires a successful, released build job")
    raw_run_id = payload.get("agent_run_id")
    try:
        run_id = UUID(raw_run_id) if isinstance(raw_run_id, str) else None
    except ValueError:
        run_id = None
    run = await session.get(t.AgentRun, run_id, populate_existing=True) if run_id else None
    execution = run.execution_context if run is not None else None
    if (
        run is None
        or run.job_id != job.id
        or run.agent_id != "A07"
        or run.status != AgentRunStatus.SUCCESS
        or run.completed_at is None
        or run.job_attempt != job.attempt
        or not run.lease_owner
        or execution is None
        or execution.get("allowed_mode_ceiling") != AutonomyMode.SIMULATION
        or execution.get("commissioning_checks_applied") is not False
    ):
        raise BuildSettlementError("BUILD_COMPLETED requires the successful simulation run")
    build = _parse_build(job, run.id, run.output)
    if payload != _completion_payload(build):
        raise BuildSettlementError("BUILD_COMPLETED payload disagrees with the producing run")
    notion = await session.get(t.NotionBuild, build.result_id, populate_existing=True)
    if notion is None or notion.completed_at is None:
        raise BuildSettlementError("BUILD_COMPLETED requires the exact run-linked Notion build")
    if (
        notion.job_id != job.id
        or notion.agent_run_id != run.id
        or notion.product_id != build.product_id
        or notion.spec_id != build.spec_id
        or notion.variant_id is not None
        or notion.build_kind != build.build_kind
        or notion.build_version != build.build_version
        or notion.checkpoint_names != list(build.checkpoint_names)
        or notion.provider_object_references != build.provider_object_references
        or notion.completed_at != build.completed_at
    ):
        raise BuildSettlementError("BUILD_COMPLETED requires the exact run-linked Notion build")
    if not run.started_at <= notion.created_at <= notion.completed_at <= run.completed_at:
        raise BuildSettlementError("settled build timestamps disagree with its producing run")
    (reference,) = build.artifacts
    artifact = await session.get(t.Artifact, reference.artifact_id, populate_existing=True)
    if artifact is None or any(
        getattr(artifact, field) != value for field, value in _artifact_fields(reference).items()
    ):
        raise BuildSettlementError("BUILD_COMPLETED requires the exact run-linked artifact")
    return build
