"""Stage A08 simulation records in the caller's terminal run transaction."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid5

from pydantic import ValidationError
from sqlalchemy import inspect, or_, select

from money_machine.agents.base import AgentRegistryError, parse_system_prompt_reference
from money_machine.agents.implementations.notion_product_builder import ProductBuildError
from money_machine.agents.prompt_store import PromptStore
from money_machine.agents.registry import AgentRegistry
from money_machine.application.build_dispatch import strict_json_equal
from money_machine.application.build_settlement import (
    BuildSettlementError,
    _artifact_fields,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.application.variant_build_input import (
    VariantBuildInputError,
    load_variant_build_input,
)
from money_machine.application.variant_build_verification import verify_variant_build
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, JobStatus
from money_machine.domain.models.products import BuildResult
from money_machine.observability.agent_runs import (
    _hash_payload,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.persistence import tables as t

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.agents.implementations.simulated_variant_builder import SimulatedVariantBuild
    from money_machine.agents.runtime import AgentRunReceipt
    from money_machine.application.variant_build_input import VariantBuildInput
    from money_machine.domain.models.jobs import AgentResult


class VariantBuildSettlementError(BuildSettlementError):
    """The caller cannot prove a complete settlement for its simulation claim."""


def _require_current_lease(job: t.Job, worker_id: str, attempt: int) -> datetime:
    observed_at = datetime.now(UTC)
    if (
        job.job_type != "VariantBuildJob"
        or job.allowed_mode != AutonomyMode.SIMULATION
        or job.status != JobStatus.RUNNING
        or not worker_id
        or job.lease_owner != worker_id
        or job.attempt != attempt
        or job.lease_expires_at is None
        or job.lease_expires_at <= observed_at
    ):
        raise VariantBuildSettlementError(
            "simulation variant no longer holds its lease and attempt"
        )
    return observed_at


async def _verify_configured_identity(session: AsyncSession, run: t.AgentRun) -> None:
    root = Path(__file__).resolve().parents[3]
    try:
        definition = AgentRegistry.from_yaml(root).get("A08")
        reference = definition.system_prompt_reference
        agent_id, version = parse_system_prompt_reference(reference)
        version_number = int(version.removeprefix("v"))
        if agent_id != "A08":
            raise ValueError("configured A08 prompt names another agent")
        PromptStore(root).load(agent_id, version, expected_hash=run.prompt_sha256)
    except (AgentRegistryError, ValueError, OSError):
        raise VariantBuildSettlementError(
            "variant run requires the configured A08 prompt"
        ) from None

    saved = await session.scalar(
        select(t.AgentDefinition)
        .where(t.AgentDefinition.agent_id == agent_id)
        .order_by(t.AgentDefinition.contract_version.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    prompt = await session.scalar(
        select(t.PromptVersion)
        .where(t.PromptVersion.prompt_reference == reference)
        .order_by(t.PromptVersion.version.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if (
        saved is None
        or saved.id != run.agent_definition_id
        or saved.contract_version != definition.contract_version
        or run.agent_definition_version != definition.contract_version
        or prompt is None
        or prompt.id != run.prompt_version_id
        or prompt.version != version_number
        or prompt.sha256 != run.prompt_sha256
        or run.prompt_reference != reference
    ):
        raise VariantBuildSettlementError(
            "variant run requires the configured A08 definition and prompt"
        )


async def _read_run(
    session: AsyncSession,
    job: t.Job,
    result: AgentResult,
    receipt: AgentRunReceipt,
) -> t.AgentRun:
    if (
        result.job_id != job.id
        or receipt.job_id != job.id
        or result.agent_run_id != receipt.run_id
        or result.agent_id != "A08"
        or receipt.agent_id != "A08"
        or result.status != AgentRunStatus.SUCCESS
        or receipt.status != AgentRunStatus.SUCCESS
        or result.error is not None
        or receipt.error is not None
        or receipt.metadata is not None
        or result.emitted_events
        or result.effects
    ):
        raise VariantBuildSettlementError("variant settlement requires one successful A08 receipt")
    run = await session.get(
        t.AgentRun, receipt.run_id, populate_existing=True, with_for_update=True
    )
    if (
        run is None
        or run.lease_owner != job.lease_owner
        or run.agent_definition_id != receipt.agent_definition_id
        or run.agent_definition_version != receipt.agent_definition_version
        or run.agent_definition_version != result.agent_definition_version
        or run.prompt_version_id != receipt.prompt_version_id
        or run.prompt_reference != receipt.prompt_reference
        or run.prompt_reference != result.prompt_reference
        or run.prompt_sha256 != receipt.prompt_sha256
        or run.prompt_sha256 != result.prompt_sha256
        or run.started_at != receipt.started_at
        or run.completed_at != receipt.completed_at
    ):
        raise VariantBuildSettlementError("variant settlement disagrees with the persisted A08 run")
    # The run stores the output document. Compare its canonical digest against
    # both observations before parsing the typed build.
    output_hash = _hash_payload(run.output)
    if output_hash != _hash_payload(receipt.output) or output_hash != _hash_payload(result.output):
        raise VariantBuildSettlementError(
            "variant settlement disagrees with the persisted A08 output"
        )
    await _verify_saved_run(session, job, run)
    return run


async def _verify_saved_run(session: AsyncSession, job: t.Job, run: t.AgentRun) -> None:
    if (
        run.job_id != job.id
        or run.agent_id != "A08"
        or run.job_attempt != job.attempt
        or not run.lease_owner
        or run.status != AgentRunStatus.SUCCESS
        or run.error is not None
        or run.model is not None
        or run.execution_context is not None
        or run.input_hash != _hash_payload(job.input)
    ):
        raise VariantBuildSettlementError("variant settlement disagrees with the persisted A08 run")
    competing_run = await session.scalar(
        select(t.AgentRun.id)
        .where(
            t.AgentRun.job_id == job.id,
            t.AgentRun.job_attempt == job.attempt,
            t.AgentRun.id != run.id,
        )
        .limit(1)
    )
    if competing_run is not None:
        raise VariantBuildSettlementError(
            "variant settlement requires a unique run for the attempt"
        )
    await _verify_configured_identity(session, run)


def _parse_build(run: t.AgentRun, observed_at: datetime) -> BuildResult:
    try:
        build = BuildResult.model_validate_json(json.dumps(run.output["build_result"]))
    except (KeyError, TypeError, ValidationError):
        raise VariantBuildSettlementError(
            "variant settlement requires a typed build result"
        ) from None
    expected_output = {
        "execution_mode": AutonomyMode.SIMULATION.value,
        "inference_performed": False,
        "build_result": build.model_dump(mode="json"),
    }
    if not strict_json_equal(run.output, expected_output):
        raise VariantBuildSettlementError("variant settlement requires exact simulation output")
    if (
        run.completed_at is None
        or not run.started_at <= build.completed_at <= run.completed_at <= observed_at
    ):
        raise VariantBuildSettlementError("variant settlement has invalid run chronology")
    return build


def _variant_rows(
    verified: SimulatedVariantBuild,
) -> tuple[list[t.ProductVariant], list[t.AssetLink]]:
    build = verified.build
    variants: list[t.ProductVariant] = []
    links: list[t.AssetLink] = []
    for record in verified.variants:
        variant_id = uuid5(build.result_id, f"variant:{record.token_name}")
        variants.append(
            t.ProductVariant(
                id=variant_id,
                product_id=build.product_id,
                spec_id=build.spec_id,
                variant_name=record.name,
                build_version=build.build_version,
                duplicate_as_template_enabled=True,
                search_indexing_disabled=True,
                links_verified_at=None,
                active=False,
                created_at=build.completed_at,
                deactivated_at=None,
            )
        )
        links.append(
            t.AssetLink(
                id=uuid5(variant_id, "simulation-delivery-link"),
                asset_id=None,
                variant_id=variant_id,
                link_role="simulation_variant_delivery",
                link_reference="sha256:" + sha256(record.secret_link.encode()).hexdigest(),
                verified_at=None,
                verification_result="UNKNOWN",
                created_at=build.completed_at,
            )
        )
    return variants, links


def _same_rows(existing: Sequence[t.Identified], expected: Sequence[t.Identified]) -> bool:
    by_id = {row.id: row for row in existing}
    if len(by_id) != len(expected) or len(existing) != len(expected):
        return False
    for row in expected:
        saved = by_id.get(row.id)
        if saved is None:
            return False
        for attr in inspect(type(row)).column_attrs:
            left, right = getattr(saved, attr.key), getattr(row, attr.key)
            if isinstance(right, (dict, list)):
                if not strict_json_equal(left, right):
                    return False
            elif left != right:
                return False
    return True


async def _is_exact_replay(
    session: AsyncSession,
    build: t.NotionBuild,
    artifact: t.Artifact,
    variants: list[t.ProductVariant],
    links: list[t.AssetLink],
) -> bool:
    builds = (
        await session.scalars(
            select(t.NotionBuild)
            .where(
                or_(
                    t.NotionBuild.id == build.id,
                    t.NotionBuild.job_id == build.job_id,
                    t.NotionBuild.agent_run_id == build.agent_run_id,
                    (t.NotionBuild.product_id == build.product_id)
                    & (t.NotionBuild.build_kind == build.build_kind)
                    & (t.NotionBuild.build_version == build.build_version),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    artifacts = (
        await session.scalars(
            select(t.Artifact)
            .where(
                or_(
                    t.Artifact.id == artifact.id,
                    t.Artifact.producing_job_id == artifact.producing_job_id,
                    t.Artifact.producing_agent_run_id == artifact.producing_agent_run_id,
                    t.Artifact.storage_reference == artifact.storage_reference,
                    (t.Artifact.sha256 == artifact.sha256)
                    & (t.Artifact.logical_role == artifact.logical_role),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    variant_ids = [row.id for row in variants]
    saved_variants = (
        await session.scalars(
            select(t.ProductVariant)
            .where(
                or_(
                    t.ProductVariant.id.in_(variant_ids),
                    (t.ProductVariant.product_id == build.product_id)
                    & (t.ProductVariant.build_version == build.build_version),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    saved_links = (
        await session.scalars(
            select(t.AssetLink)
            .where(
                or_(
                    t.AssetLink.id.in_([link.id for link in links]),
                    t.AssetLink.variant_id.in_(variant_ids),
                    t.AssetLink.link_reference.in_([link.link_reference for link in links]),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    foreign_lineage = await session.scalar(
        select(t.ArtifactLineage.id).where(t.ArtifactLineage.artifact_id == artifact.id).limit(1)
    )
    if not (builds or artifacts or saved_variants or saved_links or foreign_lineage):
        return False
    if (
        foreign_lineage is not None
        or not _same_rows(builds, [build])
        or not _same_rows(artifacts, [artifact])
        or not _same_rows(saved_variants, variants)
        or not _same_rows(saved_links, links)
    ):
        raise VariantBuildSettlementError(
            "partial or conflicting variant settlement already exists"
        )
    return True


async def _check_variant_settlement(
    session: AsyncSession,
    *,
    job: t.Job,
    source: VariantBuildInput,
    run: t.AgentRun,
    build: BuildResult,
    evidence_root: Path,
) -> tuple[bool, list[t.NotionBuild | t.Artifact | t.ProductVariant], list[t.AssetLink]]:
    if run.started_at < job.scheduled_at:
        raise VariantBuildSettlementError("variant settlement precedes its authorized QA handoff")
    try:
        checked = await verify_variant_build(
            verified=source,
            build=build,
            job_id=job.id,
            run_id=run.id,
            started_at=run.started_at,
            evidence_root=evidence_root,
        )
    except ProductBuildError:
        raise VariantBuildSettlementError(
            "variant settlement could not verify stored evidence"
        ) from None

    (reference,) = checked.build.artifacts
    artifact = t.Artifact(id=reference.artifact_id, **_artifact_fields(reference))
    row = t.NotionBuild(
        id=build.result_id,
        product_id=build.product_id,
        spec_id=build.spec_id,
        variant_id=None,
        job_id=job.id,
        agent_run_id=run.id,
        build_kind=build.build_kind,
        build_version=build.build_version,
        checkpoint_names=list(build.checkpoint_names),
        provider_object_references=build.provider_object_references,
        completed_at=build.completed_at,
        created_at=run.started_at,
    )
    # Fixture evidence proves construction. Delivery checks have their own lifecycle.
    variants, links = _variant_rows(checked)
    replay = await _is_exact_replay(session, row, artifact, variants, links)
    return replay, [row, artifact, *variants], links


async def stage_variant_build_settlement(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    attempt: int,
    verified: VariantBuildInput,
    result: AgentResult,
    receipt: AgentRunReceipt,
    evidence_root: Path,
) -> BuildResult:
    """Stage one A08 settlement after fenced AgentRunner execution and before commit."""
    job = await session.get(t.Job, job_id, populate_existing=True, with_for_update=True)
    if job is None:
        raise VariantBuildSettlementError(
            "simulation variant no longer holds its lease and attempt"
        )
    observed_at = _require_current_lease(job, worker_id, attempt)
    product = await session.get(
        t.Product, job.object_id, populate_existing=True, with_for_update=True
    )
    if product is None:
        raise VariantBuildSettlementError("variant settlement requires its source product")
    try:
        source = await load_variant_build_input(session, job=job, evidence_root=evidence_root)
    except VariantBuildInputError:
        raise VariantBuildSettlementError("variant settlement source evidence is invalid") from None
    if source != verified:
        raise VariantBuildSettlementError("variant settlement source changed during execution")

    run = await _read_run(session, job, result, receipt)
    build = _parse_build(run, observed_at)
    if result.artifacts != build.artifacts:
        raise VariantBuildSettlementError("variant settlement requires exact simulation output")
    replay, rows, links = await _check_variant_settlement(
        session, job=job, source=source, run=run, build=build, evidence_root=evidence_root
    )
    _require_current_lease(job, worker_id, attempt)
    if not replay:
        session.add_all(rows)
        await session.flush()
        session.add_all(links)
        await session.flush()
    return build
