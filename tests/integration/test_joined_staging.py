"""One fresh fixture workflow from delivery through sale reconciliation."""

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from money_machine.application.simulated_delivery_package import (
    SimulatedDeliveryPackage,
    admit_simulated_preflight,
)
from money_machine.domain.events import EventName
from money_machine.orchestration.dependency_resolver import promote_pending_to_ready
from money_machine.orchestration.successor_factory import SuccessorFactory
from money_machine.orchestration.workflows.publish_listing import (
    PublicationRefused,
    SimulatedEtsyPublication,
    publish_listing_simulation,
)
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration import test_build_dispatch
from tests.integration.test_simulated_delivery_package import (
    claimed_qa as claimed_qa,
)
from tests.integration.test_simulated_delivery_package import (
    claimed_variant as claimed_variant,
)
from tests.integration.test_simulated_delivery_package import (
    delivery as delivery,
)
from tests.integration.test_simulated_delivery_package import (
    pending_publication as pending_publication,
)
from tests.integration.test_simulated_delivery_package import (
    released_variant as released_variant,
)
from tests.integration.test_simulated_delivery_package import (
    verified_claim as verified_claim,
)
from tests.integration.test_simulated_qa_worker import EXECUTED_DEDUPE
from tests.integration.test_simulated_sale_replay import exercise_sale_replay


@pytest.fixture(autouse=True)
def run_id(monkeypatch: pytest.MonkeyPatch) -> UUID:
    run = uuid4()

    async def fresh_shop(session: AsyncSession) -> t.Shop:
        shop = t.Shop(id=uuid4(), name=f"fixture:{run}", provider_shop_id=str(run.int % 10**15 + 1))
        session.add(shop)
        await session.flush()
        return shop

    monkeypatch.setattr(test_build_dispatch, "make_shop", fresh_shop)
    return run


async def test_missing_saved_preflight(
    run_id: UUID,
    delivery: SimulatedDeliveryPackage,
    tmp_path: Path,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    version = delivery.identity.listing_version_id
    when = delivery.qa_at + timedelta(seconds=1)
    verdict = await admit_simulated_preflight(
        session, package=delivery, evidence_root=tmp_path, completed_at=when
    )
    await session.commit()
    async with session_factory.begin() as writer:
        await writer.delete(await writer.get_one(t.PreflightResult, verdict.id))
    with pytest.raises(ValueError):
        await SuccessorFactory(UnitOfWork(session)).dispatch_simulated_publication(
            run_id=run_id, package=delivery, evidence_root=tmp_path, preflight_at=when
        )
    await session.commit()
    assert not (tmp_path / str(run_id) / str(version) / "fixture-marketplace.json").exists()
    async with session_factory() as read:
        listing = await read.get_one(t.EtsyListing, delivery.identity.listing_id)
        assert listing.provider_listing_id is None
        assert (
            await read.scalar(
                select(t.Job.id).where(
                    t.Job.object_id == version, t.Job.job_type == "PublishListingJob"
                )
            )
            is None
        )


@pytest.mark.parametrize("change", ["listing", "missing_pin", "both"])
async def test_draft_substitution(
    run_id: UUID,
    delivery: SimulatedDeliveryPackage,
    tmp_path: Path,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    change: str,
) -> None:
    when = delivery.qa_at + timedelta(seconds=1)
    await admit_simulated_preflight(
        session, package=delivery, evidence_root=tmp_path, completed_at=when
    )
    job_id = await SuccessorFactory(UnitOfWork(session)).dispatch_simulated_publication(
        run_id=run_id, package=delivery, evidence_root=tmp_path, preflight_at=when
    )
    await promote_pending_to_ready(session, job_id=job_id, now=when)
    await session.commit()
    async with session_factory.begin() as writer:
        job = await writer.get_one(t.Job, job_id)
        listing = await writer.get_one(t.EtsyListing, delivery.identity.listing_id)
        assert listing.provider_listing_id is not None
        if change == "missing_pin":
            job.input = {k: v for k, v in job.input.items() if k != "provider_listing_id"}
        else:
            listing.provider_listing_id = str(int(listing.provider_listing_id) + 1)
            if change == "both":
                job.input = {**job.input, "provider_listing_id": listing.provider_listing_id}

    simulator = SimulatedEtsyPublication()
    with pytest.raises(PublicationRefused, match="DRAFT_MISMATCH"):
        await publish_listing_simulation(
            session, job_id=job_id, simulator=simulator, now=when + timedelta(seconds=1)
        )
    assert simulator.publish_calls == simulator.readback_calls == 0
    async with session_factory() as read:
        assert (
            await read.scalar(select(t.EffectAttempt.id).where(t.EffectAttempt.job_id == job_id))
            is None
        )
        assert (
            await read.get_one(t.EtsyListing, delivery.identity.listing_id)
        ).published_at is None


@pytest.mark.parametrize("claimed_qa", [EXECUTED_DEDUPE], indirect=True)
async def test_joined_publication(
    run_id: UUID,
    delivery: SimulatedDeliveryPackage,
    tmp_path: Path,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await exercise_joined_publication(run_id, delivery, tmp_path, session, session_factory)


async def read_joined_jobs(
    read: AsyncSession, delivery: SimulatedDeliveryPackage, published: t.Job
) -> list[dict[str, str]]:
    version = delivery.identity
    primary_qa = await read.get_one(t.QaResult, delivery.primary_qa_result_id)
    build = await read.get_one(t.NotionBuild, version.build_id)
    assert (primary_qa.build_id, primary_qa.outcome) == (build.id, "PASS")
    assert (build.spec_id, build.product_id) == (version.spec_id, version.product_id)
    build_job = await read.get_one(t.Job, build.job_id)
    qa_job = await read.get_one(t.Job, primary_qa.job_id)
    handoff = await read.get_one(t.Job, delivery.job_id)
    variant_job = await read.get_one(t.Job, UUID(handoff.input["parent_job_id"]))
    (dedupe_job, dedupe_run, verdict, event) = (
        await read.execute(
            select(t.Job, t.AgentRun, t.DedupeResult, t.Event)
            .select_from(t.Job)
            .join(t.AgentRun, t.AgentRun.job_id == t.Job.id)
            .join(t.DedupeResult, t.DedupeResult.job_id == t.Job.id)
            .join(t.Event, t.Event.job_id == t.Job.id)
            .where(t.Job.workflow_id == published.workflow_id, t.Job.job_type == "DedupeJob")
            .where(t.Event.event_name == EventName.DEDUPE_PASSED)
        )
    ).one()
    assert (dedupe_job.object_id, verdict.spec_id, verdict.workflow_id, verdict.outcome) == (
        version.spec_id,
        version.spec_id,
        published.workflow_id,
        "PASS",
    )
    spec = await read.get_one(t.ProductSpec, version.spec_id)
    assert spec.product_id == version.product_id
    assert verdict.concept_fingerprint == spec.concept_fingerprint
    assert (event.aggregate_type, event.aggregate_id, event.workflow_id) == (
        "Job",
        dedupe_job.id,
        published.workflow_id,
    )
    assert dedupe_run.output["result_id"] == event.payload["result_id"] == str(verdict.id)
    assert build_job.input["dedupe_result_id"] == str(verdict.id)
    assert build_job.input["spec_id"] == variant_job.input["spec_id"] == str(spec.id)
    assert variant_job.input["qa_result_id"] == str(primary_qa.id)
    for parent, successor in zip(
        (dedupe_job, build_job, qa_job), (build_job, qa_job, variant_job), strict=True
    ):
        assert successor.input["parent_job_id"] == str(parent.id)
        dependency = (
            await read.scalars(
                select(t.JobDependency).where(t.JobDependency.job_id == successor.id)
            )
        ).one()
        assert dependency.depends_on_job_id == parent.id and dependency.satisfied_at is not None

    for job, agent, kind in (
        (dedupe_job, "A06", "DedupeJob"),
        (build_job, "A07", "ProductBuildJob"),
        (qa_job, "A09", "ProductQAJob"),
        (variant_job, "A08", "VariantBuildJob"),
    ):
        assert (job.job_type, job.owner_agent_id, job.status) == (kind, agent, "SUCCEEDED")
        run = (await read.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job.id))).one()
        assert (run.agent_id, run.status) == (agent, "SUCCESS")
        assert run.completed_at is not None and run.cost_usd in (None, 0)
        if job.id == build_job.id:
            assert run.id == build.agent_run_id
        elif job.id == qa_job.id:
            assert variant_job.input["agent_run_id"] == str(run.id)
        elif job.id == variant_job.id:
            assert handoff.input["agent_run_id"] == str(run.id)

    pdf = await read.get_one(t.Artifact, delivery.delivery_id)
    render = await read.get_one(t.Job, pdf.producing_job_id)
    package_qa = await read.get_one(t.QaResult, version.qa_result_id)
    check = await read.get_one(t.Job, package_qa.job_id)
    assert package_qa.outcome == "PASS" and package_qa.build_id == build.id
    assert (
        render.input["publication_job_id"] == check.input["publication_job_id"] == str(handoff.id)
    )
    preflight = await read.get_one(t.Job, UUID(published.input["parent_job_id"]))
    for job, kind in (
        (render, "SimulationDelivery_render"),
        (check, "SimulationDelivery_check"),
        (preflight, "SimulationPreflight"),
    ):
        assert (job.job_type, job.status) == (kind, "SUCCEEDED")
        assert job.input["package_sha256"] == delivery.package_sha256
    assert (handoff.job_type, handoff.status) == ("VariantPublishJob", "PENDING")
    assert await read.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == handoff.id)) is None
    jobs = (
        dedupe_job,
        build_job,
        qa_job,
        variant_job,
        handoff,
        render,
        check,
        preflight,
        published,
    )
    assert all(
        job.workflow_id == published.workflow_id and job.allowed_mode == "simulation"
        for job in jobs
    )
    return [dict(id=str(job.id), job_type=job.job_type, status=job.status) for job in jobs]


async def exercise_joined_publication(
    run_id: UUID,
    delivery: SimulatedDeliveryPackage,
    tmp_path: Path,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> list[dict[str, str]]:
    version = delivery.identity.listing_version_id
    when = delivery.qa_at + timedelta(seconds=1)
    verdict = await admit_simulated_preflight(
        session, package=delivery, evidence_root=tmp_path, completed_at=when
    )
    await session.commit()
    factory = SuccessorFactory(UnitOfWork(session))

    async def dispatch(run: UUID, candidate: SimulatedDeliveryPackage = delivery) -> UUID:
        return await factory.dispatch_simulated_publication(
            run_id=run, package=candidate, evidence_root=tmp_path, preflight_at=when
        )

    with pytest.raises(ValueError):
        await dispatch(uuid4())
    with pytest.raises(ValueError):
        await dispatch(
            run_id,
            replace(
                delivery, identity=delivery.identity.model_copy(update={"package_sha256": "0" * 64})
            ),
        )
    marketplace = tmp_path / str(run_id) / str(version) / "fixture-marketplace.json"
    assert not marketplace.exists()
    job_id = await dispatch(run_id)
    (draft,) = json.loads(marketplace.read_bytes())
    assert draft["state"] == "draft" and delivery.package_sha256 in draft["description"]
    job = await session.get_one(t.Job, job_id)
    assert job.object_id == version and job.job_type == "PublishListingJob"
    assert job.input["parent_job_id"] == str(verdict.job_id)
    assert job.input["provider_listing_id"] == str(draft["listing_id"])
    key = f"ETSY_PUBLISH:{version}"
    assert job.idempotency_key == key
    assert job.input["package_sha256"] == delivery.package_sha256
    ready = await promote_pending_to_ready(session, job_id=job_id, now=when)
    assert ready.id == job_id
    await session.commit()
    with pytest.raises(ValueError):
        await dispatch(run_id)
    await session.rollback()
    simulator = SimulatedEtsyPublication()
    changed = await session.get_one(t.Job, job_id)
    changed.input = {**changed.input, "package_sha256": "0" * 64}
    await session.flush()
    with pytest.raises(PublicationRefused, match="PACKAGE_MISMATCH"):
        await publish_listing_simulation(session, job_id=job_id, simulator=simulator)
    await session.rollback()
    assert simulator.publish_calls == 0
    result = await publish_listing_simulation(
        session, job_id=job_id, simulator=simulator, now=when + timedelta(seconds=1)
    )
    assert result.executed and not result.replayed
    async with session_factory() as read:
        saved = await read.get_one(t.Job, job_id)
        joined_jobs = await read_joined_jobs(read, delivery, saved)
        current = await read.get_one(t.ListingVersion, version)
        assert current.listing_id == delivery.identity.listing_id
        assert current.package_sha256 == delivery.package_sha256
        assert current.qa_result_id == delivery.identity.qa_result_id
        assert saved.status == "SUCCEEDED" and saved.owner_agent_id == "A13"
        assert saved.input["run_id"] == str(run_id) and saved.object_id == version
        assert result.provider_listing_id == str(draft["listing_id"])
        attempts = (
            await read.scalars(
                select(t.EffectAttempt)
                .where(t.EffectAttempt.idempotency_key == key)
                .order_by(t.EffectAttempt.reconciliation_attempt)
            )
        ).all()
        assert [a.effect_state for a in attempts] == ["UNKNOWN", "CONFIRMED"]
        assert all(
            a.job_id == job_id and a.provider_object_id == result.provider_listing_id
            for a in attempts
        )
        replay = await publish_listing_simulation(read, job_id=job_id, simulator=simulator)
        assert replay.replayed and replay.receipt_id == result.receipt_id
        assert simulator.publish_calls == simulator.readback_calls == 1
        assert not simulator.live_state
        observed = await simulator.readback(provider_listing_id=result.provider_listing_id)
        assert observed and observed.state == "active"
        assert (
            observed.listing_version_id == current.id
            and observed.package_sha256 == current.package_sha256
        )
        assert observed.effect_idempotency_key == key
        listing = await read.get_one(t.EtsyListing, delivery.identity.listing_id)
        assert listing.listing_state == "ACTIVE"
        assert listing.provider_listing_id == attempts[1].provider_object_id
        receipt = (
            await read.scalars(select(t.Receipt).where(t.Receipt.idempotency_key == key))
        ).one()
        assert receipt.id == result.receipt_id and receipt.job_id == job_id
        assert receipt.effect_state == "CONFIRMED" and receipt.autonomy_mode == "simulation"
        assert receipt.provider_object_id == listing.provider_listing_id
        assert receipt.safe_detail["listing_version_id"] == str(version)
        assert receipt.safe_detail["package_sha256"] == delivery.package_sha256
        assert receipt.safe_detail["readback"] == "matched"
        shop = await read.get_one(t.Shop, listing.shop_id)
        assert shop.provider_shop_id is not None
        assert listing.provider_listing_id is not None and listing.published_at is not None
        provider_shop_id = int(shop.provider_shop_id)
        provider_listing_id = int(listing.provider_listing_id)
        created = int(listing.published_at.timestamp()) + 1

    engine = session.bind
    assert isinstance(engine, AsyncEngine)
    await exercise_sale_replay(
        engine.url.render_as_string(hide_password=False),
        version,
        provider_shop_id=provider_shop_id,
        provider_listing_id=provider_listing_id,
        created=created,
    )
    return joined_jobs
