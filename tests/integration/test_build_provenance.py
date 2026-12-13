"""Exercise build provenance against isolated, migrated PostgreSQL."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.application.build_provenance import (
    BuildProvenanceReason,
    inspect_build_provenance,
)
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


@dataclass(frozen=True)
class SeededBuild:
    identity: ListingVersionIdentity
    job_id: UUID
    run_id: UUID
    definition_id: UUID
    delivery_id: UUID


@pytest.fixture
async def seeded_build(session: AsyncSession) -> SeededBuild:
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

    definition = t.AgentDefinition(
        id=new_id(),
        agent_id="A07",
        name="Notion Product Builder",
        implementation_version=1,
        contract_version=1,
        default_side_effect_class="EXTERNAL_WRITE",
        default_retry_class="IDEMPOTENT",
        timeout_seconds=600,
        commissioning_state="TESTED",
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
        started_at=NOW,
        completed_at=NOW + timedelta(seconds=2),
    )
    build = t.NotionBuild(
        id=new_id(),
        product_id=product.id,
        spec_id=spec.id,
        job_id=job.id,
        build_kind="PRIMARY",
        build_version=1,
        created_at=NOW,
        completed_at=NOW + timedelta(seconds=1),
    )
    listing = t.EtsyListing(id=new_id(), shop_id=shop.id, product_id=product.id)
    session.add_all([run, build, listing])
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
    assert result.lineage.qa_completed_at == NOW + timedelta(seconds=3)
    assert result.lineage.version_created_at == NOW + timedelta(seconds=4)

    await session.execute(
        update(t.Job).where(t.Job.id == seeded_build.job_id).values(allowed_mode=AutonomyMode.LIVE)
    )
    live_ceiling = await inspect_build_provenance(session, seeded_build.identity)
    assert live_ceiling.reason == BuildProvenanceReason.COMMISSIONING_EVIDENCE_MISSING
    assert live_ceiling.lineage is not None
    assert live_ceiling.lineage.commissioning_state == "TESTED"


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
    seeded_build: SeededBuild,
    output_kind: str | None,
    model: str | None,
    reason: BuildProvenanceReason,
) -> None:
    await session.execute(
        update(t.AgentRun)
        .where(t.AgentRun.id == seeded_build.run_id)
        .values(output={"execution_kind": output_kind}, model=model)
    )
    assert (await inspect_build_provenance(session, seeded_build.identity)).reason == reason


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
