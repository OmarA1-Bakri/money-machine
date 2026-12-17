"""The database binds a saved Notion build to its exact producing run."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.persistence import tables as t
from tests.integration.alembic_support import downgrade, upgrade
from tests.integration.factories import NOW, make_agent_run, make_job, make_shop, make_workflow

PREDECESSOR = "e5f6a7b8c9d0"


async def _build_and_runs(session: AsyncSession) -> tuple[t.NotionBuild, t.AgentRun, t.AgentRun]:
    shop = await make_shop(session)
    workflow = await make_workflow(session, shop)
    spec_job = await make_job(session, workflow, status="SUCCEEDED")
    spec_run = await make_agent_run(session, spec_job)
    product = t.Product(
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
        product_id=product.id,
        workflow_id=workflow.id,
        version=1,
        producing_job_id=spec_job.id,
        producing_agent_run_id=spec_run.id,
        identity=product.identity,
        base_category=product.base_category,
        buyer_problem="Organize tasks",
        title=product.working_title,
        tier="base",
        real_price=Decimal("5.00"),
        anchor_price=Decimal("7.00"),
        currency="USD",
        experiment_plan="Test planning",
        concept_fingerprint="a" * 64,
        rule_version="test",
    )
    session.add(spec)
    await session.flush()
    job = await make_job(session, workflow, status="SUCCEEDED", attempt=2)
    run = t.AgentRun(
        job_id=job.id,
        agent_definition_id=spec_run.agent_definition_id,
        agent_id=spec_run.agent_id,
        agent_definition_version=spec_run.agent_definition_version,
        prompt_version_id=spec_run.prompt_version_id,
        prompt_reference=spec_run.prompt_reference,
        prompt_sha256=spec_run.prompt_sha256,
        run_number=2,
        job_attempt=2,
        status="SUCCESS",
        started_at=NOW,
        completed_at=NOW + timedelta(seconds=5),
    )
    session.add(run)
    await session.flush()
    build = t.NotionBuild(
        id=uuid4(),
        product_id=product.id,
        spec_id=spec.id,
        job_id=job.id,
        build_kind="PRIMARY",
    )
    return build, run, spec_run


@pytest.mark.parametrize("missing", [False, True], ids=["cross-job", "missing-run"])
async def test_build_rejects_a_run_outside_its_job(session: AsyncSession, missing: bool) -> None:
    build, _, other_job_run = await _build_and_runs(session)
    build.agent_run_id = uuid4() if missing else other_job_run.id

    with pytest.raises(IntegrityError, match="fk_notion_builds_agent_run_id_agent_runs"):
        async with session.begin_nested():
            session.add(build)
            await session.flush()


async def test_build_run_link_stays_fixed_while_checkpoints_advance(session: AsyncSession) -> None:
    build, run, other_job_run = await _build_and_runs(session)
    earlier_run = t.AgentRun(
        job_id=run.job_id,
        agent_definition_id=run.agent_definition_id,
        agent_id=run.agent_id,
        agent_definition_version=run.agent_definition_version,
        prompt_version_id=run.prompt_version_id,
        prompt_reference=run.prompt_reference,
        prompt_sha256=run.prompt_sha256,
        run_number=1,
        job_attempt=1,
        status="SUCCESS",
        started_at=NOW - timedelta(seconds=10),
        completed_at=NOW - timedelta(seconds=5),
    )
    session.add(earlier_run)
    await session.flush()
    build.agent_run_id = run.id
    session.add(build)
    await session.flush()
    change = update(t.NotionBuild).where(t.NotionBuild.id == build.id)

    for run_id in (earlier_run.id, None):
        with pytest.raises(IntegrityError, match="build run linkage is write-once"):
            async with session.begin_nested():
                await session.execute(change.values(agent_run_id=run_id))
    with pytest.raises(IntegrityError, match="fk_notion_builds_agent_run_id_agent_runs"):
        async with session.begin_nested():
            await session.execute(change.values(job_id=other_job_run.job_id))

    await session.execute(
        change.values(
            agent_run_id=run.id,
            checkpoint_names=["page_created"],
            provider_object_references={"page": "synthetic-page"},
            completed_at=NOW,
        )
    )
    await session.commit()
    await session.refresh(build)
    assert build.agent_run_id == run.id
    assert build.job_id == run.job_id
    assert build.checkpoint_names == ["page_created"]
    assert build.provider_object_references == {"page": "synthetic-page"}
    assert build.completed_at == NOW


async def test_upgrade_preserves_unlinked_builds(
    session: AsyncSession,
    migrated_url: str,
    repository_root: Path,
) -> None:
    await asyncio.to_thread(downgrade, migrated_url, repository_root, PREDECESSOR)
    build, run, _ = await _build_and_runs(session)
    build_id, run_id = build.id, run.id
    await session.execute(
        insert(t.Base.metadata.tables["notion_builds"]).values(
            id=build_id,
            product_id=build.product_id,
            spec_id=build.spec_id,
            job_id=build.job_id,
            build_kind=build.build_kind,
            checkpoint_names=["legacy"],
        )
    )
    await session.commit()

    await asyncio.to_thread(upgrade, migrated_url, repository_root)
    saved = await session.get(t.NotionBuild, build_id)
    assert saved is not None
    assert saved.agent_run_id is None
    assert saved.checkpoint_names == ["legacy"]

    change = update(t.NotionBuild).where(t.NotionBuild.id == build_id)
    with pytest.raises(IntegrityError, match="build run linkage is write-once"):
        async with session.begin_nested():
            await session.execute(change.values(agent_run_id=run_id))
    await session.execute(change.values(checkpoint_names=["legacy", "resumed"]))
    await session.commit()

    await asyncio.to_thread(downgrade, migrated_url, repository_root, PREDECESSOR)
    assert await session.scalar(
        text("SELECT checkpoint_names FROM notion_builds WHERE id = :id"), {"id": build_id}
    ) == ["legacy", "resumed"]


async def test_downgrade_refuses_to_discard_a_build_run_link(
    session: AsyncSession,
    migrated_url: str,
    repository_root: Path,
) -> None:
    build, run, _ = await _build_and_runs(session)
    build_id, run_id = build.id, run.id
    build.agent_run_id = run_id
    session.add(build)
    await session.commit()

    with pytest.raises(RuntimeError, match="cannot downgrade while Notion builds retain run links"):
        await asyncio.to_thread(downgrade, migrated_url, repository_root, PREDECESSOR)

    assert (
        await session.scalar(select(t.NotionBuild.agent_run_id).where(t.NotionBuild.id == build_id))
        == run_id
    )
    assert await session.scalar(text("SELECT version_num FROM alembic_version")) == "f6a7b8c9d0e1"
