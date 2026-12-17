"""Exercise the primary fixture build and its durable entry points."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from money_machine.agents.implementations import notion_product_builder
from money_machine.agents.implementations.notion_product_builder import (
    BUILD_PHASES,
    BUILD_PHASES_COMPLETE,
    DESIGN_SHELL_ICON,
    PRODUCT_ID_PROPERTY,
    SHELL_BLOCK_PROPERTY,
    SPEC_ID_PROPERTY,
    ProductBuildError,
    build_top_level_page_and_design_shell,
    design_shell_content,
)
from money_machine.agents.implementations.notion_progress import (
    load_payload,
    stamp_integrity_digest,
)
from money_machine.application import fixture_product, fixture_provider
from money_machine.application.fixture_product import build_primary_fixture, build_product
from money_machine.application.fixture_provider import durable_probe
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.integrations.notion.fixture_adapter import FixtureNotionAdapter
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

    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    before = (checkpoint.read_bytes(), snapshot.read_bytes())
    _, primary = await build_primary_fixture(spec, tmp_path, LATER)
    assert primary.page_id == built.page_id
    assert primary.variants == ()
    assert (checkpoint.read_bytes(), snapshot.read_bytes()) == before

    _, replay = await build_product(spec, tmp_path, LATER + timedelta(hours=1))
    assert replay == built


@pytest.mark.parametrize(
    "damage", ["missing", "swapped", "stale", "invalid-json", "invalid-collection", "wrong-title"]
)
@pytest.mark.asyncio
async def test_primary_fixture_refuses_inconsistent_completed_snapshot(
    spec: ProductSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    directory = tmp_path / "primary"
    directory.mkdir()
    checkpoint = directory / "build-checkpoint.json"
    snapshot = directory / "fixture-notion.json"
    before_aesthetics = b""
    build_aesthetics = fixture_product.build_aesthetics_and_content_completion

    async def capture_before_aesthetics(*args: object, **kwargs: object):
        nonlocal before_aesthetics
        before_aesthetics = snapshot.read_bytes()
        return await build_aesthetics(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(
            fixture_product, "build_aesthetics_and_content_completion", capture_before_aesthetics
        )
        _, primary = await build_primary_fixture(spec, directory, WHEN)

    if damage == "missing":
        snapshot.unlink()
    elif damage == "swapped":
        other = tmp_path / "second-build"
        other.mkdir()
        await build_primary_fixture(spec, other, WHEN)
        snapshot.write_bytes((other / snapshot.name).read_bytes())
    elif damage == "stale":
        snapshot.write_bytes(before_aesthetics)
    elif damage == "invalid-json":
        snapshot.write_text("{", encoding="utf-8")
    else:
        payload = json.loads(snapshot.read_bytes())
        if damage == "invalid-collection":
            payload["pages"] = []
        else:
            payload["pages"][primary.page_id]["fields"]["title"] = "Wrong title"
        snapshot.write_text(json.dumps(payload), encoding="utf-8")

    before_checkpoint = checkpoint.read_bytes()
    before_snapshot = snapshot.read_bytes() if snapshot.exists() else None
    with pytest.raises(ProductBuildError):
        await build_primary_fixture(spec, directory, LATER)

    assert checkpoint.read_bytes() == before_checkpoint
    if before_snapshot is None:
        assert not snapshot.exists()
    else:
        assert snapshot.read_bytes() == before_snapshot


@pytest.mark.asyncio
async def test_primary_fixture_refuses_interruption_between_checkpoint_and_provider_writes(
    spec: ProductSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def interrupt_after_checkpoint(_probe: FixtureNotionAdapter, _page_id: str) -> None:
        raise RuntimeError("stop before flushing the provider snapshot")

    with monkeypatch.context() as patch:
        patch.setattr(FixtureNotionAdapter, "inspect_page", interrupt_after_checkpoint)
        with pytest.raises(RuntimeError, match="stop before flushing"):
            await build_primary_fixture(spec, tmp_path, WHEN)

    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    payload = load_payload(checkpoint).payload
    assert payload is not None and payload["checkpoint_names"] == [BUILD_PHASES[0]]
    references = payload["provider_object_references"]
    assert isinstance(references, dict)
    snapshot_payload = json.loads(snapshot.read_bytes())
    home = snapshot_payload["pages"][references["top_level_page_id"]]
    assert SHELL_BLOCK_PROPERTY not in home["fields"]["properties"]
    before = (checkpoint.read_bytes(), snapshot.read_bytes())

    with pytest.raises(ProductBuildError, match="design shell id does not match"):
        await build_primary_fixture(spec, tmp_path, LATER)
    assert (checkpoint.read_bytes(), snapshot.read_bytes()) == before


@pytest.mark.asyncio
async def test_primary_fixture_preserves_unrecoverable_checkpoint(
    spec: ProductSpec, tmp_path: Path
) -> None:
    await build_primary_fixture(spec, tmp_path, WHEN)
    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    payload = json.loads(checkpoint.read_bytes())
    payload["progress"]["recovery"] = "unrecoverable"
    checkpoint.write_text(json.dumps(stamp_integrity_digest(payload)) + "\n", encoding="utf-8")
    before = (checkpoint.read_bytes(), snapshot.read_bytes())

    with pytest.raises(ProductBuildError, match="progress record is unrecoverable"):
        await build_primary_fixture(spec, tmp_path, LATER)
    assert (checkpoint.read_bytes(), snapshot.read_bytes()) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("ownership", ["intact", "unmarked", "foreign"])
async def test_first_page_snapshot_recovery(
    spec: ProductSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ownership: str
) -> None:
    snapshot = tmp_path / "fixture-notion.json"
    write = fixture_provider.write_json

    def interrupt(path: Path, value: object) -> None:
        write(path, value)
        if path == snapshot and json.loads(path.read_bytes())["pages"]:
            raise RuntimeError("first page saved")

    with monkeypatch.context() as patch:
        patch.setattr(fixture_provider, "write_json", interrupt)
        with pytest.raises(RuntimeError, match="first page saved"):
            await build_primary_fixture(spec, tmp_path, WHEN)

    saved = durable_probe(snapshot, require_existing=True)
    (page,) = saved.pages.values()
    assert page.properties.get(SPEC_ID_PROPERTY) == str(spec.spec_id)
    assert page.properties.get(PRODUCT_ID_PROPERTY) == str(spec.product_id)
    assert SHELL_BLOCK_PROPERTY not in page.properties
    assert not saved.blocks
    assert not (tmp_path / "build-checkpoint.json").exists()

    if ownership != "intact":
        payload = json.loads(snapshot.read_bytes())
        properties = payload["pages"][page.id]["fields"]["properties"]
        if ownership == "unmarked":
            properties.clear()
        else:
            properties[PRODUCT_ID_PROPERTY] = str(UUID(int=0))
        write(snapshot, payload)
        before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
        with pytest.raises(ProductBuildError, match="ProductSpec"):
            await build_primary_fixture(spec, tmp_path, LATER)
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
        return

    resumed, primary = await build_primary_fixture(spec, tmp_path, LATER)
    assert primary.page_id == page.id
    assert resumed.pages[page.id].created_at == page.created_at
    assert [p.id for p in resumed.pages.values() if p.parent_type == "workspace"] == [page.id]


async def _interrupted_phase_one(
    spec: ProductSpec, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    """Persist phase one but stop before its checkpoint, like a real interruption."""
    checkpoint = directory / "build-checkpoint.json"
    snapshot = directory / "fixture-notion.json"

    def stop_before_checkpoint(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("stop before the phase one checkpoint")

    with monkeypatch.context() as patch:
        patch.setattr(notion_product_builder, "write_checkpoint", stop_before_checkpoint)
        probe = durable_probe(snapshot)
        with pytest.raises(RuntimeError, match="stop before the phase one checkpoint"):
            await build_top_level_page_and_design_shell(spec, probe, checkpoint, recorded_at=WHEN)

    persisted = durable_probe(snapshot, require_existing=True)
    assert not checkpoint.exists()
    page = next(iter(persisted.pages.values()))
    shell = next(iter(persisted.blocks.values()))
    return page.id, shell.id


@pytest.mark.asyncio
async def test_primary_fixture_refuses_a_foreign_orphan_snapshot_before_any_write(
    spec: ProductSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    await _interrupted_phase_one(spec, source, monkeypatch)
    orphan = tmp_path / "orphan"
    orphan.mkdir()
    snapshot = orphan / "fixture-notion.json"
    snapshot.write_bytes((source / snapshot.name).read_bytes())
    before = snapshot.read_bytes()
    foreign = spec.model_copy(
        update={"spec_id": UUID(int=21), "product_id": UUID(int=22), "title": "Foreign Product"}
    )

    with pytest.raises(ProductBuildError, match="different ProductSpec"):
        await build_primary_fixture(foreign, orphan, LATER)

    assert snapshot.read_bytes() == before
    assert sorted(item.name for item in orphan.iterdir()) == ["fixture-notion.json"]


@pytest.mark.asyncio
async def test_primary_fixture_refuses_a_later_state_orphan_before_any_write(
    spec: ProductSpec, tmp_path: Path
) -> None:
    await build_primary_fixture(spec, tmp_path, WHEN)
    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    checkpoint.unlink()
    before = snapshot.read_bytes()

    with pytest.raises(ProductBuildError, match="later build state"):
        await build_primary_fixture(spec, tmp_path, LATER)

    assert not checkpoint.exists()
    assert snapshot.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["workflow_id", "version", "evidence"])
async def test_primary_fixture_rejects_same_identity_with_altered_spec_metadata(
    spec: ProductSpec, tmp_path: Path, field: str
) -> None:
    await build_primary_fixture(spec, tmp_path, WHEN)
    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    binding = tmp_path / "product-spec.json"
    before = (checkpoint.read_bytes(), snapshot.read_bytes())
    binding_before = binding.read_bytes() if binding.exists() else None
    if field == "workflow_id":
        altered = spec.model_copy(update={"workflow_id": UUID(int=31)})
    elif field == "version":
        altered = spec.model_copy(update={"version": spec.version + 1})
    else:
        altered = spec.model_copy(
            update={"evidence": (spec.evidence[0].model_copy(update={"safe_summary": "Altered"}),)}
        )
    assert (altered.spec_id, altered.product_id) == (spec.spec_id, spec.product_id)

    with pytest.raises(ProductBuildError, match="different ProductSpec"):
        await build_primary_fixture(altered, tmp_path, LATER)

    assert (checkpoint.read_bytes(), snapshot.read_bytes()) == before
    assert (binding.read_bytes() if binding.exists() else None) == binding_before


@pytest.mark.asyncio
async def test_primary_fixture_recovers_interrupted_phase_one_without_duplicating(
    spec: ProductSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page_id, shell_id = await _interrupted_phase_one(spec, tmp_path, monkeypatch)
    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    binding = tmp_path / "product-spec.json"
    created_at = durable_probe(snapshot, require_existing=True).pages[page_id].created_at
    assert not binding.exists()

    probe, primary = await build_primary_fixture(spec, tmp_path, LATER)

    assert primary.page_id == page_id
    assert primary.shell_block_id == shell_id
    assert probe.pages[page_id].created_at == created_at
    assert sum(page.title == spec.title for page in probe.pages.values()) == 1
    assert (
        sum(
            block.parent_id == page_id
            and block.content == design_shell_content(spec)
            and getattr(block, "icon", None) == DESIGN_SHELL_ICON
            for block in probe.blocks.values()
        )
        == 1
    )
    assert checkpoint.exists()
    assert json.loads(binding.read_bytes()) == spec.model_dump(mode="json")


@pytest.mark.asyncio
async def test_primary_fixture_refuses_a_checkpoint_without_a_spec_binding(
    spec: ProductSpec, tmp_path: Path
) -> None:
    await build_primary_fixture(spec, tmp_path, WHEN)
    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    binding = tmp_path / "product-spec.json"
    binding.unlink()
    before = (checkpoint.read_bytes(), snapshot.read_bytes())

    with pytest.raises(ProductBuildError, match="no canonical ProductSpec binding"):
        await build_primary_fixture(spec, tmp_path, LATER)

    assert (checkpoint.read_bytes(), snapshot.read_bytes()) == before
    assert not binding.exists()


@pytest.mark.asyncio
async def test_primary_fixture_refuses_an_invalid_spec_binding(
    spec: ProductSpec, tmp_path: Path
) -> None:
    await build_primary_fixture(spec, tmp_path, WHEN)
    checkpoint = tmp_path / "build-checkpoint.json"
    snapshot = tmp_path / "fixture-notion.json"
    binding = tmp_path / "product-spec.json"
    binding.write_text("{", encoding="utf-8")
    before = (checkpoint.read_bytes(), snapshot.read_bytes(), binding.read_bytes())

    with pytest.raises(ProductBuildError, match="spec binding is invalid"):
        await build_primary_fixture(spec, tmp_path, LATER)

    assert (checkpoint.read_bytes(), snapshot.read_bytes(), binding.read_bytes()) == before
