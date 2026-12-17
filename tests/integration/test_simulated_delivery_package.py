"""Disposable A07 through A08 evidence and separate package QA."""

from dataclasses import replace
from datetime import timedelta
from functools import partial
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.implementations.notion_fact_ledger import ObservedFixtureProduct
from money_machine.agents.implementations.notion_qa import dashboard_formula_expressions
from money_machine.application.simulated_delivery_package import (
    SimulatedDeliveryPackage,
    admit_simulated_preflight,
    execute_delivery_qa,
    render_simulated_delivery_package,
    stage_simulated_delivery_package,
)
from money_machine.application.variant_link_verification import (
    SimulationVariantLinkVerification,
    verify_simulation_delivery_source,
)
from money_machine.persistence import tables as t
from tests.integration.test_autonomous_sale_review import exercise_staged_sale
from tests.integration.test_variant_handoff import ReleasedVariant
from tests.integration.test_variant_link_verification import (
    claimed_qa as claimed_qa,
)
from tests.integration.test_variant_link_verification import (
    claimed_variant as claimed_variant,
)
from tests.integration.test_variant_link_verification import (
    pending_publication as pending_publication,
)
from tests.integration.test_variant_link_verification import (
    released_variant as released_variant,
)
from tests.integration.test_variant_link_verification import (
    verified_claim as verified_claim,
)


@pytest.fixture
async def delivery(
    session: AsyncSession, released_variant: ReleasedVariant, pending_publication: UUID
) -> SimulatedDeliveryPackage:
    start = released_variant.released_at
    return await stage_simulated_delivery_package(
        session,
        job_id=pending_publication,
        evidence_root=released_variant.evidence_root,
        delivered_at=start + timedelta(seconds=1),
        qa_at=start + timedelta(seconds=2),
    )


async def test_package_requires_exact_post_delivery_pass(
    session: AsyncSession, released_variant: ReleasedVariant, delivery: SimulatedDeliveryPackage
) -> None:
    root = released_variant.evidence_root
    version = delivery.identity
    assert version.qa_result_id != delivery.primary_qa_result_id
    assert version.package_sha256 == delivery.package_sha256
    qa = await session.get_one(t.QaResult, version.qa_result_id)
    primary = await session.get_one(t.QaResult, delivery.primary_qa_result_id)
    artifact = await session.get_one(t.Artifact, delivery.delivery_id)
    assert primary.completed_at < artifact.created_at < qa.completed_at
    assert primary.build_id == qa.build_id == version.build_id
    path = root / artifact.storage_reference
    data = path.read_bytes()
    assert data.startswith(b"%PDF") and sha256(data).hexdigest() == artifact.sha256
    when = delivery.qa_at + timedelta(seconds=1)

    async def refuse(package: SimulatedDeliveryPackage = delivery) -> None:
        with pytest.raises(ValueError):
            await admit_simulated_preflight(
                session, package=package, evidence_root=root, completed_at=when
            )
        assert await session.scalar(select(t.PreflightResult.id)) is None

    await refuse(replace(delivery, primary_qa_result_id=uuid4()))
    path.write_bytes(data + b"x")
    await refuse()
    path.unlink()
    await refuse()
    path.write_bytes(data)
    extra = path.with_name("unbound.pdf")
    extra.write_bytes(data)
    await refuse()
    extra.unlink()
    member = (await session.scalars(select(t.ListingVersionArtifact))).one()
    coverage = (
        await session.scalars(
            select(t.QaResultArtifact).where(t.QaResultArtifact.qa_result_id == qa.id)
        )
    ).one()
    for obj, key, value in (
        (await session.get_one(t.ListingVersion, version.listing_version_id), "qa_result_id", None),
        (member, "ordinal", 1),
        (qa, "completed_at", artifact.created_at),
        (qa, "checks", []),
        (coverage, "artifact_id", released_variant.artifact_id),
        (artifact, "producing_agent_run_id", released_variant.agent_run_id),
    ):
        original = getattr(obj, key)
        setattr(obj, key, value)
        await session.flush()
        await refuse()
        setattr(obj, key, original)
        await session.flush()
    verdict = await admit_simulated_preflight(
        session, package=delivery, evidence_root=root, completed_at=when
    )
    again = await admit_simulated_preflight(
        session, package=delivery, evidence_root=root, completed_at=when
    )
    assert again.id == verdict.id
    with pytest.raises(ValueError):
        await admit_simulated_preflight(
            session, package=delivery, evidence_root=root, completed_at=when + timedelta(seconds=1)
        )
    assert verdict.outcome == "PASS"
    assert verdict.listing_package_sha256 == delivery.package_sha256
    assert verdict.listing_version_id == version.listing_version_id


async def test_no_backdated_qa(
    session: AsyncSession, released_variant: ReleasedVariant, pending_publication: UUID
) -> None:
    when = released_variant.released_at + timedelta(seconds=1)
    with pytest.raises(ValueError):
        await stage_simulated_delivery_package(
            session,
            job_id=pending_publication,
            evidence_root=released_variant.evidence_root,
            delivered_at=when,
            qa_at=when,
        )
    assert await session.scalar(select(t.ListingVersion.id)) is None


async def test_staged_sale_requires_saved_preflight_and_exact_delivery(
    session: AsyncSession,
    delivery: SimulatedDeliveryPackage,
    released_variant: ReleasedVariant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await exercise_staged_sale(session, delivery, released_variant.evidence_root, monkeypatch)


async def test_strict_preflight_time(
    session: AsyncSession, released_variant: ReleasedVariant, delivery: SimulatedDeliveryPackage
) -> None:
    with pytest.raises(ValueError):
        await admit_simulated_preflight(
            session,
            package=delivery,
            evidence_root=released_variant.evidence_root,
            completed_at=delivery.qa_at,
        )


async def test_delivery_preserves_verified_primary_manifest(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    released_variant: ReleasedVariant,
    pending_publication: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_machine.application import simulated_delivery_package as module

    parent = await session.get_one(t.Job, released_variant.job_id)
    manifest_id = UUID(parent.input["artifact_id"])
    manifest = await session.get_one(t.Artifact, manifest_id)
    assert manifest.logical_role == "primary_build_manifest"
    verified = manifest.sha256
    replacement = sha256(b"competing update").hexdigest()
    assert replacement != verified
    await session.commit()
    blocked: list[UUID] = []

    async def compete(
        db: AsyncSession, *, job_id: UUID, evidence_root: Path
    ) -> tuple[SimulationVariantLinkVerification, ObservedFixtureProduct]:
        result = await verify_simulation_delivery_source(
            db, job_id=job_id, evidence_root=evidence_root
        )
        with pytest.raises(DBAPIError) as failure:
            async with session_factory.begin() as writer:
                await writer.execute(text("SET LOCAL lock_timeout = '500ms'"))
                changed = await writer.scalar(
                    update(t.Artifact)
                    .where(t.Artifact.id == manifest_id, t.Artifact.sha256 == verified)
                    .values(sha256=replacement)
                    .returning(t.Artifact.id)
                )
                assert changed == manifest_id
        assert getattr(failure.value.orig, "sqlstate", None) == "55P03"
        assert "lock timeout" in str(failure.value.orig)
        blocked.append(job_id)
        return result

    monkeypatch.setattr(module, "verify_simulation_delivery_source", compete)
    start = released_variant.released_at
    await render_simulated_delivery_package(
        session,
        job_id=pending_publication,
        evidence_root=released_variant.evidence_root,
        delivered_at=start + timedelta(seconds=1),
        qa_at=start + timedelta(seconds=2),
    )
    await session.commit()
    assert blocked == [pending_publication]
    async with session_factory() as readback:
        saved = await readback.get_one(t.Artifact, manifest_id)
        assert saved.sha256 == verified
        rows = (await readback.scalars(select(t.ProductFact))).all()
        assert len(rows) == 10
        assert {row.fact_value["provenance"]["primary_manifest_sha256"] for row in rows} == {
            verified
        }


async def test_delivery_run_pins_and_retry(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    released_variant: ReleasedVariant,
    delivery: SimulatedDeliveryPackage,
) -> None:
    root = released_variant.evidence_root
    qa = await session.get_one(t.QaResult, delivery.identity.qa_result_id)
    run = (await session.scalars(select(t.AgentRun).where(t.AgentRun.job_id == qa.job_id))).one()
    assert run.agent_id == "A09" and run.started_at > delivery.delivered_at
    assert run.completed_at == qa.completed_at
    artifact = await session.get_one(t.Artifact, delivery.delivery_id)
    render = await session.get_one(t.AgentRun, artifact.producing_agent_run_id)
    assert render.agent_id == "A08" and render.id != run.id

    async def saved_facts() -> dict[str, t.ProductFact]:
        async with session_factory() as readback:
            rows = await readback.scalars(
                select(t.ProductFact).where(
                    t.ProductFact.product_id == delivery.identity.product_id
                )
            )
            return {row.fact_key: row for row in rows}

    await session.commit()
    facts = await saved_facts()
    assert set(facts) == {
        "page_count",
        "hubs",
        "databases",
        "variants",
        "colour_names",
        "dashboard_outputs",
        "supported_devices",
        "secret_links",
        "free_update_policy",
        "build_version",
    }
    async with session_factory() as readback:
        primary_qa = await readback.get_one(t.QaResult, delivery.primary_qa_result_id)
        primary_run = (
            await readback.scalars(select(t.AgentRun).where(t.AgentRun.job_id == primary_qa.job_id))
        ).one()
        primary_build = await readback.get_one(t.NotionBuild, primary_qa.build_id)
        build_coverage = (
            await readback.scalars(
                select(t.QaResultArtifact).where(t.QaResultArtifact.qa_result_id == primary_qa.id)
            )
        ).one()
        primary_manifest = await readback.get_one(t.Artifact, build_coverage.artifact_id)
        variant_manifest = await readback.get_one(t.Artifact, released_variant.artifact_id)
        variant_build = await readback.get_one(t.NotionBuild, released_variant.build_result_id)
        assert primary_qa.outcome == "PASS" and primary_run.agent_id == "A09"
        pdf = await readback.get_one(t.Artifact, delivery.delivery_id)
        saved_render = await readback.get_one(t.AgentRun, pdf.producing_agent_run_id)
        for member, owner, job_type in (
            (primary_manifest, "A07", "ProductBuildJob"),
            (variant_manifest, "A08", "VariantBuildJob"),
            (pdf, "A08", "SimulationDelivery_render"),
        ):
            job = await readback.get_one(t.Job, member.producing_job_id)
            producer = await readback.get_one(t.AgentRun, member.producing_agent_run_id)
            assert job.workflow_id == released_variant.workflow_id
            assert job.job_type == job_type and job.status == "SUCCEEDED"
            assert job.owner_agent_id == producer.agent_id == owner
            assert producer.job_id == job.id and producer.status == "SUCCESS"
        assert primary_build.job_id == primary_manifest.producing_job_id
        assert primary_build.agent_run_id == primary_manifest.producing_agent_run_id
        assert variant_build.job_id == variant_manifest.producing_job_id == released_variant.job_id
        assert (
            variant_build.agent_run_id
            == variant_manifest.producing_agent_run_id
            == released_variant.agent_run_id
        )
        qa_job = await readback.get_one(t.Job, primary_run.job_id)
        assert qa_job.owner_agent_id == "A09" and qa_job.job_type == "ProductQAJob"
        assert qa_job.input["parent_job_id"] == str(primary_build.job_id)
        variant_job = await readback.get_one(t.Job, variant_build.job_id)
        assert variant_job.input["parent_job_id"] == str(qa_job.id)
        assert variant_job.input["agent_run_id"] == str(primary_run.id)
        assert variant_job.input["artifact_id"] == str(primary_manifest.id)
        publication = await readback.get_one(t.Job, delivery.job_id)
        assert publication.input["parent_job_id"] == str(variant_job.id)
        render_job = await readback.get_one(t.Job, saved_render.job_id)
        assert render_job.input["publication_job_id"] == str(publication.id)
        assert saved_render.id != variant_build.agent_run_id
        assert (
            await readback.scalars(
                select(t.ArtifactLineage.parent_artifact_id).where(
                    t.ArtifactLineage.artifact_id == pdf.id
                )
            )
        ).one() == variant_manifest.id
        variants = []
        links = []
        for index, token in enumerate(released_variant.spec.palette_tokens, 1):
            variant_id = uuid5(variant_build.id, f"variant:{token.name}")
            variant = await readback.get_one(t.ProductVariant, variant_id)
            link = (
                await readback.scalars(
                    select(t.AssetLink).where(t.AssetLink.variant_id == variant_id)
                )
            ).one()
            target = f"https://fixture.notion.site/{variant_build.provider_object_references[f'variant_page_{index}']}"
            assert link.link_reference == "sha256:" + sha256(target.encode()).hexdigest()
            variants.append(
                {"variant_id": str(variant.id), "name": variant.variant_name, "colour": token.hex}
            )
            links.append({"variant_id": str(variant.id), "fingerprint": link.link_reference})
    assert len({link["fingerprint"] for link in links}) == len(links) == 3
    provenance = {
        "workflow_id": str(released_variant.workflow_id),
        "spec_version": released_variant.spec.version,
        "primary_job_id": str(primary_manifest.producing_job_id),
        "primary_run_id": str(primary_manifest.producing_agent_run_id),
        "primary_build_result_id": str(primary_build.id),
        "primary_manifest_id": str(primary_manifest.id),
        "primary_manifest_sha256": primary_manifest.sha256,
        "primary_qa_job_id": str(primary_run.job_id),
        "primary_qa_run_id": str(primary_run.id),
        "primary_qa_result_id": str(primary_qa.id),
        "variant_job_id": str(variant_manifest.producing_job_id),
        "variant_run_id": str(variant_manifest.producing_agent_run_id),
        "variant_build_result_id": str(variant_build.id),
        "variant_manifest_id": str(variant_manifest.id),
        "variant_manifest_sha256": variant_manifest.sha256,
        "publication_job_id": str(delivery.job_id),
        "render_run_id": str(saved_render.id),
    }
    formulas = dashboard_formula_expressions(released_variant.spec)
    dashboard = ";".join(
        [
            f"{name}={formulas[name][1]}"
            for name in (
                "current_date",
                "task_open_and_due_today",
                "birthday_status",
                "water_glasses_remaining",
                "money_spent_today",
            )
        ]
        + [f"sample:{kind}=SAMPLE {kind}" for kind in ("Tasks", "Events", "Finance", "Habits")]
        + ["row=Weekly Planner"]
    )
    values = {
        "page_count": 15,
        "hubs": [f"Hub {index}" for index in range(1, 7)],
        "databases": ["Tasks", "Events", "Habits", "Finance", "Meals", "Notes"],
        "variants": variants,
        "colour_names": ["Blue", "Green", "Purple"],
        "dashboard_outputs": dashboard,
        "supported_devices": "unverified",
        "secret_links": links,
        "free_update_policy": "not_configured",
        "build_version": 1,
    }
    for key, row in facts.items():
        assert row.spec_id == delivery.identity.spec_id
        assert row.verification_job_id == render_job.id
        assert row.verified_at == delivery.delivered_at
        assert row.fact_value == {
            "schema_version": 1,
            "mode": "simulation",
            "provenance": provenance,
            "value": values[key],
        }

    async def retry() -> SimulatedDeliveryPackage:
        return await stage_simulated_delivery_package(
            session,
            job_id=delivery.job_id,
            evidence_root=root,
            delivered_at=delivery.delivered_at,
            qa_at=delivery.qa_at,
        )

    assert await retry() == delivery
    await session.commit()
    assert {key: (row.id, row.fact_value) for key, row in (await saved_facts()).items()} == {
        key: (row.id, row.fact_value) for key, row in facts.items()
    }
    for agent in (render, run):
        definition = await session.get_one(t.AgentDefinition, agent.agent_definition_id)
        prompt = await session.get_one(t.PromptVersion, agent.prompt_version_id)
        for obj, field, value in (
            (definition, "implementation_version", definition.implementation_version + 1),
            (prompt, "source_path", "wrong"),
            (await session.get_one(t.Job, agent.job_id), "max_attempts", 2),
            (agent, "output", {}),
        ):
            original = getattr(obj, field)
            setattr(obj, field, value)
            await session.flush()
            with pytest.raises(ValueError):
                await retry()
            setattr(obj, field, original)
            await session.flush()
    await session.delete(run)
    await session.flush()
    with pytest.raises(ValueError):
        await retry()
    with pytest.raises(ValueError):
        await admit_simulated_preflight(
            session,
            package=delivery,
            evidence_root=root,
            completed_at=delivery.qa_at + timedelta(seconds=1),
        )


async def test_conflicting_product_facts_are_never_replaced(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    released_variant: ReleasedVariant,
    pending_publication: UUID,
) -> None:
    start = released_variant.released_at
    stage = partial(
        stage_simulated_delivery_package,
        job_id=pending_publication,
        evidence_root=released_variant.evidence_root,
        delivered_at=start + timedelta(seconds=1),
        qa_at=start + timedelta(seconds=2),
    )
    seed_id = uuid5(pending_publication, "conflicting-product-fact")
    session.add(
        t.ProductFact(
            id=seed_id,
            product_id=released_variant.product_id,
            spec_id=released_variant.spec.spec_id,
            fact_key="page_count",
            fact_value={"value": 999},
            verified_at=start,
            verification_job_id=released_variant.job_id,
        )
    )
    await session.commit()
    with pytest.raises(ValueError, match="simulation product facts mismatch"):
        await stage(session)
    await session.commit()
    async with session_factory() as persisted:
        seed = (await persisted.scalars(select(t.ProductFact))).one()
        assert seed.id == seed_id and seed.fact_value == {"value": 999}
        assert await persisted.scalar(select(t.ListingVersion.id)) is None
        await persisted.delete(seed)
        await persisted.commit()

    delivery = await stage(session)
    count = (
        await session.scalars(select(t.ProductFact).where(t.ProductFact.fact_key == "page_count"))
    ).one()
    count.fact_value = {**count.fact_value, "value": 999}
    await session.commit()
    with pytest.raises(ValueError, match="simulation product facts mismatch"):
        await stage(session)
    await session.commit()
    async with session_factory() as persisted:
        changed = await persisted.get_one(t.ProductFact, count.id)
        assert changed.fact_value["value"] == 999
        await persisted.delete(changed)
        await persisted.commit()

    with pytest.raises(ValueError, match="simulation product facts mismatch"):
        await stage(session)
    with pytest.raises(ValueError, match="simulation product facts mismatch"):
        await admit_simulated_preflight(
            session,
            package=delivery,
            evidence_root=released_variant.evidence_root,
            completed_at=start + timedelta(seconds=3),
            verify_only=True,
        )
    await session.commit()
    async with session_factory() as persisted:
        assert len(list(await persisted.scalars(select(t.ProductFact.id)))) == 9
        assert await persisted.get(t.ProductFact, count.id) is None
        assert await persisted.scalar(select(t.PreflightResult.id)) is None


async def test_failed_delivery_qa_rolls_back_render_and_facts(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    released_variant: ReleasedVariant,
    pending_publication: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_machine.application import simulated_delivery_package as module

    await verify_simulation_delivery_source(
        session, job_id=pending_publication, evidence_root=released_variant.evidence_root
    )
    await session.commit()
    async with session_factory() as persisted:
        assert await persisted.scalar(select(t.ProductFact.id)) is None

    async def reject_approval(
        db: AsyncSession, package: SimulatedDeliveryPackage, root: Path
    ) -> None:
        assert root == released_variant.evidence_root
        assert len(list(await db.scalars(select(t.ProductFact.id)))) == 10
        assert await db.get(t.ListingVersion, package.identity.listing_version_id) is not None
        raise ValueError("forced QA failure after render")

    start = released_variant.released_at
    with monkeypatch.context() as patch:
        patch.setattr(module, "execute_delivery_qa", reject_approval)
        with pytest.raises(ValueError, match="forced QA failure after render"):
            await stage_simulated_delivery_package(
                session,
                job_id=pending_publication,
                evidence_root=released_variant.evidence_root,
                delivered_at=start + timedelta(seconds=1),
                qa_at=start + timedelta(seconds=2),
            )
    await session.commit()
    async with session_factory() as persisted:
        assert await persisted.scalar(select(t.ProductFact.id)) is None
        assert await persisted.scalar(select(t.ListingVersion.id)) is None
        assert (
            await persisted.scalar(
                select(t.Job.id).where(t.Job.job_type == "SimulationDelivery_render")
            )
            is None
        )


async def test_rejected_standalone_qa_cannot_commit_approval(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    released_variant: ReleasedVariant,
    pending_publication: UUID,
) -> None:
    from money_machine.application import simulated_delivery_package as module

    root = released_variant.evidence_root
    start = released_variant.released_at
    draft = await module.render_simulated_delivery_package(
        session,
        job_id=pending_publication,
        evidence_root=root,
        delivered_at=start + timedelta(seconds=1),
        qa_at=start + timedelta(seconds=2),
    )
    await session.commit()
    with pytest.raises(ValueError):
        await module.execute_delivery_qa(session, replace(draft, delivery_id=uuid4()), root)
    await session.commit()
    async with session_factory() as check:
        version = await check.get_one(t.ListingVersion, draft.identity.listing_version_id)
        assert version.qa_result_id is None
        assert await check.get(t.QaResult, draft.identity.qa_result_id) is None
        assert (
            await check.scalar(select(t.Job.id).where(t.Job.job_type == "SimulationDelivery_check"))
            is None
        )
        await module.execute_delivery_qa(check, draft, root)
        await check.commit()
    async with session_factory() as verified:
        version = await verified.get_one(t.ListingVersion, draft.identity.listing_version_id)
        assert version.qa_result_id == draft.identity.qa_result_id


async def test_resume_committed_render(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    released_variant: ReleasedVariant,
    pending_publication: UUID,
) -> None:
    root = released_variant.evidence_root
    start = released_variant.released_at
    render = partial(
        render_simulated_delivery_package,
        job_id=pending_publication,
        evidence_root=root,
        delivered_at=start + timedelta(seconds=1),
        qa_at=start + timedelta(seconds=2),
    )
    draft = await render(session)
    await session.commit()
    stage = partial(
        stage_simulated_delivery_package,
        job_id=draft.job_id,
        evidence_root=root,
        delivered_at=draft.delivered_at,
        qa_at=draft.qa_at,
    )
    async with session_factory() as pending:
        assert await render(pending) == draft
        with pytest.raises(ValueError):
            await admit_simulated_preflight(
                pending,
                package=draft,
                evidence_root=root,
                completed_at=start + timedelta(seconds=3),
            )
        version = await pending.get_one(t.ListingVersion, draft.identity.listing_version_id)
        assert version.qa_result_id is None
        assert await pending.get(t.QaResult, draft.identity.qa_result_id) is None
        assert (
            await pending.scalar(
                select(t.Job.id).where(t.Job.job_type == "SimulationDelivery_check")
            )
            is None
        )
        assert await pending.scalar(select(t.PreflightResult.id)) is None

        member = (await pending.scalars(select(t.ListingVersionArtifact))).one()
        member.ordinal = 1
        await pending.flush()
        with pytest.raises(ValueError):
            await render(pending)
        member.ordinal = 0
        await pending.flush()

        artifact = await pending.get_one(t.Artifact, draft.delivery_id)
        path = root / artifact.storage_reference
        data = path.read_bytes()
        path.write_bytes(data + b"x")
        with pytest.raises(ValueError):
            await stage(pending)
        path.write_bytes(data)

        assert await stage(pending) == draft
        await pending.commit()

    async with session_factory() as approved:
        assert await render(approved) == await stage(approved) == draft
        await approved.commit()

    async with session_factory() as persisted:
        version = (await persisted.scalars(select(t.ListingVersion))).one()
        verdict = await persisted.get_one(t.QaResult, draft.identity.qa_result_id)
        assert version.id == draft.identity.listing_version_id
        assert version.qa_result_id == verdict.id
        assert verdict.outcome == "PASS"
        jobs = (
            await persisted.scalars(
                select(t.Job).where(
                    t.Job.job_type.in_(("SimulationDelivery_render", "SimulationDelivery_check"))
                )
            )
        ).all()
        assert {job.id: job.owner_agent_id for job in jobs} == {
            version.producing_job_id: "A08",
            verdict.job_id: "A09",
        }
        runs = (
            await persisted.scalars(
                select(t.AgentRun).where(t.AgentRun.job_id.in_([job.id for job in jobs]))
            )
        ).all()
        assert sorted((run.job_id, run.agent_id) for run in runs) == sorted(
            (job.id, job.owner_agent_id) for job in jobs
        )
        assert list(
            await persisted.scalars(
                select(t.QaResult.id).where(t.QaResult.job_id == verdict.job_id)
            )
        ) == [verdict.id]
        coverage = (
            await persisted.scalars(
                select(t.QaResultArtifact).where(t.QaResultArtifact.qa_result_id == verdict.id)
            )
        ).one()
        assert coverage.artifact_id == draft.delivery_id
        assert await persisted.scalar(select(t.PreflightResult.id)) is None


async def test_unlinked_approval_is_not_a_pending_render(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    released_variant: ReleasedVariant,
    delivery: SimulatedDeliveryPackage,
) -> None:
    version = await session.get_one(t.ListingVersion, delivery.identity.listing_version_id)
    version.qa_result_id = None
    await session.commit()
    root = released_variant.evidence_root
    async with session_factory() as resumed:
        for operation in (render_simulated_delivery_package, stage_simulated_delivery_package):
            with pytest.raises(ValueError):
                await operation(
                    resumed,
                    job_id=delivery.job_id,
                    evidence_root=root,
                    delivered_at=delivery.delivered_at,
                    qa_at=delivery.qa_at,
                )
        with pytest.raises(ValueError):
            await execute_delivery_qa(resumed, delivery, root)
        await resumed.commit()
    async with session_factory() as persisted:
        version = await persisted.get_one(t.ListingVersion, delivery.identity.listing_version_id)
        assert version.qa_result_id is None
        assert await persisted.get(t.QaResult, delivery.identity.qa_result_id) is not None


@pytest.mark.parametrize("evidence", ["preflight", "coverage"])
async def test_isolated_leftover_approval_blocks_pending_render(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    released_variant: ReleasedVariant,
    pending_publication: UUID,
    evidence: str,
) -> None:
    root = released_variant.evidence_root
    start = released_variant.released_at
    render = partial(
        render_simulated_delivery_package,
        job_id=pending_publication,
        evidence_root=root,
        delivered_at=start + timedelta(seconds=1),
        qa_at=start + timedelta(seconds=2),
    )
    draft = await render(session)
    version_id = draft.identity.listing_version_id
    leftover_id = uuid5(version_id, f"leftover-{evidence}")
    if evidence == "preflight":
        session.add(
            t.PreflightResult(
                id=leftover_id,
                listing_version_id=version_id,
                listing_package_sha256=draft.package_sha256,
                job_id=pending_publication,
                outcome="PASS",
                completed_at=draft.qa_at + timedelta(seconds=1),
            )
        )
    else:
        other_qa_id = uuid5(version_id, "unrelated-qa")
        session.add(
            t.QaResult(
                id=other_qa_id,
                job_id=pending_publication,
                build_id=draft.identity.build_id,
                outcome="PASS",
                completed_at=draft.qa_at,
            )
        )
        await session.flush()
        assert await render(session) == draft
        session.add(
            t.QaResultArtifact(
                id=leftover_id, qa_result_id=other_qa_id, artifact_id=draft.delivery_id
            )
        )
    await session.commit()

    async def approval_rows(db: AsyncSession) -> tuple[object, ...]:
        return (
            set(await db.scalars(select(t.Job.id))),
            set(await db.scalars(select(t.AgentRun.id))),
            set(await db.scalars(select(t.QaResult.id))),
            set(
                await db.execute(
                    select(
                        t.QaResultArtifact.id,
                        t.QaResultArtifact.qa_result_id,
                        t.QaResultArtifact.artifact_id,
                    )
                )
            ),
            set(
                await db.execute(
                    select(
                        t.PreflightResult.id,
                        t.PreflightResult.listing_version_id,
                        t.PreflightResult.job_id,
                        t.PreflightResult.listing_package_sha256,
                    )
                )
            ),
        )

    async with session_factory() as resumed:
        before = await approval_rows(resumed)
        with pytest.raises(ValueError, match="simulation delivery evidence mismatch"):
            await render(resumed)
        with pytest.raises(ValueError, match="simulation delivery evidence mismatch"):
            await stage_simulated_delivery_package(
                resumed,
                job_id=pending_publication,
                evidence_root=root,
                delivered_at=draft.delivered_at,
                qa_at=draft.qa_at,
            )
        with pytest.raises(ValueError, match="simulation delivery evidence mismatch"):
            await execute_delivery_qa(resumed, draft, root)
        await resumed.commit()

    async with session_factory() as persisted:
        version = await persisted.get_one(t.ListingVersion, version_id)
        assert version.qa_result_id is None
        assert await persisted.get(t.QaResult, draft.identity.qa_result_id) is None
        assert await approval_rows(persisted) == before


async def test_changed_between_render_and_qa(
    session: AsyncSession,
    released_variant: ReleasedVariant,
    pending_publication: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_machine.application import simulated_delivery_package as module

    root = released_variant.evidence_root
    original = module.execute_delivery_qa

    async def tamper(session: AsyncSession, package: SimulatedDeliveryPackage, root: Path) -> None:
        member = (await session.scalars(select(t.ListingVersionArtifact))).one()
        artifact = await session.get_one(t.Artifact, member.artifact_id)
        (root / artifact.storage_reference).write_bytes(b"changed")
        await original(session, package, root)

    monkeypatch.setattr(module, "execute_delivery_qa", tamper)
    with pytest.raises(ValueError):
        await stage_simulated_delivery_package(
            session,
            job_id=pending_publication,
            evidence_root=root,
            delivered_at=released_variant.released_at + timedelta(seconds=1),
            qa_at=released_variant.released_at + timedelta(seconds=2),
        )
    assert (
        await session.scalar(select(t.Job.id).where(t.Job.job_type == "SimulationDelivery_check"))
        is None
    )


async def test_source_drift_blocks_admission(
    session: AsyncSession, released_variant: ReleasedVariant, delivery: SimulatedDeliveryPackage
) -> None:
    primary = await session.get_one(t.QaResult, delivery.primary_qa_result_id)
    build = await session.get_one(t.NotionBuild, primary.build_id)
    variants = await session.get_one(t.NotionBuild, released_variant.build_result_id)
    job = await session.get_one(t.Job, released_variant.job_id)
    run = await session.get_one(t.AgentRun, released_variant.agent_run_id)
    manifest = await session.get_one(t.Artifact, released_variant.artifact_id)
    link = (await session.scalars(select(t.AssetLink).order_by(t.AssetLink.id).limit(1))).one()
    for obj, field, value in (
        (primary, "checks", []),
        (build, "build_version", build.build_version + 1),
        (job, "input", {}),
        (run, "output", {}),
        (variants, "build_version", variants.build_version + 1),
        (variants, "provider_object_references", {}),
        (manifest, "sha256", "0" * 64),
        (link, "link_reference", "sha256:" + "0" * 64),
    ):
        original = getattr(obj, field)
        assert original != value
        setattr(obj, field, value)
        await session.flush()
        with pytest.raises(ValueError):
            await admit_simulated_preflight(
                session,
                package=delivery,
                evidence_root=released_variant.evidence_root,
                completed_at=delivery.qa_at + timedelta(seconds=1),
            )
        setattr(obj, field, original)
        await session.flush()
    assert await session.scalar(select(t.PreflightResult.id)) is None
