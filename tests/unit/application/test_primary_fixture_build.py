"""Exercise the primary fixture build and its durable entry points."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from money_machine.agents.implementations.notion_product_builder import (
    BUILD_PHASES,
    BUILD_PHASES_COMPLETE,
    ProductBuildError,
)
from money_machine.agents.implementations.notion_progress import load_payload
from money_machine.application import fixture_product
from money_machine.application.fixture_product import build_primary_fixture, build_product
from money_machine.application.fixture_provider import durable_probe
from money_machine.domain.models.product_spec import ProductSpec
from tests.unit.agents.test_notion_product_builder_variants import planner_spec

WHEN = datetime(2026, 12, 12, 12, tzinfo=UTC)
LATER = WHEN + timedelta(hours=1)


@pytest.fixture
def spec() -> ProductSpec:
    values = planner_spec().model_dump()
    values.update(
        spec_id=UUID(int=1),
        product_id=UUID(int=2),
        workflow_id=UUID(int=3),
        producing_job_id=UUID(int=4),
        producing_agent_run_id=UUID(int=5),
    )
    values["evidence"][0]["evidence_id"] = UUID(int=6)
    return ProductSpec.model_validate(values)


@pytest.mark.asyncio
async def test_primary_fixture_stops_before_downstream_work_and_replays(
    spec: ProductSpec, tmp_path: Path
) -> None:
    probe, primary = await build_primary_fixture(spec, tmp_path, WHEN)

    assert primary.checkpoint_names == BUILD_PHASES
    assert primary.next_phase == BUILD_PHASES_COMPLETE
    assert primary.recorded_at == WHEN
    assert primary.page_id in probe.pages
    assert primary.shell_block_id in probe.blocks
    assert len(primary.database_ids) == 6
    assert all(database_id in probe.databases for _, database_id in primary.database_ids)
    assert dict(primary.dashboard_pieces)["greeting"] in probe.blocks
    assert len(primary.identity_hubs) == len(spec.hubs)
    assert primary.notification_dashboard is not None
    assert primary.aesthetics is not None
    assert primary.variants == ()
    assert primary.qa is None
    assert primary.fact_ledger is None
    assert all(not page.is_published for page in probe.pages.values())
    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    payload = load_payload(checkpoint).payload
    assert payload is not None
    references = payload["provider_object_references"]
    assert isinstance(references, dict)
    assert {"variants", "qa", "fact_ledger"}.isdisjoint(references)
    before = (checkpoint.read_bytes(), snapshot.read_bytes())

    reopened_probe, replay = await build_primary_fixture(spec, tmp_path, LATER)

    assert reopened_probe is not probe
    assert reopened_probe.pages == probe.pages
    assert reopened_probe.blocks == probe.blocks
    assert replay == primary
    assert (checkpoint.read_bytes(), snapshot.read_bytes()) == before


@pytest.mark.asyncio
async def test_primary_fixture_rejects_a_different_immutable_spec(
    spec: ProductSpec, tmp_path: Path
) -> None:
    await build_primary_fixture(spec, tmp_path, WHEN)
    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    before = (checkpoint.read_bytes(), snapshot.read_bytes())
    other = ProductSpec.model_validate({**spec.model_dump(), "spec_id": UUID(int=7), "version": 2})

    with pytest.raises(ProductBuildError, match="different ProductSpec"):
        await build_primary_fixture(other, tmp_path, LATER)

    assert (checkpoint.read_bytes(), snapshot.read_bytes()) == before


@pytest.mark.asyncio
async def test_primary_fixture_resumes_existing_phase_one(
    spec: ProductSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stop_before_shared_databases(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("stop after phase one")

    with monkeypatch.context() as patch:
        patch.setattr(fixture_product, "build_shared_databases", stop_before_shared_databases)
        with pytest.raises(RuntimeError, match="stop after phase one"):
            await build_primary_fixture(spec, tmp_path, WHEN)

    checkpoint = tmp_path / "build-checkpoint.json"
    probe = durable_probe(tmp_path / "fixture-notion.json")
    first = load_payload(checkpoint).payload
    assert first is not None and first["checkpoint_names"] == [BUILD_PHASES[0]]

    reopened_probe, primary = await build_primary_fixture(spec, tmp_path, LATER)

    assert primary.checkpoint_names == BUILD_PHASES
    assert primary.page_id == next(iter(probe.pages))
    assert primary.shell_block_id == next(iter(probe.blocks))
    assert (
        reopened_probe.pages[primary.page_id].created_at == probe.pages[primary.page_id].created_at
    )
    assert primary.recorded_at == LATER


@pytest.mark.asyncio
async def test_legacy_fixture_build_finishes_and_resumes(spec: ProductSpec, tmp_path: Path) -> None:
    await build_primary_fixture(spec, tmp_path, WHEN)

    _, built = await build_product(spec, tmp_path, LATER)
    assert built.checkpoint_names == BUILD_PHASES
    assert len(built.variants) == len(spec.colour_variants)
    assert built.qa is not None and built.qa.verdict == "PASS"
    assert built.fact_ledger is not None and built.fact_ledger.verdict == "PASS"

    _, replay = await build_product(spec, tmp_path, LATER + timedelta(hours=1))
    assert replay == built
