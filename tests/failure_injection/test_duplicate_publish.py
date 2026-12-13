"""Failure injection for the durable simulation-only publication step.

The publication step may dispatch only through an injected in-process simulator.
A duplicate event, a restart on a new database session, a concurrent redelivery and a
lost response must never publish twice. Confirmation comes only from a separate
simulated listing readback, never from the write call's return value. A conflicting
readback refuses to confirm. The live world is never touched.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from money_machine.config.runtime import DatabaseSettings
from money_machine.domain.enums import JobStatus
from money_machine.orchestration.engine import (
    EngineError,
    InvalidRetryError,
    retry_failed_job,
)
from money_machine.orchestration.engine import (
    reconcile_uncertain_effect as operator_reconcile,
)
from money_machine.orchestration.leases import claim_ready_job, reclaim_expired_leases
from money_machine.orchestration.reconciliation import (
    EffectState,
    ReconciliationResult,
    apply_reconciliation_result,
    reconcile_uncertain_effect,
)
from money_machine.orchestration.workflows.publish_listing import (
    PublicationOutcomeUnknown,
    PublicationReconciliationConflict,
    PublicationRefused,
    PublicationStepResult,
    SimulatedEtsyPublication,
    SimulatedListing,
    publish_listing_simulation,
)
from money_machine.persistence import tables as t
from money_machine.persistence.database import create_engine, create_session_factory
from tests.integration.alembic_support import upgrade
from tests.integration.factories import (
    NOW,
    make_agent_run,
    make_job,
    make_shop,
    make_workflow,
    money,
    new_id,
)

PACKAGE_SHA256 = "c" * 64
PROVIDER_LISTING_ID = "2001"
DRIFTED_PACKAGE_SHA256 = "d" * 64


@dataclass(frozen=True)
class SeededPublication:
    """One persisted draft, immutable version, passing preflight and publish job."""

    job_id: UUID
    other_job_id: UUID
    version_id: UUID
    listing_id: UUID
    provider_listing_id: str
    package_sha256: str
    effect_key: str


@pytest.fixture
async def migrated_url(test_database: str, repository_root: Path) -> AsyncGenerator[str]:
    """A throwaway database at head revision, without the integration conftest."""
    await asyncio.to_thread(upgrade, test_database, repository_root)
    yield test_database


@pytest.fixture
async def engine(migrated_url: str) -> AsyncGenerator[AsyncEngine]:
    """An engine bound to the throwaway database."""
    created = create_engine(DatabaseSettings(url=migrated_url))
    try:
        yield created
    finally:
        await created.dispose()


@pytest.fixture
def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Fresh sessions, so a restart is a genuinely separate transaction."""
    return create_session_factory(engine)


@pytest.fixture
async def seeded(session_factory: async_sessionmaker[AsyncSession]) -> SeededPublication:
    """Persist the smallest publishable lineage the step accepts."""
    async with session_factory() as session:
        seeded = await _seed_publication(session)
        await session.commit()
    return seeded


async def _seed_publication(session: AsyncSession) -> SeededPublication:
    shop = await make_shop(session)
    workflow = await make_workflow(session, shop)
    spec_job = await make_job(session, workflow, status="SUCCEEDED", attempt=1)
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
    listing = t.EtsyListing(
        id=new_id(),
        shop_id=shop.id,
        product_id=product.id,
        provider_listing_id=PROVIDER_LISTING_ID,
        listing_state="DRAFT",
    )
    session.add(listing)
    await session.flush()
    version = t.ListingVersion(
        id=new_id(),
        listing_id=listing.id,
        product_id=product.id,
        spec_id=spec.id,
        producing_job_id=spec_job.id,
        qa_result_id=None,
        listing_version=1,
        title="Test planner",
        currency="USD",
        price=money("5.00"),
        anchor_price=money("7.00"),
        quantity=1,
        rule_version="test",
        package_sha256=PACKAGE_SHA256,
        created_at=NOW,
    )
    session.add(version)
    await session.flush()
    preflight_job = await make_job(session, workflow, status="SUCCEEDED", attempt=1)
    preflight_job.job_type = "PreflightJob"
    preflight_job.object_type = "listing_versions"
    preflight_job.object_id = version.id
    session.add(
        t.PreflightResult(
            id=new_id(),
            listing_version_id=version.id,
            job_id=preflight_job.id,
            outcome="PASS",
            listing_package_sha256=version.package_sha256,
            checks=[],
            repair_job_types=[],
            completed_at=NOW,
        )
    )
    effect_key = f"ETSY_PUBLISH:{version.id}"
    job = t.Job(
        id=new_id(),
        workflow_id=workflow.id,
        job_type="PublishListingJob",
        object_type="listing_versions",
        object_id=version.id,
        owner_agent_id="A13",
        status=JobStatus.READY.value,
        input={
            "listing_version_id": str(version.id),
            "package_sha256": version.package_sha256,
        },
        success_contract={"output_model": "AgentResult"},
        scheduled_at=NOW,
        attempt=0,
        max_attempts=3,
        idempotency_key=effect_key,
        side_effect_class="EXTERNAL_WRITE",
        retry_class="RECONCILE_FIRST",
        allowed_mode="simulation",
        version=1,
    )
    session.add(job)
    await session.flush()
    other_job = await make_job(session, workflow, status="SUCCEEDED", attempt=1)
    return SeededPublication(
        job_id=job.id,
        other_job_id=other_job.id,
        version_id=version.id,
        listing_id=listing.id,
        provider_listing_id=PROVIDER_LISTING_ID,
        package_sha256=PACKAGE_SHA256,
        effect_key=effect_key,
    )


class _DriftedReadback(SimulatedEtsyPublication):
    """Return a different version/package than the one this job requested."""

    def __init__(self, *, other_version_id: UUID) -> None:
        super().__init__()
        self._other_version_id = other_version_id
        self.drift = False

    async def readback(self, *, provider_listing_id: str) -> SimulatedListing | None:
        if self.drift:
            return SimulatedListing(
                provider_listing_id=provider_listing_id,
                listing_version_id=self._other_version_id,
                package_sha256=DRIFTED_PACKAGE_SHA256,
                effect_idempotency_key=f"ETSY_PUBLISH:{self._other_version_id}",
            )
        return await super().readback(provider_listing_id=provider_listing_id)


class _PausedPublish(SimulatedEtsyPublication):
    """Hold the write open so a second session can be started deterministically."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def publish(
        self,
        *,
        provider_listing_id: str,
        listing_version_id: UUID,
        package_sha256: str,
        effect_idempotency_key: str,
    ) -> None:
        self.entered.set()
        await self.release.wait()
        await super().publish(
            provider_listing_id=provider_listing_id,
            listing_version_id=listing_version_id,
            package_sha256=package_sha256,
            effect_idempotency_key=effect_idempotency_key,
        )


async def _rows(
    session: AsyncSession, effect_key: str
) -> tuple[list[t.EffectAttempt], list[t.Receipt], t.IdempotencyRecord | None]:
    attempts = list(
        (
            await session.scalars(
                select(t.EffectAttempt)
                .where(t.EffectAttempt.idempotency_key == effect_key)
                .order_by(t.EffectAttempt.reconciliation_attempt)
            )
        ).all()
    )
    receipts = list(
        (
            await session.scalars(select(t.Receipt).where(t.Receipt.idempotency_key == effect_key))
        ).all()
    )
    record = (
        await session.scalars(
            select(t.IdempotencyRecord).where(t.IdempotencyRecord.idempotency_key == effect_key)
        )
    ).one_or_none()
    return attempts, receipts, record


async def _mutate_job(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: UUID,
    **fields: object,
) -> None:
    async with session_factory() as session:
        job = await session.get(t.Job, job_id)
        assert job is not None
        for name, value in fields.items():
            setattr(job, name, value)
        await session.commit()


async def _count(session: AsyncSession, table: type[t.Identified]) -> int:
    return int(await session.scalar(select(func.count()).select_from(table)) or 0)


async def _force_receipt(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
    *,
    job_id: UUID | None = None,
    autonomy_mode: str = "simulation",
    package_sha256: str | None = None,
    simulation: bool = True,
) -> None:
    """Rewrite one receipt only to simulate a corrupted ledger, then re-arm its trigger."""
    async with session_factory() as session:
        await session.execute(text("ALTER TABLE receipts DISABLE TRIGGER receipts_are_append_only"))
        await session.execute(
            update(t.Receipt)
            .where(t.Receipt.idempotency_key == seeded.effect_key)
            .values(
                job_id=job_id or seeded.job_id,
                autonomy_mode=autonomy_mode,
                safe_detail={
                    "listing_version_id": str(seeded.version_id),
                    "package_sha256": package_sha256 or seeded.package_sha256,
                    "readback": "matched",
                    "simulation": simulation,
                },
            )
        )
        await session.commit()
        await session.execute(text("ALTER TABLE receipts ENABLE TRIGGER receipts_are_append_only"))
        await session.commit()


async def _clear_completion(
    session_factory: async_sessionmaker[AsyncSession],
    effect_key: str,
) -> None:
    async with session_factory() as session:
        record = (
            await session.scalars(
                select(t.IdempotencyRecord).where(t.IdempotencyRecord.idempotency_key == effect_key)
            )
        ).one()
        record.completed_at = None
        await session.commit()


async def test_first_publication_is_simulation_only_and_confirmed_by_readback(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    now = NOW + timedelta(hours=1)

    async with session_factory() as session:
        result = await publish_listing_simulation(
            session, job_id=seeded.job_id, simulator=simulator, now=now
        )

    assert result.mode == "simulation"
    assert result.executed is True
    assert result.replayed is False
    assert result.effect_state == "CONFIRMED"
    assert result.provider_listing_id == seeded.provider_listing_id
    assert simulator.publish_calls == 1
    assert simulator.readback_calls == 1
    assert dict(simulator.live_state) == {}

    async with session_factory() as session:
        job = await session.get(t.Job, seeded.job_id)
        assert job is not None
        assert job.status == JobStatus.SUCCEEDED.value
        assert job.attempt == 1
        attempts, receipts, record = await _rows(session, seeded.effect_key)
        assert [(row.reconciliation_attempt, row.effect_state) for row in attempts] == [
            (0, "UNKNOWN"),
            (1, "CONFIRMED"),
        ]
        assert attempts[1].provider_object_id == seeded.provider_listing_id
        assert len(receipts) == 1
        assert receipts[0].autonomy_mode == "simulation"
        assert receipts[0].effect_state == "CONFIRMED"
        assert receipts[0].operation == "etsy.publish_listing"
        assert receipts[0].provider_object_id == seeded.provider_listing_id
        assert record is not None
        assert record.completed_at == now
        listing = await session.get(t.EtsyListing, seeded.listing_id)
        assert listing is not None
        assert listing.listing_state == "ACTIVE"
        assert listing.published_at == now


async def test_duplicate_delivery_and_restart_do_not_publish_again(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    now = NOW + timedelta(hours=1)

    async with session_factory() as session:
        first = await publish_listing_simulation(
            session, job_id=seeded.job_id, simulator=simulator, now=now
        )
    async with session_factory() as session:
        same_session_restart = await publish_listing_simulation(
            session, job_id=seeded.job_id, simulator=simulator, now=now
        )
    async with session_factory() as session:
        new_session_restart = await publish_listing_simulation(
            session, job_id=seeded.job_id, simulator=simulator, now=now
        )

    assert first.executed is True
    for replay in (same_session_restart, new_session_restart):
        assert replay.executed is False
        assert replay.replayed is True
        assert replay.receipt_id == first.receipt_id
    assert simulator.publish_calls == 1
    assert simulator.readback_calls == 1
    assert dict(simulator.live_state) == {}

    async with session_factory() as session:
        job = await session.get(t.Job, seeded.job_id)
        assert job is not None
        assert job.status == JobStatus.SUCCEEDED.value
        attempts, receipts, record = await _rows(session, seeded.effect_key)
        assert len(attempts) == 2
        assert len(receipts) == 1
        assert record is not None
        assert record.completed_at is not None


async def test_lost_response_reconciles_without_republishing(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    simulator.lose_next_response()
    now = NOW + timedelta(hours=1)

    with pytest.raises(PublicationOutcomeUnknown):
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=now
            )

    assert simulator.publish_calls == 1
    assert simulator.readback_calls == 0
    async with session_factory() as session:
        job = await session.get(t.Job, seeded.job_id)
        assert job is not None
        assert job.status == JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value
        attempts, receipts, record = await _rows(session, seeded.effect_key)
        assert [(row.reconciliation_attempt, row.effect_state) for row in attempts] == [
            (0, "UNKNOWN")
        ]
        assert receipts == []
        assert record is not None
        assert record.completed_at is None

    async with session_factory() as session:
        recovered = await publish_listing_simulation(
            session, job_id=seeded.job_id, simulator=simulator, now=now + timedelta(minutes=1)
        )

    assert recovered.executed is False
    assert recovered.replayed is True
    assert simulator.publish_calls == 1
    assert simulator.readback_calls == 1
    async with session_factory() as session:
        job = await session.get(t.Job, seeded.job_id)
        assert job is not None
        assert job.status == JobStatus.SUCCEEDED.value
        attempts, receipts, _ = await _rows(session, seeded.effect_key)
        assert [(row.reconciliation_attempt, row.effect_state) for row in attempts] == [
            (0, "UNKNOWN"),
            (1, "CONFIRMED"),
        ]
        assert len(receipts) == 1


async def test_conflicting_readback_refuses_to_confirm_and_never_retries(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = _DriftedReadback(other_version_id=uuid4())
    simulator.lose_next_response()
    now = NOW + timedelta(hours=1)

    with pytest.raises(PublicationOutcomeUnknown):
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=now
            )
    simulator.drift = True

    for _attempt in range(2):
        with pytest.raises(PublicationReconciliationConflict):
            async with session_factory() as session:
                await publish_listing_simulation(
                    session, job_id=seeded.job_id, simulator=simulator, now=now
                )

    assert simulator.publish_calls == 1
    async with session_factory() as session:
        job = await session.get(t.Job, seeded.job_id)
        assert job is not None
        assert job.status == JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value
        attempts, receipts, record = await _rows(session, seeded.effect_key)
        assert [(row.reconciliation_attempt, row.effect_state) for row in attempts] == [
            (0, "UNKNOWN")
        ]
        assert receipts == []
        assert record is not None
        assert record.completed_at is None


async def test_concurrent_redelivery_dispatches_once(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = _PausedPublish()
    now = NOW + timedelta(hours=1)

    async def first() -> PublicationStepResult:
        async with session_factory() as session:
            return await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=now
            )

    async def second() -> PublicationStepResult:
        async with session_factory() as session:
            return await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=now
            )

    winner = asyncio.create_task(first())
    await asyncio.wait_for(simulator.entered.wait(), timeout=5)
    loser = asyncio.create_task(second())
    with pytest.raises(PublicationOutcomeUnknown):
        await loser
    simulator.release.set()
    result = await winner

    assert result.executed is True
    assert simulator.publish_calls == 1
    async with session_factory() as session:
        replay = await publish_listing_simulation(
            session, job_id=seeded.job_id, simulator=simulator, now=now
        )
    assert replay.executed is False
    assert replay.replayed is True
    assert simulator.publish_calls == 1
    async with session_factory() as session:
        job = await session.get(t.Job, seeded.job_id)
        assert job is not None
        assert job.status == JobStatus.SUCCEEDED.value
        attempts, receipts, _ = await _rows(session, seeded.effect_key)
        assert len(attempts) == 2
        assert len(receipts) == 1


async def test_generic_confirmation_cannot_replace_simulator_readback(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    simulator.lose_next_response()
    async with session_factory() as session:
        with pytest.raises(PublicationOutcomeUnknown):
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )
        attempts, _, _ = await _rows(session, seeded.effect_key)
        initial = attempts[0]
        session.add(
            t.EffectAttempt(
                idempotency_key=initial.idempotency_key,
                job_id=initial.job_id,
                provider=initial.provider,
                operation=initial.operation,
                effect_state="CONFIRMED",
                provider_object_id="2002",
                reconciliation_attempt=1,
                observed_at=NOW,
            )
        )
        await session.commit()

    restarted = SimulatedEtsyPublication()
    async with session_factory() as session:
        with pytest.raises(PublicationOutcomeUnknown):
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=restarted, now=NOW
            )
        _, receipts, record = await _rows(session, seeded.effect_key)
        assert receipts == []
        assert record is not None and record.completed_at is None
    assert restarted.publish_calls == 0
    assert restarted.readback_calls == 1


async def test_provider_remap_cannot_redirect_confirmation(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = _PausedPublish()

    async def publish() -> PublicationStepResult:
        async with session_factory() as session:
            return await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    other_provider_id = "2002"
    pending = asyncio.create_task(publish())
    try:
        await asyncio.wait_for(simulator.entered.wait(), timeout=5)
        async with session_factory() as session:
            listing = await session.get(t.EtsyListing, seeded.listing_id)
            assert listing is not None
            listing.provider_listing_id = other_provider_id
            await session.commit()
    finally:
        simulator.release.set()
    with pytest.raises(PublicationReconciliationConflict):
        await asyncio.wait_for(pending, timeout=5)

    restarted = SimulatedEtsyPublication()
    await restarted.publish(
        provider_listing_id=other_provider_id,
        listing_version_id=seeded.version_id,
        package_sha256=seeded.package_sha256,
        effect_idempotency_key=seeded.effect_key,
    )
    async with session_factory() as session:
        with pytest.raises(PublicationReconciliationConflict):
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=restarted, now=NOW
            )
        attempts, receipts, record = await _rows(session, seeded.effect_key)
        assert len(attempts) == 1
        assert attempts[0].provider_object_id == seeded.provider_listing_id
        assert receipts == []
        assert record is not None and record.completed_at is None
        listing = await session.get(t.EtsyListing, seeded.listing_id)
        assert listing is not None and listing.listing_state == "DRAFT"
    assert simulator.publish_calls == 1
    assert restarted.publish_calls == 1
    assert restarted.readback_calls == 0


@pytest.mark.parametrize("entry_point", ["operator-confirmed", "operator-absent", "query", "apply"])
async def test_reclaimed_worker_cannot_finalize_and_new_owner_reconciles(
    entry_point: str,
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = _PausedPublish()
    lease_duration = timedelta(minutes=1)
    async with session_factory() as session:
        job = await claim_ready_job(
            session, worker_id="old-worker", now=NOW, lease_duration=lease_duration
        )
        assert job is not None and job.id == seeded.job_id
        assert job.lease_expires_at == NOW + lease_duration
        job.attempt = 1
        await session.commit()

    async def publish() -> PublicationStepResult:
        async with session_factory() as session:
            return await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW, worker_id="old-worker"
            )

    reclaimed_at = NOW + lease_duration
    pending = asyncio.create_task(publish())
    try:
        await asyncio.wait_for(simulator.entered.wait(), timeout=5)
        async with session_factory() as session:
            reclaimed = await reclaim_expired_leases(session, now=reclaimed_at)
            await session.commit()
    finally:
        simulator.release.set()
    with pytest.raises(PublicationRefused, match="JOB_OWNERSHIP"):
        await asyncio.wait_for(pending, timeout=5)
    assert [job.id for job in reclaimed] == [seeded.job_id]

    async with session_factory() as session:
        job = await session.get(t.Job, seeded.job_id)
        assert job is not None and job.status == JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value
        assert job.attempt == 2
        assert job.lease_owner is None and job.lease_expires_at is None and job.heartbeat_at is None
        attempts, receipts, record = await _rows(session, seeded.effect_key)
        assert [row.effect_state for row in attempts] == ["UNKNOWN"]
        dispatch_attempt_id = attempts[0].id
        assert receipts == []
        assert record is not None and record.completed_at is None
        reservation_id = record.id
        if entry_point.startswith("operator-"):
            state = entry_point.removeprefix("operator-").upper()
            with pytest.raises(EngineError, match="canonical publication readback"):
                await operator_reconcile(
                    session,
                    job_id=seeded.job_id,
                    effect_state=state,
                    provider_object_id=seeded.provider_listing_id if state == "CONFIRMED" else None,
                    now=reclaimed_at,
                )
        elif entry_point == "query":
            reconciler = AsyncMock()
            reconciler.query_effect_state.return_value = (EffectState.ABSENT, None)
            with pytest.raises(ValueError, match="canonical publication readback"):
                await reconcile_uncertain_effect(
                    session, job_id=seeded.job_id, reconciler=reconciler, now=reclaimed_at
                )
            reconciler.query_effect_state.assert_not_awaited()
        else:
            forged = ReconciliationResult(
                effect_state=EffectState.CONFIRMED,
                next_job_status=JobStatus.SUCCEEDED,
                reconciliation_attempt=1,
                provider_object_id=seeded.provider_listing_id,
                reason="caller assertion",
            )
            with pytest.raises(ValueError, match="canonical publication readback"):
                await apply_reconciliation_result(
                    session, job_id=seeded.job_id, result=forged, now=reclaimed_at
                )
        with pytest.raises(InvalidRetryError):
            await retry_failed_job(session, job_id=seeded.job_id, now=reclaimed_at)
        attempts, receipts, record = await _rows(session, seeded.effect_key)
        assert [(row.id, row.effect_state) for row in attempts] == [
            (dispatch_attempt_id, "UNKNOWN")
        ]
        assert receipts == []
        assert record is not None and record.id == reservation_id and record.completed_at is None
        claimed = await claim_ready_job(
            session, worker_id="new-worker", now=reclaimed_at, lease_duration=lease_duration
        )
        assert claimed is None
        await session.commit()

    assert simulator.publish_calls == 1
    assert simulator.readback_calls == 1
    async with session_factory() as session:
        with pytest.raises(PublicationRefused, match="JOB_OWNERSHIP"):
            await publish_listing_simulation(
                session,
                job_id=seeded.job_id,
                simulator=simulator,
                now=reclaimed_at,
                worker_id="old-worker",
            )
        assert simulator.readback_calls == 1
        recovered = await publish_listing_simulation(
            session,
            job_id=seeded.job_id,
            simulator=simulator,
            now=reclaimed_at,
            worker_id=None,
        )
    assert not recovered.executed and recovered.replayed
    assert simulator.publish_calls == 1
    assert simulator.readback_calls == 2
    async with session_factory() as session:
        job = await session.get(t.Job, seeded.job_id)
        assert job is not None and job.status == JobStatus.SUCCEEDED.value
        assert job.attempt == 2
        assert job.lease_owner is None and job.lease_expires_at is None and job.heartbeat_at is None
        attempts, receipts, record = await _rows(session, seeded.effect_key)
        assert [row.effect_state for row in attempts] == ["UNKNOWN", "CONFIRMED"]
        assert attempts[0].id == dispatch_attempt_id
        assert len(receipts) == 1 and receipts[0].id == recovered.receipt_id
        assert record is not None and record.id == reservation_id
        assert record.completed_at is not None


@pytest.mark.parametrize("mode", ["live", "draft"])
async def test_non_simulation_mode_is_refused_before_any_effect(
    mode: str,
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    await _mutate_job(session_factory, seeded.job_id, allowed_mode=mode)

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "MODE_NOT_SIMULATION"
    assert simulator.publish_calls == 0
    assert simulator.readback_calls == 0
    async with session_factory() as session:
        job = await session.get(t.Job, seeded.job_id)
        assert job is not None
        assert job.status == JobStatus.READY.value
        assert await _count(session, t.IdempotencyRecord) == 0
        assert await _count(session, t.Receipt) == 0
        assert await _count(session, t.EffectAttempt) == 0


async def test_mismatched_package_is_refused_before_any_effect(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    await _mutate_job(
        session_factory,
        seeded.job_id,
        input={
            "listing_version_id": str(seeded.version_id),
            "package_sha256": DRIFTED_PACKAGE_SHA256,
        },
    )

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "PACKAGE_MISMATCH"
    assert simulator.publish_calls == 0
    assert simulator.readback_calls == 0
    async with session_factory() as session:
        assert await _count(session, t.IdempotencyRecord) == 0


async def test_wrong_idempotency_key_is_refused_before_any_effect(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    await _mutate_job(
        session_factory,
        seeded.job_id,
        idempotency_key=f"ETSY_PUBLISH:{uuid4()}",
    )

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "IDEMPOTENCY_KEY_MISMATCH"
    assert simulator.publish_calls == 0
    assert simulator.readback_calls == 0
    async with session_factory() as session:
        assert await _count(session, t.IdempotencyRecord) == 0


async def test_missing_package_input_is_refused_before_any_effect(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    await _mutate_job(
        session_factory,
        seeded.job_id,
        input={"listing_version_id": str(seeded.version_id)},
    )

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "PACKAGE_INPUT"
    assert simulator.publish_calls == 0
    assert simulator.readback_calls == 0
    async with session_factory() as session:
        assert await _count(session, t.IdempotencyRecord) == 0


@pytest.mark.parametrize(
    ("wrong_job", "mode", "package_sha256", "simulation"),
    [
        (True, "simulation", PACKAGE_SHA256, True),
        (False, "live", PACKAGE_SHA256, True),
        (False, "simulation", DRIFTED_PACKAGE_SHA256, True),
        (False, "simulation", PACKAGE_SHA256, False),
    ],
)
async def test_replay_rejects_a_receipt_bound_to_another_effect(
    wrong_job: bool,
    mode: str,
    package_sha256: str,
    simulation: bool,
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    async with session_factory() as session:
        await publish_listing_simulation(
            session, job_id=seeded.job_id, simulator=simulator, now=NOW
        )
    await _force_receipt(
        session_factory,
        seeded,
        job_id=seeded.other_job_id if wrong_job else seeded.job_id,
        autonomy_mode=mode,
        package_sha256=package_sha256,
        simulation=simulation,
    )

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "RECEIPT_MISMATCH"
    assert simulator.publish_calls == 1
    assert simulator.readback_calls == 1


async def test_confirmation_rejects_a_tampered_existing_receipt(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    async with session_factory() as session:
        await publish_listing_simulation(
            session, job_id=seeded.job_id, simulator=simulator, now=NOW
        )
    await _force_receipt(session_factory, seeded, package_sha256=DRIFTED_PACKAGE_SHA256)
    await _clear_completion(session_factory, seeded.effect_key)

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "RECEIPT_MISMATCH"
    assert simulator.publish_calls == 1


async def test_mismatched_version_is_refused_before_any_effect(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    await _mutate_job(session_factory, seeded.job_id, object_id=uuid4())

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "VERSION_MISMATCH"
    assert simulator.publish_calls == 0
    assert simulator.readback_calls == 0
    async with session_factory() as session:
        assert await _count(session, t.IdempotencyRecord) == 0


async def test_wrong_job_identity_is_refused_before_any_effect(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    await _mutate_job(session_factory, seeded.job_id, job_type="DraftListingJob")

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "JOB_TYPE"
    assert simulator.publish_calls == 0
    async with session_factory() as session:
        assert await _count(session, t.IdempotencyRecord) == 0


async def test_missing_preflight_is_refused_before_any_effect(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    async with session_factory() as session:
        await session.execute(
            delete(t.PreflightResult).where(
                t.PreflightResult.listing_version_id == seeded.version_id
            )
        )
        await session.commit()

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "MISSING_PREFLIGHT"
    assert simulator.publish_calls == 0
    assert simulator.readback_calls == 0
    async with session_factory() as session:
        assert await _count(session, t.IdempotencyRecord) == 0


async def test_failed_preflight_is_refused_before_any_effect(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    async with session_factory() as session:
        result = await session.scalars(
            select(t.PreflightResult).where(
                t.PreflightResult.listing_version_id == seeded.version_id
            )
        )
        preflight = result.one()
        preflight.outcome = "FAIL"
        preflight.repair_job_types = ["ListingRepairJob"]
        await session.commit()

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "PREFLIGHT_NOT_PASSED"
    assert simulator.publish_calls == 0
    async with session_factory() as session:
        assert await _count(session, t.IdempotencyRecord) == 0


async def test_publication_requires_a_draft_listing(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    async with session_factory() as session:
        listing = await session.get(t.EtsyListing, seeded.listing_id)
        assert listing is not None
        listing.listing_state = "ACTIVE"
        await session.commit()

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "LISTING_STATE"
    assert simulator.publish_calls == 0
    assert simulator.readback_calls == 0
    async with session_factory() as session:
        assert await _count(session, t.IdempotencyRecord) == 0


async def test_publication_requires_a_provider_listing_id(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: SeededPublication,
) -> None:
    simulator = SimulatedEtsyPublication()
    async with session_factory() as session:
        listing = await session.get(t.EtsyListing, seeded.listing_id)
        assert listing is not None
        listing.provider_listing_id = None
        await session.commit()

    with pytest.raises(PublicationRefused) as caught:
        async with session_factory() as session:
            await publish_listing_simulation(
                session, job_id=seeded.job_id, simulator=simulator, now=NOW
            )

    assert caught.value.code == "PROVIDER_LISTING_ID"
    assert simulator.publish_calls == 0
    async with session_factory() as session:
        assert await _count(session, t.IdempotencyRecord) == 0
