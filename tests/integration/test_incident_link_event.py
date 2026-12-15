"""Observe exact simulation incident links while event emission stays guarded."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import uuid4, uuid5

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application import variant_link_verification as link_probe
from money_machine.application.build_dispatch import strict_json_equal
from money_machine.application.variant_build_evidence import SNAPSHOT
from money_machine.domain.events import EventName
from money_machine.domain.models.portfolio import IncidentResult
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.orchestration.variant_successor import VariantSuccessorError
from money_machine.persistence import tables as t
from money_machine.persistence.tables import Event, Incident, Job
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.factories import NOW, make_job, make_shop, make_workflow
from tests.integration.test_variant_handoff import ReleasedVariant
from tests.integration.test_variant_handoff import claimed_qa as claimed_qa
from tests.integration.test_variant_handoff import claimed_variant as claimed_variant
from tests.integration.test_variant_handoff import released_variant as released_variant
from tests.integration.test_variant_handoff import verified_claim as verified_claim
from tests.integration.test_variant_link_verification import (
    pending_publication as pending_publication,
)

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path
    from uuid import UUID

    from money_machine.application.variant_build_dispatch import VerifiedVariantBuildCompletion


async def test_resolved_incident_without_verification_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    resolved = NOW + timedelta(minutes=1)
    incident_id = uuid4()
    async with session_factory.begin() as session:
        shop = await make_shop(session)
        workflow = await make_workflow(session, shop)
        opening = await make_job(session, workflow)
        verifier = await make_job(session, workflow, status="SUCCEEDED", attempt=1)
        verifier.job_type = "LinkVerificationJob"
        verifier.owner_agent_id = "A09"
        verifier.object_type = "incidents"
        verifier.object_id = incident_id
        verifier.success_contract = {"output_model": "IncidentResult"}
        verifier.updated_at = resolved
        session.add(
            Incident(
                id=incident_id,
                workflow_id=workflow.id,
                shop_id=shop.id,
                incident_type="BROKEN_LINK",
                incident_state="RESOLVED",
                affected_object_type="asset_links",
                affected_object_id=uuid4(),
                opened_by_job_id=opening.id,
                resolved_by_job_id=verifier.id,
                opened_at=NOW,
                resolved_at=resolved,
            )
        )
        workflow_id, job_id, opening_id = workflow.id, verifier.id, opening.id

    async with session_factory.begin() as session:
        dispatcher = EventDispatcher(UnitOfWork(session))
        for identity, when in (
            (incident_id, resolved),
            (uuid4(), resolved),
            (incident_id, NOW),
            (incident_id, resolved),
        ):
            with pytest.raises(VariantSuccessorError, match="incident link verification"):
                await dispatcher.dispatch(
                    event_name=EventName.VARIANT_LINKS_VERIFIED,
                    workflow_id=workflow_id,
                    job_id=job_id,
                    aggregate_type="incidents",
                    aggregate_id=identity,
                    occurred_at=when,
                )

    async with session_factory() as session:
        assert list(await session.scalars(select(Event))) == []
        assert set(await session.scalars(select(Job.id))) == {opening_id, job_id}
        assert (await session.get_one(Incident, incident_id)).incident_state == "RESOLVED"


async def _readback(session: AsyncSession) -> list[object]:
    return [
        [tuple(row) for row in await session.execute(select(model.__table__).order_by(model.id))]
        for model in (
            t.Job,
            t.JobDependency,
            t.AgentRun,
            t.Event,
            t.Incident,
            t.AssetLink,
            t.ProductVariant,
            t.IdempotencyRecord,
            t.EffectAttempt,
        )
    ]


@pytest.mark.parametrize(
    "substitution",
    [
        None,
        "snapshot",
        "affected_link",
        "resolution_result",
        "result_id",
        "during_probe_run",
        "during_probe_version_type",
        "during_probe_link",
        "during_probe_incident",
    ],
)
async def test_fresh_incident_link_verification(
    substitution: str | None,
    released_variant: ReleasedVariant,
    pending_publication: UUID,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released = released_variant
    incident_id, resolution_run_id, result_id = uuid4(), uuid4(), uuid4()
    token = released.spec.palette_tokens[-1]
    variant_id = uuid5(released.build_result_id, f"variant:{token.name}")
    link_id = uuid5(variant_id, "simulation-delivery-link")
    opened_at = released.released_at + timedelta(minutes=1)
    resolved_at = opened_at + timedelta(minutes=1)
    unknown_key = f"fixture:notification:{incident_id}"
    async with session_factory.begin() as session:
        workflow = await session.get_one(t.WorkflowRun, released.workflow_id)
        delivery = await session.get_one(t.AssetLink, link_id)
        fingerprint = delivery.link_reference
        qa_run = (
            await session.scalars(select(t.AgentRun).where(t.AgentRun.agent_id == "A09"))
        ).one()
        verifier = await make_job(session, workflow, status="SUCCEEDED", attempt=1)
        verifier.job_type = "LinkVerificationJob"
        verifier.owner_agent_id = "A09"
        verifier.object_type = "incidents"
        verifier.object_id = incident_id
        verifier.success_contract = {"output_model": "IncidentResult"}
        verifier.input = {"resolution_result_id": str(result_id)}
        verifier.updated_at = resolved_at
        resolution_job_id = verifier.id
        resolution = IncidentResult.model_validate(
            {
                "result_id": result_id,
                "incident_id": incident_id,
                "incident_type": "BROKEN_LINK",
                "status": "RESOLVED",
                "affected_object_type": "asset_links",
                "affected_object_id": link_id,
                "affected_version": 1,
                "opening_event": EventName.BROKEN_LINK_DETECTED,
                "opening_job_id": released.job_id,
                "safe_detail": "Fixture incident resolution",
                "evidence": (
                    {
                        "evidence_id": uuid4(),
                        "evidence_type": "fixture_incident",
                        "source_reference": "fixture://opening",
                        "observed_at": opened_at,
                        "safe_summary": "Opening evidence cannot prove a fresh link read",
                    },
                ),
                "resolution_job_id": resolution_job_id,
                "resolution_result_reference": "fixture://resolution",
                "opened_at": opened_at,
                "resolved_at": resolved_at,
            },
            strict=False,
        )
        output = resolution.model_dump(mode="json")
        if substitution == "resolution_result":
            output["incident_id"] = str(uuid4())
        if substitution == "result_id":
            output["result_id"] = str(uuid4())
        session.add(
            t.AgentRun(
                id=resolution_run_id,
                job_id=resolution_job_id,
                agent_definition_id=qa_run.agent_definition_id,
                agent_id="A09",
                agent_definition_version=qa_run.agent_definition_version,
                prompt_version_id=qa_run.prompt_version_id,
                prompt_reference=qa_run.prompt_reference,
                prompt_sha256=qa_run.prompt_sha256,
                job_attempt=1,
                status="SUCCESS",
                output={"incident_result": output},
                started_at=opened_at,
                completed_at=resolved_at,
            )
        )
        incident_link_id = link_id
        if substitution == "affected_link":
            other_link = await session.scalar(
                select(t.AssetLink.id).where(t.AssetLink.id != link_id).limit(1)
            )
            assert other_link is not None
            incident_link_id = other_link
        session.add(
            Incident(
                id=incident_id,
                workflow_id=workflow.id,
                shop_id=workflow.shop_id,
                incident_type="BROKEN_LINK",
                incident_state="RESOLVED",
                affected_object_type="asset_links",
                affected_object_id=incident_link_id,
                opened_by_job_id=released.job_id,
                resolved_by_job_id=resolution_job_id,
                opened_at=opened_at,
                resolved_at=resolved_at,
            )
        )
        unknown_job = await make_job(
            session,
            workflow,
            status="UNCERTAIN_EXTERNAL_EFFECT",
            attempt=1,
            retry_class="RECONCILE_FIRST",
        )
        session.add_all(
            [
                t.IdempotencyRecord(
                    idempotency_key=unknown_key,
                    job_id=unknown_job.id,
                    operation="notification_create",
                    side_effect_class="EXTERNAL_WRITE",
                    reserved_at=opened_at,
                ),
                t.EffectAttempt(
                    idempotency_key=unknown_key,
                    job_id=unknown_job.id,
                    provider="notion",
                    operation="notification_create",
                    effect_state="UNKNOWN",
                    observed_at=opened_at,
                ),
                Incident(
                    workflow_id=workflow.id,
                    shop_id=workflow.shop_id,
                    incident_type="UNCERTAIN_EXTERNAL_EFFECT",
                    incident_state="OPEN",
                    affected_object_type="jobs",
                    affected_object_id=unknown_job.id,
                    opened_by_job_id=unknown_job.id,
                    opened_at=opened_at,
                ),
            ]
        )

    snapshot = released.artifact_path.with_name(SNAPSHOT)
    original_bytes = snapshot.read_bytes()
    completion_reads: list[UUID] = []
    fresh_reads: list[UUID] = []
    verify_build = link_probe.verify_variant_build_completion
    observe_link = link_probe._observe_fixture_link  # pyright: ignore[reportPrivateUsage]

    async def substitute_after_readback(
        session: AsyncSession,
        *,
        job: Job,
        payload: dict[str, object],
        occurred_at: datetime,
        evidence_root: Path,
    ) -> VerifiedVariantBuildCompletion:
        result = await verify_build(
            session, job=job, payload=payload, occurred_at=occurred_at, evidence_root=evidence_root
        )
        completion_reads.append(result.build_result_id)
        if substitution == "snapshot":
            snapshot.write_bytes(original_bytes + b" ")
        return result

    during_probe = substitution is not None and substitution.startswith("during_probe_")
    committed: list[object] | None = None

    async def record_fresh_read(
        data: bytes, page_id: str, observed_variant_id: UUID
    ) -> link_probe.FixtureVariantLinkObservation:
        nonlocal committed
        fresh_reads.append(observed_variant_id)
        if during_probe:
            async with session_factory.begin() as writer:
                await writer.execute(text("SET LOCAL lock_timeout = '2s'"))
                if substitution == "during_probe_run":
                    run = await writer.get_one(t.AgentRun, resolution_run_id)
                    run.output = {"incident_result": {**output, "result_id": str(uuid4())}}
                elif substitution == "during_probe_version_type":
                    assert type(output["affected_version"]) is int
                    assert output["affected_version"] == 1
                    await writer.execute(
                        update(t.AgentRun)
                        .where(t.AgentRun.id == resolution_run_id)
                        .values(output={"incident_result": {**output, "affected_version": True}})
                    )
                elif substitution == "during_probe_link":
                    affected = await writer.get_one(t.AssetLink, link_id)
                    affected.link_reference = "changed"
                else:
                    incident = await writer.get_one(Incident, incident_id)
                    incident.resolved_at = resolved_at + timedelta(seconds=1)
                await writer.flush()
                committed = await _readback(writer)
        return await observe_link(data, page_id, observed_variant_id)

    monkeypatch.setattr(link_probe, "verify_variant_build_completion", substitute_after_readback)
    monkeypatch.setattr(link_probe, "_observe_fixture_link", record_fresh_read)

    async def verify(session: AsyncSession) -> link_probe.SimulationIncidentLinkVerification:
        return await link_probe.verify_simulation_incident_link(
            session,
            incident_id=incident_id,
            publication_job_id=pending_publication,
            evidence_root=released.evidence_root,
        )

    async with session_factory.begin() as session:
        before = await _readback(session)
        if substitution is None:
            observation = await verify(session)
            assert observation.incident_id == incident_id
            assert observation.affected_link_id == link_id
            assert observation.resolution_job_id == resolution_job_id
            assert observation.resolution_run_id == resolution_run_id
            assert observation.resolution_result_id == result_id
            assert observation.resolved_at == resolved_at
            assert observation.publication_job_id == pending_publication
            assert observation.build_result_id == released.build_result_id
            assert observation.link.variant_id == variant_id
            assert observation.link.link_fingerprint == fingerprint
            assert observation == await verify(session)
        else:
            with pytest.raises(link_probe.VariantLinkVerificationError):
                await verify(session)

        dispatcher = EventDispatcher(UnitOfWork(session))
        with pytest.raises(VariantSuccessorError, match="incident link verification"):
            await dispatcher.dispatch(
                event_name=EventName.VARIANT_LINKS_VERIFIED,
                workflow_id=released.workflow_id,
                job_id=resolution_job_id,
                aggregate_type="incidents",
                aggregate_id=incident_id,
                occurred_at=resolved_at,
            )
        with pytest.raises(VariantSuccessorError, match="ScreenshotJob"):
            await dispatcher.dispatch(
                event_name=EventName.VARIANT_LINKS_VERIFIED,
                workflow_id=released.workflow_id,
                job_id=pending_publication,
                aggregate_type="Job",
                aggregate_id=pending_publication,
                occurred_at=resolved_at,
            )
        with pytest.raises(VariantSuccessorError, match="ScreenshotJob"):
            await dispatcher.factory.create_successors(
                event_name=EventName.VARIANT_LINKS_VERIFIED,
                workflow_id=released.workflow_id,
                parent_job_id=resolution_job_id,
                aggregate_type="incidents",
                aggregate_id=incident_id,
                occurred_at=resolved_at,
            )

    if during_probe:
        assert committed is not None and not strict_json_equal(committed, before)
        before = committed
    assert fresh_reads == [variant_id] * (2 if substitution is None else int(during_probe))
    read_count = {None: 2, "snapshot": 1}.get(substitution, int(during_probe))
    assert completion_reads == [released.build_result_id] * read_count
    expected_bytes = original_bytes + b" " if substitution == "snapshot" else original_bytes
    assert snapshot.read_bytes() == expected_bytes
    async with session_factory() as session:
        assert strict_json_equal(await _readback(session), before)
        if substitution == "during_probe_version_type":
            run = await session.get_one(t.AgentRun, resolution_run_id)
            assert run.output["incident_result"]["affected_version"] is True
        for link in await session.scalars(select(t.AssetLink)):
            assert link.verification_result == "UNKNOWN"
            assert link.verified_at is None
        for variant in await session.scalars(select(t.ProductVariant)):
            assert variant.links_verified_at is None
        attempt = (await session.scalars(select(t.EffectAttempt))).one()
        assert attempt.effect_state == "UNKNOWN"
        assert attempt.provider_object_id is None
        reservation = (await session.scalars(select(t.IdempotencyRecord))).one()
        assert reservation.idempotency_key == attempt.idempotency_key == unknown_key
        assert reservation.completed_at is None
        unknown = (
            await session.scalars(
                select(Incident).where(Incident.incident_type == "UNCERTAIN_EXTERNAL_EFFECT")
            )
        ).one()
        assert unknown.incident_state == "OPEN"
        assert unknown.resolved_at is unknown.resolved_by_job_id is None
