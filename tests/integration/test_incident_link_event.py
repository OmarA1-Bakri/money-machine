"""Uncorroborated incident resolutions cannot authorize variant link events."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.domain.events import EventName
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.orchestration.variant_successor import VariantSuccessorError
from money_machine.persistence.tables import Event, Incident, Job
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.factories import NOW, make_job, make_shop, make_workflow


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
