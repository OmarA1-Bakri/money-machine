"""Verify that the complete ProductSpec survives the fixture's database handoff."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.implementations.notion_product_builder import (
    build_top_level_page_and_design_shell,
)
from money_machine.application import fixture_run
from money_machine.application.build_spec import (
    BuildSpecError,
    load_build_spec,
    product_spec_record,
)
from money_machine.application.fixture_product import build_product
from money_machine.application.fixture_provider import durable_probe
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.persistence import tables as t
from tests.integration.alembic_support import downgrade
from tests.integration.factories import make_agent_run, make_job, make_shop, make_workflow
from tests.unit.agents.test_notion_product_builder_variants import planner_spec


class ReachedBuild(RuntimeError):
    """Stop at the fixture handoff before rendering or delivery."""


async def _reach_build(*args: object, **kwargs: object) -> None:
    raise ReachedBuild


@pytest.fixture
async def saved_spec(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[fixture_run.FixtureRun, ProductSpec]:
    """Exercise the real fixture producer through its durable commit."""
    run = fixture_run.FixtureRun("build-spec", tmp_path)
    monkeypatch.setattr(fixture_run, "build_product", _reach_build)
    with pytest.raises(ReachedBuild):
        await run.execute(migrated_url)
    spec = ProductSpec.model_validate_json((run.directory / "product-spec.json").read_bytes())
    return run, spec


async def _load(session: AsyncSession, spec: ProductSpec) -> ProductSpec:
    return await load_build_spec(
        session,
        spec_id=spec.spec_id,
        product_id=spec.product_id,
        workflow_id=spec.workflow_id,
        version=spec.version,
    )


_LINK_SCHEMA = text("""
    SELECT
        EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'notion_builds'
              AND column_name = 'agent_run_id'
        ),
        EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'notion_builds'::regclass
              AND conname = 'fk_notion_builds_agent_run_id_agent_runs'
              AND contype = 'f'
        ),
        EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'agent_runs'::regclass
              AND conname = 'uq_agent_runs_id_job_id'
              AND contype = 'u'
        ),
        EXISTS (
            SELECT 1 FROM pg_trigger
            WHERE tgrelid = 'notion_builds'::regclass
              AND tgname = 'notion_builds_agent_run_is_write_once'
              AND NOT tgisinternal
        ),
        EXISTS (
            SELECT 1 FROM pg_proc
            WHERE proname = 'money_machine_protect_notion_build_run'
        )
""")


async def _assert_link_schema_intact(session: AsyncSession) -> None:
    """The new migration's objects survived the refused downgrade's atomic rollback."""
    row = (await session.execute(_LINK_SCHEMA)).one()
    assert tuple(row) == (True, True, True, True, True), tuple(row)


async def test_fixture_persists_the_complete_spec_for_an_independent_session(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    run, expected = saved_spec
    async with session_factory() as fresh:
        loaded = await _load(fresh, expected)
    assert loaded.model_dump(mode="json") == expected.model_dump(mode="json")
    assert loaded.product_id == run.key("product")
    assert loaded.workflow_id == run.key("workflow")
    assert loaded.producing_job_id == run.key("ProductStrategyJob")
    assert loaded.producing_agent_run_id == run.key("ProductStrategyJob:run")
    assert loaded.real_price == Decimal("9.99")
    assert loaded.anchor_price == Decimal("19.99")
    assert loaded.evidence == expected.evidence
    assert loaded.palette_tokens == expected.palette_tokens


async def test_fixture_replay_checks_local_spec_against_the_saved_version(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec], migrated_url: str
) -> None:
    run, spec = saved_spec
    path = run.directory / "product-spec.json"
    path.write_text(spec.model_copy(update={"palette_name": "Substituted"}).model_dump_json())
    with pytest.raises(BuildSpecError, match="fixture spec snapshot disagrees"):
        await run.execute(migrated_url)
    path.unlink()
    with pytest.raises(ReachedBuild):
        await run.execute(migrated_url)
    assert json.loads(path.read_bytes()) == spec.model_dump(mode="json")


@pytest.mark.parametrize("field", ["spec_id", "product_id", "workflow_id", "version"])
async def test_loader_requires_the_exact_identity(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec], session: AsyncSession, field: str
) -> None:
    _, spec = saved_spec
    wrong = spec.model_copy(update={field: spec.version + 1 if field == "version" else uuid4()})
    with pytest.raises(BuildSpecError, match="version was not found"):
        await _load(session, wrong)


@pytest.mark.parametrize(
    "problem", ["invalid", "missing_default", "identity", "projection", "nested_projection"]
)
async def test_loader_rejects_bad_payload_even_when_inserted_with_the_version(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec], session: AsyncSession, problem: str
) -> None:
    _, original = saved_spec
    spec = original.model_copy(update={"spec_id": uuid4(), "version": 2})
    row = product_spec_record(spec)
    payload = spec.model_dump(mode="json")
    if problem == "invalid":
        payload["evidence"] = []
    elif problem == "missing_default":
        del payload["shared_databases"]
    elif problem == "identity":
        payload["product_id"] = str(uuid4())
    elif problem == "projection":
        row.real_price = Decimal("7.25")
    else:
        row.hubs[0]["schema_version"] = True
    row.build_spec = payload
    session.add(row)
    await session.flush()
    with pytest.raises(BuildSpecError):
        await _load(session, spec)


@pytest.mark.parametrize(
    "column",
    ["build_spec", "rule_version", "version"],
)
async def test_pinned_version_rejects_updates(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec], session: AsyncSession, column: str
) -> None:
    _, spec = saved_spec
    values = {"build_spec": None, "rule_version": "replacement", "version": 2}
    with pytest.raises(IntegrityError, match="write-once"):
        await session.execute(
            update(t.ProductSpec)
            .where(t.ProductSpec.id == spec.spec_id)
            .values({column: values[column]})
        )


async def test_pinned_version_rejects_deletion(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec], session: AsyncSession
) -> None:
    _, spec = saved_spec
    with pytest.raises(IntegrityError, match="write-once"):
        await session.execute(delete(t.ProductSpec).where(t.ProductSpec.id == spec.spec_id))


async def test_legacy_version_has_no_usable_payload_and_cannot_be_retrofitted(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec], session: AsyncSession
) -> None:
    _, original = saved_spec
    spec = original.model_copy(update={"spec_id": uuid4(), "version": 2})
    row = product_spec_record(spec)
    row.build_spec = None
    session.add(row)
    await session.flush()
    assert await session.scalar(
        text("SELECT build_spec IS NULL FROM product_specs WHERE version=2")
    )
    with pytest.raises(BuildSpecError, match="has no build spec"):
        await _load(session, spec)
    with pytest.raises(IntegrityError, match="write-once"):
        await session.execute(
            update(t.ProductSpec)
            .where(t.ProductSpec.id == spec.spec_id)
            .values(build_spec=spec.model_dump(mode="json"))
        )


async def test_downgrade_refuses_to_discard_committed_specs(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec],
    migrated_url: str,
    repository_root: Path,
    session: AsyncSession,
) -> None:
    _, spec = saved_spec
    starting_revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
    assert starting_revision == "f6a7b8c9d0e1"
    with pytest.raises(RuntimeError, match="cannot downgrade while product specs retain"):
        await asyncio.to_thread(downgrade, migrated_url, repository_root, "d4e5f6a7b8c9")
    assert (
        await session.scalar(text("SELECT version_num FROM alembic_version")) == starting_revision
    )
    assert await _load(session, spec) == spec
    await _assert_link_schema_intact(session)


async def test_downgrade_waits_for_the_first_concurrent_spec_insert(
    migrated_url: str, repository_root: Path, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    waiting_for_table = text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_locks
            WHERE relation = 'product_specs'::regclass
              AND mode = 'AccessExclusiveLock' AND NOT granted
        )
    """)
    # Start at the predecessor revision so the downgrade reaches e5's product_specs
    # DDL lock; at head, f6's agent_runs DDL waits on the writer's uncommitted rows.
    await asyncio.to_thread(downgrade, migrated_url, repository_root, "e5f6a7b8c9d0")
    async with session_factory() as writer:
        starting_revision = await writer.scalar(text("SELECT version_num FROM alembic_version"))
        assert starting_revision == "e5f6a7b8c9d0"
        shop = await make_shop(writer)
        workflow = await make_workflow(writer, shop)
        job = await make_job(writer, workflow)
        run = await make_agent_run(writer, job)
        product = t.Product(
            id=uuid4(),
            shop_id=shop.id,
            workflow_id=workflow.id,
            producing_job_id=job.id,
            identity="fixture",
            base_category="planner",
            working_title="Fixture planner",
        )
        writer.add(product)
        await writer.flush()
        spec_id = uuid4()
        writer.add(
            t.ProductSpec(
                id=spec_id,
                product_id=product.id,
                workflow_id=workflow.id,
                version=1,
                producing_job_id=job.id,
                producing_agent_run_id=run.id,
                identity="fixture",
                base_category="planner",
                buyer_problem="Track projects",
                title="Fixture planner",
                tier="base",
                real_price=Decimal("7.00"),
                anchor_price=Decimal("10.00"),
                currency="USD",
                experiment_plan="Fixture hypothesis",
                concept_fingerprint="a" * 64,
                rule_version="fixture",
                build_spec={},
            )
        )
        await writer.flush()
        pending = asyncio.create_task(
            asyncio.to_thread(downgrade, migrated_url, repository_root, "d4e5f6a7b8c9")
        )
        try:
            async with asyncio.timeout(10), session_factory() as observer:
                while not await observer.scalar(waiting_for_table):
                    assert not pending.done(), "downgrade finished while the insert was pending"
            await writer.commit()
        finally:
            await writer.rollback()
            (outcome,) = await asyncio.gather(pending, return_exceptions=True)
    assert isinstance(outcome, RuntimeError)
    assert "cannot downgrade while product specs retain" in str(outcome)
    async with session_factory() as fresh:
        assert (
            await fresh.scalar(text("SELECT version_num FROM alembic_version")) == starting_revision
        )
        saved = await fresh.get(t.ProductSpec, spec_id)
        assert saved is not None and saved.build_spec == {}


def _poison_strategy_price(field: str, value: str):
    original = fixture_run.A05ProductStrategy.execute

    async def execute(self, context):
        result = await original(self, context)
        output = dict(result.output)
        nested = dict(cast(dict[str, Any], output["product_spec"]))
        nested[field] = value
        output["product_spec"] = nested
        return result.model_copy(update={"output": output})

    return execute


@pytest.mark.parametrize("field", ["real_price", "anchor_price"])
async def test_fixture_refuses_lossy_strategy_prices_before_any_product_row(
    migrated_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
    field: str,
) -> None:
    monkeypatch.setattr(
        fixture_run.A05ProductStrategy, "execute", _poison_strategy_price(field, "9.991")
    )
    run = fixture_run.FixtureRun("lossy-price", tmp_path)
    with pytest.raises(BuildSpecError, match=field):
        await run.execute(migrated_url)
    assert not (run.directory / "product-spec.json").exists()
    async with session_factory() as fresh:
        assert await fresh.scalar(select(func.count()).select_from(t.Product)) == 0
        assert await fresh.scalar(select(func.count()).select_from(t.ProductSpec)) == 0
        assert (
            await fresh.scalar(
                select(func.count())
                .select_from(t.Job)
                .where(t.Job.job_type == "ProductStrategyJob")
            )
            == 0
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("real_price", "9.991"),
        ("anchor_price", "9.991"),
        ("real_price", "0.001"),
        ("anchor_price", "1000000000000"),
        ("real_price", "NaN"),
        ("anchor_price", "Infinity"),
        ("real_price", "-1.00"),
    ],
)
async def test_product_spec_record_refuses_values_numeric_14_2_cannot_hold(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec], field: str, value: str
) -> None:
    _, spec = saved_spec
    poisoned = spec.model_copy(update={"spec_id": uuid4(), "version": 2, field: Decimal(value)})
    with pytest.raises(BuildSpecError, match=field):
        product_spec_record(poisoned)


async def test_product_spec_record_refuses_a_non_decimal_price(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec],
) -> None:
    _, spec = saved_spec
    poisoned = spec.model_copy(update={"spec_id": uuid4(), "version": 2, "real_price": 9.991})
    with pytest.raises(BuildSpecError, match="real_price"):
        product_spec_record(poisoned)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("real_price", Decimal("999999999999.99")),
        ("anchor_price", Decimal("999999999999.99")),
        ("real_price", Decimal("0.01")),
        ("real_price", Decimal("9.990")),
    ],
)
async def test_product_spec_record_accepts_exact_numeric_14_2_boundaries(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec],
    session: AsyncSession,
    field: str,
    value: Decimal,
) -> None:
    _, spec = saved_spec
    update_values = {field: value}
    if field == "real_price":
        update_values["anchor_price"] = max(value, spec.anchor_price)
    saved = spec.model_copy(update={"spec_id": uuid4(), "version": 2, **update_values})
    session.add(product_spec_record(saved))
    await session.flush()
    loaded = await _load(session, saved)
    assert loaded.model_dump(mode="json") == saved.model_dump(mode="json")
    row = await session.get(t.ProductSpec, saved.spec_id)
    assert row is not None
    assert getattr(row, field) == value


async def test_fixture_strategy_output_is_bound_to_the_canonical_identity(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    run, spec = saved_spec
    async with session_factory() as fresh:
        record = await fresh.get(t.AgentRun, run.key("ProductStrategyJob:run"))
    assert record is not None
    output = record.output
    assert output["product_spec"] == spec.model_dump(mode="json")
    assert output["product_spec"]["spec_id"] == str(run.key("spec"))
    assert output["product_spec"]["product_id"] == str(run.key("product"))
    assert output["product_spec"]["workflow_id"] == str(run.key("workflow"))
    assert output["agent_run_id"] == str(run.key("ProductStrategyJob:run"))
    assert output["job_id"] == str(run.key("ProductStrategyJob"))
    assert output["workflow_id"] == str(run.key("workflow"))
    assert output["research_run_id"] == str(spec.research_run_id)
    assert output["execution_kind"] == "deterministic_fixture_library"
    assert output["prompt_used"] is False
    provenance = output["raw_product_spec_identity"]
    assert UUID(provenance["spec_id"]) != run.key("spec")
    assert UUID(provenance["product_id"]) != run.key("product")


@pytest.mark.parametrize("mutation", ["workflow_id", "version", "evidence", "real_price"])
async def test_fixture_replay_refuses_tampered_strategy_spec_before_mutation(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec],
    migrated_url: str,
    session_factory: async_sessionmaker[AsyncSession],
    mutation: str,
) -> None:
    run, spec = saved_spec
    async with session_factory() as fresh:
        record = await fresh.get(t.AgentRun, run.key("ProductStrategyJob:run"))
        assert record is not None
        tampered = copy.deepcopy(record.output)
        nested: dict[str, Any] = tampered["product_spec"]
        if mutation == "workflow_id":
            nested["workflow_id"] = str(uuid4())
        elif mutation == "version":
            nested["version"] = 2
        elif mutation == "evidence":
            nested["evidence"][0]["sha256"] = "b" * 64
        else:
            nested["real_price"] = "9.991"
        record.output = tampered
        build_jobs = await fresh.scalar(
            select(func.count()).select_from(t.Job).where(t.Job.job_type == "ProductBuildJob")
        )
        await fresh.commit()
    with pytest.raises(BuildSpecError, match="strategy output disagrees"):
        await run.execute(migrated_url)
    async with session_factory() as fresh:
        kept = await fresh.get(t.AgentRun, run.key("ProductStrategyJob:run"))
        assert kept is not None and kept.output == tampered
        workflow = await fresh.get(t.WorkflowRun, run.key("workflow"))
        assert workflow is not None and workflow.completed_at is None
        assert await fresh.scalar(select(func.count()).select_from(t.ProductSpec)) == 1
        assert (
            await fresh.scalar(
                select(func.count()).select_from(t.Job).where(t.Job.job_type == "ProductBuildJob")
            )
            == build_jobs
        )
        stored = await fresh.get(t.ProductSpec, spec.spec_id)
        assert stored is not None and stored.build_spec == spec.model_dump(mode="json")


async def test_fixture_replay_repairs_legitimate_legacy_raw_identity(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec],
    migrated_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    run, spec = saved_spec
    legacy = {"spec_id": str(uuid4()), "product_id": str(uuid4())}
    async with session_factory() as fresh:
        record = await fresh.get(t.AgentRun, run.key("ProductStrategyJob:run"))
        assert record is not None
        output = copy.deepcopy(record.output)
        output["product_spec"]["spec_id"] = legacy["spec_id"]
        output["product_spec"]["product_id"] = legacy["product_id"]
        output.pop("raw_product_spec_identity")
        record.output = output
        await fresh.commit()
    with pytest.raises(ReachedBuild):
        await run.execute(migrated_url)
    async with session_factory() as fresh:
        repaired = await fresh.get(t.AgentRun, run.key("ProductStrategyJob:run"))
        assert repaired is not None
    assert repaired.output["product_spec"] == spec.model_dump(mode="json")
    assert repaired.output["raw_product_spec_identity"] == legacy
    assert repaired.output["execution_kind"] == "deterministic_fixture_library"
    assert repaired.output["prompt_used"] is False


def _files(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


async def _phase_one(directory: Path, spec: ProductSpec, when: datetime) -> None:
    directory.mkdir(exist_ok=True)
    probe = durable_probe(directory / "fixture-notion.json")
    built = await build_top_level_page_and_design_shell(
        spec, probe, directory / "build-checkpoint.json", recorded_at=when
    )
    await probe.inspect_page(built.page_id)


@pytest.mark.parametrize(
    "name", ["product-spec.json", "fixture-notion.json", "build-checkpoint.json"]
)
async def test_fixture_refuses_orphan_before_any_write(
    migrated_url: str,
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
) -> None:
    orphan = fixture_run.FixtureRun("orphan-snapshot", tmp_path)
    foreign = tmp_path / "foreign"
    spec = planner_spec()
    await _phase_one(foreign, spec, orphan.when)
    (foreign / "product-spec.json").write_text(spec.model_dump_json())
    (orphan.directory / name).write_bytes((foreign / name).read_bytes())
    before = _files(tmp_path)
    with pytest.raises(BuildSpecError, match="snapshot has no saved product"):
        await orphan.execute(migrated_url)
    async with session_factory() as fresh:
        counts = {
            model.__name__: await fresh.scalar(select(func.count()).select_from(model))
            for model in (
                t.Shop,
                t.WorkflowRun,
                t.Job,
                t.AgentRun,
                t.Product,
                t.ProductSpec,
                t.Receipt,
                t.EvidenceReference,
            )
        }
    assert not any(counts.values()), counts
    assert _files(tmp_path) == before


@pytest.mark.parametrize("checkpoint", [False, True])
async def test_fixture_preflights_bound_replay_before_recreating_receipts(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec],
    migrated_url: str,
    tmp_path: Path,
    checkpoint: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, spec = saved_spec
    await _phase_one(run.directory, spec, run.when)
    checkpoint_path = run.directory / "build-checkpoint.json"
    page_id = json.loads(checkpoint_path.read_bytes())["provider_object_references"][
        "top_level_page_id"
    ]
    foreign = tmp_path / "foreign"
    await _phase_one(foreign, planner_spec(), run.when)
    if not checkpoint:
        checkpoint_path.unlink()
    name = "build-checkpoint.json" if checkpoint else "fixture-notion.json"
    target = run.directory / name
    original = target.read_bytes()
    target.write_bytes((foreign / name).read_bytes())
    (run.directory / "receipts.jsonl").unlink()
    before = _files(tmp_path)
    with pytest.raises(ValueError, match="different ProductSpec"):
        await fixture_run.FixtureRun(run.run_id, tmp_path).execute(migrated_url)
    assert _files(tmp_path) == before
    target.write_bytes(original)

    def stop_before_render(*args: object) -> None:
        raise RuntimeError("reached render")

    monkeypatch.setattr(fixture_run, "build_product", build_product)
    monkeypatch.setattr(fixture_run, "render_bundle", stop_before_render)
    with pytest.raises(RuntimeError, match="reached render"):
        await fixture_run.FixtureRun(run.run_id, tmp_path).execute(migrated_url)
    resumed = json.loads(checkpoint_path.read_bytes())
    assert resumed["provider_object_references"]["top_level_page_id"] == page_id


async def test_fixture_refuses_later_state_without_a_saved_listing(
    saved_spec: tuple[fixture_run.FixtureRun, ProductSpec],
    migrated_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    run, spec = saved_spec
    async with session_factory() as fresh:
        workflow = await fresh.get(t.WorkflowRun, run.key("workflow"))
        assert workflow is not None
        workflow.completed_at = datetime.now(UTC)
        await fresh.commit()
    with pytest.raises(BuildSpecError, match="past phase one"):
        await run.execute(migrated_url)
    async with session_factory() as fresh:
        stored = await fresh.get(t.ProductSpec, spec.spec_id)
        assert stored is not None and stored.build_spec == spec.model_dump(mode="json")
