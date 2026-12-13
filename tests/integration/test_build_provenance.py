"""Exercise build provenance against isolated, migrated PostgreSQL."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal
from uuid import UUID

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.application.build_provenance import (
    BuildProvenanceReason,
    inspect_build_provenance,
)
from money_machine.config.settings import AgentCommissioningState
from money_machine.domain.enums import AutonomyMode
from money_machine.domain.services.publication_attribution import ListingVersionIdentity
from money_machine.persistence import tables as t
from tests.integration.factories import (
    NOW,
    make_agent_run,
    make_artifact,
    make_job,
    make_shop,
    make_workflow,
    money,
    new_id,
)

EVIDENCE_SHA = "a" * 64


def _start_context(
    *,
    registry_state: str = "TESTED",
    database_state: str = "TESTED",
    registry_digest: str | None = None,
    database_digest: str | None = None,
    checks_applied: bool = True,
    ceiling: str = "simulation",
    agrees: bool | None = None,
) -> dict[str, Any]:
    if agrees is None:
        agrees = registry_state == database_state and registry_digest == database_digest
    return {
        "version": 1,
        "registry_commissioning_state": registry_state,
        "database_commissioning_state": database_state,
        "registry_commissioning_evidence_sha256": registry_digest,
        "database_commissioning_evidence_sha256": database_digest,
        "commissioning_agrees": agrees,
        "commissioning_checks_applied": checks_applied,
        "allowed_mode_ceiling": ceiling,
    }


def _commissioned_live_context() -> dict[str, Any]:
    return _start_context(
        registry_state="COMMISSIONED",
        database_state="COMMISSIONED",
        registry_digest=EVIDENCE_SHA,
        database_digest=EVIDENCE_SHA,
        ceiling="live",
    )


DEFAULT_EXECUTION_CONTEXT = object()
"""Sentinel for the default recorded simulation start, distinct from a NULL context."""


async def _set_current_commissioning(
    session: AsyncSession,
    definition_id: UUID,
    *,
    state: str,
    evidence: list[dict[str, str]],
) -> None:
    await session.execute(
        update(t.AgentDefinition)
        .where(t.AgentDefinition.id == definition_id)
        .values(commissioning_state=state, commissioning_evidence=evidence)
    )


@dataclass(frozen=True)
class SeededBuild:
    identity: ListingVersionIdentity
    job_id: UUID
    run_id: UUID
    definition_id: UUID
    delivery_id: UUID


async def _seed_build(
    session: AsyncSession,
    *,
    execution_context: object = DEFAULT_EXECUTION_CONTEXT,
    model: str | None = None,
    output: dict[str, Any] | None = None,
    allowed_mode: str = AutonomyMode.SIMULATION.value,
    current_state: str = "TESTED",
    current_evidence: list[dict[str, str]] | None = None,
    saved_producer: Literal["current", "legacy", "stale", "failed", "duplicate"] = "current",
) -> SeededBuild:
    """Insert one complete build lineage with its start evidence already stamped.

    ``agent_runs`` start evidence is write-once, so every authority scenario must be
    seeded at insert time rather than retrofitted with an UPDATE.
    """
    if execution_context is DEFAULT_EXECUTION_CONTEXT:
        execution_context = _start_context()
    shop = await make_shop(session)
    workflow = await make_workflow(session, shop)
    job = await make_job(session, workflow, status="SUCCEEDED", attempt=1)
    spec_job = await make_job(session, workflow, status="SUCCEEDED")
    spec_run = await make_agent_run(session, spec_job)
    product = t.Product(
        id=new_id(),
        shop_id=shop.id,
        workflow_id=workflow.id,
        producing_job_id=spec_job.id,
        identity="synthetic",
        base_category="planner",
        working_title="Test planner",
    )
    session.add(product)
    await session.flush()
    spec = t.ProductSpec(
        id=new_id(),
        product_id=product.id,
        workflow_id=workflow.id,
        version=1,
        producing_job_id=spec_job.id,
        producing_agent_run_id=spec_run.id,
        identity="synthetic",
        base_category="planner",
        buyer_problem="Organize tasks",
        title="Test planner",
        tier="base",
        real_price=money("5.00"),
        anchor_price=money("7.00"),
        currency="USD",
        experiment_plan="Test planning",
        concept_fingerprint="a" * 64,
        rule_version="test",
    )
    session.add(spec)
    await session.flush()
    job.job_type = "ProductBuildJob"
    job.object_type = "products"
    job.object_id = product.id
    job.owner_agent_id = "A07"
    job.side_effect_class = "EXTERNAL_WRITE"
    job.allowed_mode = allowed_mode

    definition = t.AgentDefinition(
        id=new_id(),
        agent_id="A07",
        name="Notion Product Builder",
        implementation_version=1,
        contract_version=1,
        default_side_effect_class="EXTERNAL_WRITE",
        default_retry_class="IDEMPOTENT",
        timeout_seconds=600,
        commissioning_state=current_state,
        commissioning_evidence=current_evidence or [],
    )
    prompt = t.PromptVersion(
        id=new_id(),
        prompt_reference="agent://A07/system/v1",
        version=1,
        sha256="e" * 64,
        source_path="test",
    )
    session.add_all([definition, prompt])
    await session.flush()
    run = t.AgentRun(
        id=new_id(),
        job_id=job.id,
        agent_definition_id=definition.id,
        agent_id="A07",
        agent_definition_version=1,
        prompt_version_id=prompt.id,
        prompt_reference=prompt.prompt_reference,
        prompt_sha256=prompt.sha256,
        job_attempt=1,
        lease_owner="test-worker",
        status="SUCCESS",
        execution_context=execution_context,
        model=model,
        output=output or {},
        started_at=NOW,
        completed_at=NOW + timedelta(seconds=2),
    )
    session.add(run)
    await session.flush()
    producer_id = run.id if saved_producer != "legacy" else None
    if saved_producer not in {"current", "legacy"}:
        failed = saved_producer == "failed"
        other_run = t.AgentRun(
            id=new_id(),
            job_id=job.id,
            agent_definition_id=definition.id,
            agent_id="A07",
            agent_definition_version=1,
            prompt_version_id=prompt.id,
            prompt_reference=prompt.prompt_reference,
            prompt_sha256=prompt.sha256,
            run_number=2,
            job_attempt=0 if saved_producer == "stale" else 1,
            lease_owner="other-worker",
            status="FAILURE" if failed else "SUCCESS",
            error={"code": "fixture", "message": "Build failed"} if failed else None,
            started_at=NOW,
            completed_at=NOW + timedelta(seconds=2),
        )
        session.add(other_run)
        await session.flush()
        producer_id = other_run.id
    build = t.NotionBuild(
        id=new_id(),
        product_id=product.id,
        spec_id=spec.id,
        job_id=job.id,
        agent_run_id=producer_id,
        build_kind="PRIMARY",
        build_version=1,
        created_at=NOW,
        completed_at=NOW + timedelta(seconds=1),
    )
    listing = t.EtsyListing(id=new_id(), shop_id=shop.id, product_id=product.id)
    session.add_all([build, listing])
    await session.flush()
    qa = t.QaResult(
        id=new_id(),
        build_id=build.id,
        job_id=spec_job.id,
        outcome="PASS",
        completed_at=NOW + timedelta(seconds=3),
    )
    session.add(qa)
    delivery = await make_artifact(session, job, run, logical_role="delivery_pdf")
    delivery.media_type = "application/pdf"
    delivery.created_at = NOW + timedelta(seconds=1)
    version = t.ListingVersion(
        id=new_id(),
        listing_id=listing.id,
        product_id=product.id,
        spec_id=spec.id,
        producing_job_id=spec_job.id,
        qa_result_id=qa.id,
        listing_version=1,
        title="Test planner",
        currency="USD",
        price=money("5.00"),
        anchor_price=money("7.00"),
        quantity=1,
        rule_version="test",
        package_sha256="c" * 64,
        created_at=NOW + timedelta(seconds=4),
    )
    session.add(version)
    await session.flush()
    session.add_all(
        [
            t.QaResultArtifact(qa_result_id=qa.id, artifact_id=delivery.id),
            t.ListingVersionArtifact(
                listing_version_id=version.id, artifact_id=delivery.id, role="delivery_pdf"
            ),
        ]
    )
    await session.commit()
    return SeededBuild(
        ListingVersionIdentity(
            listing_id=listing.id,
            listing_version_id=version.id,
            listing_version=1,
            product_id=product.id,
            spec_id=spec.id,
            qa_result_id=qa.id,
            build_id=build.id,
            build_version=1,
            package_sha256=version.package_sha256,
        ),
        job.id,
        run.id,
        definition.id,
        delivery.id,
    )


async def _live_build(session: AsyncSession) -> SeededBuild:
    """A build that started under commissioned, gated, live authorization."""
    return await _seed_build(
        session,
        execution_context=_commissioned_live_context(),
        allowed_mode=AutonomyMode.LIVE.value,
        current_state="COMMISSIONED",
        current_evidence=[{"fixture": "accepted"}],
    )


@pytest.fixture
async def seeded_build(session: AsyncSession) -> SeededBuild:
    return await _seed_build(session)


@pytest.fixture
async def legacy_build(session: AsyncSession) -> SeededBuild:
    return await _seed_build(
        session,
        saved_producer="legacy",
        execution_context=_commissioned_live_context(),
        allowed_mode=AutonomyMode.LIVE.value,
    )


@pytest.mark.parametrize("saved_producer", ["stale", "failed", "duplicate"])
async def test_refuses_conflicting_saved_producer(
    session: AsyncSession, saved_producer: Literal["stale", "failed", "duplicate"]
) -> None:
    build = await _seed_build(session, saved_producer=saved_producer)

    result = await inspect_build_provenance(session, build.identity)
    assert result.reason is BuildProvenanceReason.RUN_MISMATCH
    assert result.lineage is None


async def test_legacy_build_does_not_attribute_a_producer(
    session: AsyncSession, legacy_build: SeededBuild
) -> None:
    result = await inspect_build_provenance(session, legacy_build.identity)

    assert result.reason is BuildProvenanceReason.RUN_LINK_MISSING
    assert result.lineage is not None
    assert result.lineage.agent_run_id is None
    assert result.lineage.historical_allowed_mode == AutonomyMode.LIVE
    assert result.lineage.historical_commissioning_state is AgentCommissioningState.COMMISSIONED


async def test_resolves_persisted_simulation_lineage(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    result = await inspect_build_provenance(session, seeded_build.identity)

    assert result.reason == BuildProvenanceReason.NON_LIVE_JOB
    assert result.lineage is not None
    assert result.lineage.identity == seeded_build.identity
    assert result.lineage.job_id == seeded_build.job_id
    assert result.lineage.agent_run_id == seeded_build.run_id
    assert result.lineage.agent_definition_id == seeded_build.definition_id
    assert result.lineage.delivery_artifact_ids == (seeded_build.delivery_id,)
    assert result.lineage.allowed_mode == AutonomyMode.SIMULATION
    assert result.lineage.commissioning_state is AgentCommissioningState.TESTED
    assert result.lineage.start_evidence is not None
    assert result.lineage.start_evidence.allowed_mode_ceiling is AutonomyMode.SIMULATION
    assert result.lineage.historical_commissioning_state is AgentCommissioningState.TESTED
    assert result.lineage.historical_allowed_mode is AutonomyMode.SIMULATION
    assert result.lineage.qa_completed_at == NOW + timedelta(seconds=3)
    assert result.lineage.version_created_at == NOW + timedelta(seconds=4)

    # Raising the current ceiling and current definition state after the fact cannot
    # convert the recorded simulation start into live authorization.
    await session.execute(
        update(t.Job)
        .where(t.Job.id == seeded_build.job_id)
        .values(allowed_mode=AutonomyMode.LIVE.value)
    )
    await _set_current_commissioning(
        session,
        seeded_build.definition_id,
        state="COMMISSIONED",
        evidence=[{"fixture": "accepted"}],
    )
    raised = await inspect_build_provenance(session, seeded_build.identity)
    assert raised.reason == BuildProvenanceReason.NON_LIVE_JOB
    assert raised.lineage is not None
    assert raised.lineage.allowed_mode == AutonomyMode.LIVE
    assert raised.lineage.commissioning_state is AgentCommissioningState.COMMISSIONED
    assert raised.lineage.historical_allowed_mode is AutonomyMode.SIMULATION
    assert raised.lineage.historical_commissioning_state is AgentCommissioningState.TESTED


async def test_commissioned_live_start_remains_execution_unattested(
    session: AsyncSession,
) -> None:
    build = await _live_build(session)

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.EXECUTION_UNATTESTED
    assert result.lineage is not None
    assert result.lineage.allowed_mode == AutonomyMode.LIVE
    assert result.lineage.commissioning_state is AgentCommissioningState.COMMISSIONED
    assert result.lineage.start_evidence is not None
    assert result.lineage.start_evidence.registry_commissioning_evidence_sha256 == EVIDENCE_SHA
    assert result.lineage.start_evidence.database_commissioning_evidence_sha256 == EVIDENCE_SHA
    assert result.lineage.historical_commissioning_state is AgentCommissioningState.COMMISSIONED
    assert result.lineage.historical_allowed_mode == AutonomyMode.LIVE


async def test_current_downgrade_does_not_erase_recorded_commissioning(
    session: AsyncSession,
) -> None:
    build = await _live_build(session)
    before = await inspect_build_provenance(session, build.identity)
    assert before.reason == BuildProvenanceReason.EXECUTION_UNATTESTED
    assert before.lineage is not None

    await _set_current_commissioning(session, build.definition_id, state="SUSPENDED", evidence=[])
    after = await inspect_build_provenance(session, build.identity)

    assert after.reason == BuildProvenanceReason.EXECUTION_UNATTESTED
    assert after.lineage is not None
    assert after.lineage.commissioning_state is AgentCommissioningState.SUSPENDED
    assert after.lineage.historical_commissioning_state is AgentCommissioningState.COMMISSIONED
    assert after.lineage.start_evidence == before.lineage.start_evidence


async def test_current_upgrade_cannot_retroactively_commission_start(
    session: AsyncSession,
) -> None:
    build = await _seed_build(
        session,
        execution_context=_start_context(
            registry_state="TESTED", database_state="TESTED", ceiling="live"
        ),
        allowed_mode=AutonomyMode.LIVE.value,
        current_state="COMMISSIONED",
        current_evidence=[{"fixture": "accepted"}],
    )

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISSING
    assert result.lineage is not None
    assert result.lineage.commissioning_state is AgentCommissioningState.COMMISSIONED
    assert result.lineage.historical_commissioning_state is AgentCommissioningState.TESTED
    assert result.lineage.historical_allowed_mode == AutonomyMode.LIVE


async def test_current_ceiling_lowering_retains_recorded_live_start(
    session: AsyncSession,
) -> None:
    build = await _live_build(session)
    await session.execute(
        update(t.Job)
        .where(t.Job.id == build.job_id)
        .values(allowed_mode=AutonomyMode.SIMULATION.value)
    )

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.EXECUTION_UNATTESTED
    assert result.lineage is not None
    assert result.lineage.allowed_mode == AutonomyMode.SIMULATION
    assert result.lineage.historical_allowed_mode == AutonomyMode.LIVE


async def test_current_ceiling_raising_cannot_rewrite_recorded_simulation_start(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    await session.execute(
        update(t.Job)
        .where(t.Job.id == seeded_build.job_id)
        .values(allowed_mode=AutonomyMode.LIVE.value)
    )

    result = await inspect_build_provenance(session, seeded_build.identity)

    assert result.reason == BuildProvenanceReason.NON_LIVE_JOB
    assert result.lineage is not None
    assert result.lineage.allowed_mode == AutonomyMode.LIVE
    assert result.lineage.historical_allowed_mode == AutonomyMode.SIMULATION


async def test_null_start_context_is_unknown_not_current_commissioning(
    session: AsyncSession,
) -> None:
    build = await _seed_build(
        session,
        execution_context=None,
        allowed_mode=AutonomyMode.LIVE.value,
        current_state="COMMISSIONED",
        current_evidence=[{"fixture": "accepted"}],
    )

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.START_EVIDENCE_MISSING
    assert result.lineage is not None
    assert result.lineage.allowed_mode == AutonomyMode.LIVE
    assert result.lineage.commissioning_state is AgentCommissioningState.COMMISSIONED
    assert result.lineage.start_evidence is None
    assert result.lineage.historical_commissioning_state is None
    assert result.lineage.historical_allowed_mode is None


@pytest.mark.parametrize(
    "context",
    [
        {"version": 2},
        [],
        "forged",
        _commissioned_live_context() | {"extra": "field"},
        _commissioned_live_context() | {"allowed_mode_ceiling": "bogus"},
        _start_context(
            registry_state="COMMISSIONED",
            database_state="TESTED",
            registry_digest=EVIDENCE_SHA,
            database_digest=EVIDENCE_SHA,
            ceiling="live",
            agrees=True,
        ),
        _start_context(
            registry_state="COMMISSIONED",
            database_state="COMMISSIONED",
            registry_digest=None,
            database_digest=None,
            ceiling="live",
            agrees=False,
        ),
    ],
)
async def test_malformed_or_forged_start_context_is_invalid(
    session: AsyncSession, context: object
) -> None:
    build = await _seed_build(session, execution_context=context)

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.START_EVIDENCE_INVALID
    assert result.lineage is not None
    assert result.lineage.start_evidence is None
    assert result.lineage.historical_commissioning_state is None
    assert result.lineage.historical_allowed_mode is None


async def test_forged_run_output_is_not_start_evidence(session: AsyncSession) -> None:
    build = await _seed_build(
        session,
        execution_context=None,
        output={"execution_context": _commissioned_live_context()},
        allowed_mode=AutonomyMode.LIVE.value,
        current_state="COMMISSIONED",
        current_evidence=[{"fixture": "accepted"}],
    )

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.START_EVIDENCE_MISSING
    assert result.lineage is not None
    assert result.lineage.start_evidence is None
    assert result.lineage.historical_commissioning_state is None


@pytest.mark.parametrize(
    ("registry_state", "database_state", "registry_digest", "database_digest", "recorded_state"),
    [
        (
            "COMMISSIONED",
            "COMMISSIONED",
            EVIDENCE_SHA,
            "b" * 64,
            AgentCommissioningState.COMMISSIONED,
        ),
        ("COMMISSIONED", "TESTED", EVIDENCE_SHA, EVIDENCE_SHA, None),
    ],
)
async def test_disagreeing_start_commissioning_evidence_is_refused(
    session: AsyncSession,
    registry_state: str,
    database_state: str,
    registry_digest: str,
    database_digest: str,
    recorded_state: AgentCommissioningState | None,
) -> None:
    build = await _seed_build(
        session,
        execution_context=_start_context(
            registry_state=registry_state,
            database_state=database_state,
            registry_digest=registry_digest,
            database_digest=database_digest,
            ceiling="live",
        ),
    )

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISMATCH
    assert result.lineage is not None
    assert result.lineage.start_evidence is not None
    assert result.lineage.historical_commissioning_state is recorded_state
    assert result.lineage.historical_allowed_mode == AutonomyMode.LIVE


async def test_empty_evidence_agreement_is_refused(session: AsyncSession) -> None:
    build = await _seed_build(
        session,
        execution_context=_start_context(
            registry_state="COMMISSIONED",
            database_state="COMMISSIONED",
            registry_digest=None,
            database_digest=None,
            ceiling="live",
        ),
    )

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISSING
    assert result.lineage is not None
    assert result.lineage.historical_commissioning_state is AgentCommissioningState.COMMISSIONED


async def test_uncommissioned_live_start_is_refused(session: AsyncSession) -> None:
    build = await _seed_build(
        session,
        execution_context=_start_context(
            registry_state="TESTED",
            database_state="TESTED",
            registry_digest=EVIDENCE_SHA,
            database_digest=EVIDENCE_SHA,
            ceiling="live",
        ),
    )

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISSING
    assert result.lineage is not None
    assert result.lineage.historical_commissioning_state is AgentCommissioningState.TESTED


async def test_bypassed_commissioning_gate_is_refused(session: AsyncSession) -> None:
    build = await _seed_build(
        session,
        execution_context=_start_context(
            registry_state="COMMISSIONED",
            database_state="COMMISSIONED",
            registry_digest=EVIDENCE_SHA,
            database_digest=EVIDENCE_SHA,
            checks_applied=False,
            ceiling="live",
        ),
    )

    result = await inspect_build_provenance(session, build.identity)

    assert result.reason == BuildProvenanceReason.COMMISSIONING_CHECKS_BYPASSED
    assert result.lineage is not None
    assert result.lineage.historical_commissioning_state is AgentCommissioningState.COMMISSIONED


@pytest.mark.parametrize(
    ("output_kind", "model", "reason"),
    [
        ("deterministic_fixture_library", None, BuildProvenanceReason.FIXTURE_EXECUTION),
        ("operator_assisted_codex_session", None, BuildProvenanceReason.MANUAL_EXECUTION),
        (None, "fake-model-1", BuildProvenanceReason.MOCK_EXECUTION),
    ],
)
async def test_rejects_known_unsupported_execution(
    session: AsyncSession,
    output_kind: str | None,
    model: str | None,
    reason: BuildProvenanceReason,
) -> None:
    build = await _seed_build(session, output={"execution_kind": output_kind}, model=model)
    assert (await inspect_build_provenance(session, build.identity)).reason == reason


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("listing_version", 2, BuildProvenanceReason.VERSION_MISMATCH),
        ("spec_id", new_id(), BuildProvenanceReason.VERSION_MISMATCH),
        ("package_sha256", "d" * 64, BuildProvenanceReason.PACKAGE_MISMATCH),
        ("build_version", 2, BuildProvenanceReason.BUILD_MISMATCH),
    ],
)
async def test_rejects_wrong_identity(
    session: AsyncSession,
    seeded_build: SeededBuild,
    field: str,
    value: int | UUID | str,
    reason: BuildProvenanceReason,
) -> None:
    identity = ListingVersionIdentity.model_validate(
        seeded_build.identity.model_dump() | {field: value}
    )
    result = await inspect_build_provenance(session, identity)
    assert result.reason == reason
    assert result.lineage is None


async def test_rejects_delivery_outside_qa_membership(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    await session.execute(
        delete(t.QaResultArtifact).where(t.QaResultArtifact.artifact_id == seeded_build.delivery_id)
    )
    result = await inspect_build_provenance(session, seeded_build.identity)
    assert result.reason == BuildProvenanceReason.DELIVERY_MISMATCH
    assert result.lineage is None


async def test_rejects_run_from_other_attempt(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    await session.execute(update(t.Job).where(t.Job.id == seeded_build.job_id).values(attempt=2))
    result = await inspect_build_provenance(session, seeded_build.identity)
    assert result.reason == BuildProvenanceReason.RUN_MISMATCH
    assert result.lineage is None


async def test_rejects_build_completed_after_qa(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    await session.execute(
        update(t.NotionBuild)
        .where(t.NotionBuild.id == seeded_build.identity.build_id)
        .values(completed_at=NOW + timedelta(seconds=4))
    )
    result = await inspect_build_provenance(session, seeded_build.identity)
    assert result.reason == BuildProvenanceReason.BUILD_MISMATCH
    assert result.lineage is None


async def test_rejects_run_completed_after_qa(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    await session.execute(
        update(t.AgentRun)
        .where(t.AgentRun.id == seeded_build.run_id)
        .values(completed_at=NOW + timedelta(seconds=4))
    )
    result = await inspect_build_provenance(session, seeded_build.identity)
    assert result.reason == BuildProvenanceReason.RUN_MISMATCH
    assert result.lineage is None


async def test_rejects_delivery_created_after_qa(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    await session.execute(
        update(t.Artifact)
        .where(t.Artifact.id == seeded_build.delivery_id)
        .values(created_at=NOW + timedelta(seconds=4))
    )
    result = await inspect_build_provenance(session, seeded_build.identity)
    assert result.reason == BuildProvenanceReason.DELIVERY_MISMATCH
    assert result.lineage is None


async def test_rejects_delivery_created_before_producer_started(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    await session.execute(
        update(t.Artifact)
        .where(t.Artifact.id == seeded_build.delivery_id)
        .values(created_at=NOW - timedelta(seconds=1))
    )
    result = await inspect_build_provenance(session, seeded_build.identity)
    assert result.reason == BuildProvenanceReason.DELIVERY_MISMATCH
    assert result.lineage is None


async def test_rejects_delivery_producer_completed_after_qa(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    workflow_id = await session.scalar(
        select(t.Job.workflow_id).where(t.Job.id == seeded_build.job_id)
    )
    assert workflow_id is not None
    workflow = await session.get(t.WorkflowRun, workflow_id)
    assert workflow is not None
    late_job = await make_job(session, workflow, status="SUCCEEDED")
    build_run = await session.get(t.AgentRun, seeded_build.run_id)
    assert build_run is not None
    late_run = t.AgentRun(
        id=new_id(),
        job_id=late_job.id,
        agent_definition_id=seeded_build.definition_id,
        agent_id="A07",
        agent_definition_version=1,
        prompt_version_id=build_run.prompt_version_id,
        prompt_reference=build_run.prompt_reference,
        prompt_sha256=build_run.prompt_sha256,
        lease_owner="test-worker",
        status="SUCCESS",
        output={"delivery": True},
        started_at=NOW,
        completed_at=NOW + timedelta(seconds=4),
    )
    session.add(late_run)
    await session.flush()
    gift = await make_artifact(session, late_job, late_run, logical_role="free_gift_pdf")
    gift.media_type = "application/pdf"
    gift.created_at = NOW + timedelta(seconds=2)
    session.add_all(
        [
            t.QaResultArtifact(
                qa_result_id=seeded_build.identity.qa_result_id, artifact_id=gift.id
            ),
            t.ListingVersionArtifact(
                listing_version_id=seeded_build.identity.listing_version_id,
                artifact_id=gift.id,
                role="free_gift_pdf",
                ordinal=0,
            ),
        ]
    )
    await session.flush()
    result = await inspect_build_provenance(session, seeded_build.identity)
    assert result.reason == BuildProvenanceReason.DELIVERY_MISMATCH
    assert result.lineage is None


async def test_accepts_completion_and_artifact_exactly_at_qa(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    qa_at = NOW + timedelta(seconds=3)
    await session.execute(
        update(t.NotionBuild)
        .where(t.NotionBuild.id == seeded_build.identity.build_id)
        .values(completed_at=qa_at)
    )
    await session.execute(
        update(t.AgentRun).where(t.AgentRun.id == seeded_build.run_id).values(completed_at=qa_at)
    )
    await session.execute(
        update(t.Artifact).where(t.Artifact.id == seeded_build.delivery_id).values(created_at=qa_at)
    )
    result = await inspect_build_provenance(session, seeded_build.identity)
    assert result.reason == BuildProvenanceReason.NON_LIVE_JOB
    assert result.lineage is not None
    assert result.lineage.qa_completed_at == qa_at
    assert result.lineage.delivery_artifact_ids == (seeded_build.delivery_id,)
