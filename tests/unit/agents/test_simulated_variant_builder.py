"""Verify repeatable A08 output against exact A07 evidence."""

import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from money_machine.agents.implementations import simulated_variant_builder
from money_machine.agents.implementations.notion_product_builder import ProductBuildError
from money_machine.agents.implementations.notion_variants import load_variant_checkpoint
from money_machine.agents.implementations.simulated_product_build import SimulatedProductBuildAgent
from money_machine.agents.implementations.simulated_variant_builder import build_simulated_variants
from money_machine.application.fixture_provider import restore_probe
from money_machine.assets.fixture_bundle import sha
from money_machine.domain.models.products import BuildResult
from tests.unit.agents.test_notion_product_builder_variants import planner_spec
from tests.unit.agents.test_simulated_product_build import (
    WHEN,
    _context,  # pyright: ignore[reportPrivateUsage]
)


def _files(directory: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}


@pytest.fixture
async def primary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    spec = planner_spec()
    context = _context(spec)
    monkeypatch.setattr(
        "money_machine.agents.implementations.simulated_product_build._observed_now", lambda: WHEN
    )
    result = await SimulatedProductBuildAgent(
        spec=spec, evidence_root=tmp_path, allowed_mode="simulation"
    ).execute(context)
    build = BuildResult.model_validate_json(json.dumps(result.output["build_result"]))
    directory = tmp_path / str(context.job.job_id)
    return spec, build, directory


@pytest.mark.asyncio
async def test_variants_are_isolated_verified_and_replayed(primary, tmp_path: Path) -> None:
    spec, build, directory = primary
    original = _files(directory)
    job_id, run_id = uuid4(), uuid4()
    started = WHEN + timedelta(minutes=1)
    completed = started + timedelta(seconds=1)

    async def generate(run=run_id, start=started, end=completed):
        return await build_simulated_variants(
            spec=spec,
            build=build,
            snapshot=original[directory / "fixture-notion.json"],
            checkpoint=original[directory / "build-checkpoint.json"],
            job_id=job_id,
            run_id=run,
            started_at=start,
            completed_at=end,
            evidence_root=tmp_path,
        )

    result = await generate()
    assert result.build.build_kind == "VARIANT"
    assert result.build.completed_at == completed
    assert all(type(value) is str for value in result.build.provider_object_references.values())
    assert tuple(row.name for row in result.variants) == spec.colour_variants
    assert tuple(row.colour for row in result.variants) == tuple(t.hex for t in spec.palette_tokens)
    assert len({row.page_id for row in result.variants}) == len(spec.colour_variants)
    assert len({row.secret_link for row in result.variants}) == len(spec.colour_variants)
    (artifact,) = result.build.artifacts
    path = Path(artifact.storage_reference)
    assert path.parent == tmp_path / "a08-variants" / str(job_id)
    assert artifact.producing_job_id == job_id
    assert artifact.producing_agent_run_id == run_id
    data = path.read_bytes()
    assert sha(data) == artifact.sha256
    document = json.loads(data)
    assert document["primary_build_result_id"] == str(build.result_id)
    assert document["inputs"]["fixture-notion.json"]["sha256"] == sha(
        original[directory / "fixture-notion.json"]
    )
    assert document["started_at"] == started.isoformat()
    assert document["completed_at"] == completed.isoformat()
    snapshot = restore_probe((path.parent / "fixture-notion.json").read_bytes())
    checkpoint, _ = load_variant_checkpoint(path.parent / "build-checkpoint.json")
    assert checkpoint.build_kind == "PRIMARY"
    assert len(checkpoint.variants) == len(result.variants)
    for row in result.variants:
        assert await snapshot.get_public_url(row.page_id) == row.secret_link

    saved = _files(path.parent)
    assert await generate() == result
    assert _files(path.parent) == saved
    path.parent.rename(tmp_path / "first-build")
    assert await generate() == result
    assert _files(path.parent) == saved
    with pytest.raises(ProductBuildError):
        await generate(end=completed + timedelta(seconds=1))
    second = await generate(uuid4(), completed, completed + timedelta(seconds=1))
    assert second.variants == result.variants
    assert second.build.result_id != result.build.result_id
    assert len(_files(path.parent)) == len(saved) + 1
    assert all(file.read_bytes() == raw for file, raw in saved.items())
    assert _files(directory) == original

    # The two supplied fixture members come from A07, so a damaged A08
    # candidate is never silently reconstructed or supplied to the A07 parser.
    (path.parent / "fixture-notion.json").write_bytes(b"{}\n")
    damaged = _files(path.parent)
    with pytest.raises(ProductBuildError):
        await generate(uuid4())
    assert _files(path.parent) == damaged
    assert _files(directory) == original


@pytest.mark.parametrize(
    "member", ["snapshot", "checkpoint", "spec", "build", "references", "manifest"]
)
@pytest.mark.asyncio
async def test_variants_refuse_unbound_input_before_writes(primary, tmp_path: Path, member) -> None:
    spec, build, directory = primary
    (artifact,) = build.artifacts
    path = Path(artifact.storage_reference)
    if member == "manifest":
        path.write_bytes(path.read_bytes() + b" ")
    snapshot = (directory / "fixture-notion.json").read_bytes()
    checkpoint = (directory / "build-checkpoint.json").read_bytes()
    before = _files(tmp_path)
    if member == "spec":
        spec = spec.model_copy(update={"buyer_problem": "foreign problem"})
    if member == "build":
        build = build.model_copy(update={"result_id": uuid4()})
    if member == "references":
        build = build.model_copy(update={"provider_object_references": {}})

    with pytest.raises(ProductBuildError):
        await build_simulated_variants(
            spec=spec,
            build=build,
            snapshot=snapshot + b" " if member == "snapshot" else snapshot,
            checkpoint=checkpoint + b" " if member == "checkpoint" else checkpoint,
            job_id=uuid4(),
            run_id=uuid4(),
            started_at=WHEN,
            completed_at=WHEN,
            evidence_root=tmp_path,
        )

    assert _files(tmp_path) == before
    assert not (tmp_path / "a08-variants").exists()


@pytest.mark.asyncio
async def test_completion_is_observed_after_generation_and_verification(
    primary, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, build, directory = primary
    original = _files(directory)
    job_id, run_id = uuid4(), uuid4()
    started = WHEN + timedelta(minutes=1)
    observed = started + timedelta(seconds=7)
    events: list[str] = []
    staged_document: dict[str, object] = {}
    real_build = simulated_variant_builder.build_variants
    real_verify = simulated_variant_builder.verify_variants

    async def tracked_build(*args, **kwargs):
        events.append("build")
        return await real_build(*args, **kwargs)

    async def tracked_verify(*args, **kwargs):
        result = await real_verify(*args, **kwargs)
        events.append("verify")
        return result

    def clock():
        candidates = list((tmp_path / "a08-variants").rglob("build-checkpoint.json"))
        assert len(candidates) == 1
        staged, _ = load_variant_checkpoint(candidates[0])
        assert tuple(row.name for row in staged.variants) == spec.colour_variants
        assert not list(candidates[0].parent.glob("variant-manifest-*.json"))
        staged_document.update(json.loads(candidates[0].read_bytes()))
        events.append("clock")
        return observed

    monkeypatch.setattr(simulated_variant_builder, "build_variants", tracked_build)
    monkeypatch.setattr(simulated_variant_builder, "verify_variants", tracked_verify)
    monkeypatch.setattr(simulated_variant_builder, "_observed_now", clock)

    result = await build_simulated_variants(
        spec=spec,
        build=build,
        snapshot=original[directory / "fixture-notion.json"],
        checkpoint=original[directory / "build-checkpoint.json"],
        job_id=job_id,
        run_id=run_id,
        started_at=started,
        evidence_root=tmp_path,
    )

    assert events == ["build", "verify", "clock", "verify", "verify"]
    assert result.build.completed_at == observed
    (artifact,) = result.build.artifacts
    assert artifact.created_at == observed
    path = Path(artifact.storage_reference)
    document = json.loads(path.read_bytes())
    assert document["completed_at"] == observed.isoformat()
    checkpoint, _ = load_variant_checkpoint(path.parent / "build-checkpoint.json")
    assert checkpoint.recorded_at == observed
    finalized = json.loads((path.parent / "build-checkpoint.json").read_bytes())
    comparable = json.loads(json.dumps(staged_document))
    comparable["recorded_at"] = finalized["recorded_at"]
    comparable["progress"]["record_digest"] = finalized["progress"]["record_digest"]
    assert comparable == finalized
    fixture = restore_probe((path.parent / "fixture-notion.json").read_bytes())
    for row in result.variants:
        page = fixture.pages[row.page_id]
        assert page.created_at == page.updated_at == observed
        assert fixture.blocks[row.accent_block_id].created_at == observed
        assert fixture.blocks[row.vocabulary_block_id].created_at == observed

    saved = _files(path.parent)
    path.parent.rename(tmp_path / "observed-build")
    explicit = await build_simulated_variants(
        spec=spec,
        build=build,
        snapshot=original[directory / "fixture-notion.json"],
        checkpoint=original[directory / "build-checkpoint.json"],
        job_id=job_id,
        run_id=run_id,
        started_at=started,
        completed_at=observed,
        evidence_root=tmp_path,
    )
    assert explicit == result
    assert _files(path.parent) == saved
    assert _files(directory) == original


@pytest.mark.asyncio
async def test_new_run_completion_is_observed_after_existing_evidence_verification(
    primary, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, build, directory = primary
    original = _files(directory)
    job_id = uuid4()
    started = WHEN + timedelta(minutes=1)
    origin_completed = started + timedelta(seconds=1)
    snapshot = original[directory / "fixture-notion.json"]
    checkpoint_bytes = original[directory / "build-checkpoint.json"]
    first = await build_simulated_variants(
        spec=spec,
        build=build,
        snapshot=snapshot,
        checkpoint=checkpoint_bytes,
        job_id=job_id,
        run_id=uuid4(),
        started_at=started,
        completed_at=origin_completed,
        evidence_root=tmp_path,
    )
    saved = _files(tmp_path / "a08-variants")
    replay_completed = origin_completed + timedelta(seconds=5)
    events: list[str] = []
    real_verify = simulated_variant_builder.verify_variants

    async def tracked_verify(*args, **kwargs):
        result = await real_verify(*args, **kwargs)
        events.append("verify")
        return result

    def clock():
        events.append("clock")
        return replay_completed

    monkeypatch.setattr(simulated_variant_builder, "verify_variants", tracked_verify)
    monkeypatch.setattr(simulated_variant_builder, "_observed_now", clock)

    second = await build_simulated_variants(
        spec=spec,
        build=build,
        snapshot=snapshot,
        checkpoint=checkpoint_bytes,
        job_id=job_id,
        run_id=uuid4(),
        started_at=origin_completed,
        evidence_root=tmp_path,
    )

    assert events == ["verify", "clock"]
    assert second.build.completed_at == replay_completed
    (artifact,) = second.build.artifacts
    assert artifact.created_at == replay_completed
    document = json.loads(Path(artifact.storage_reference).read_bytes())
    assert document["completed_at"] == replay_completed.isoformat()
    first_path = Path(first.build.artifacts[0].storage_reference)
    origin, _ = load_variant_checkpoint(first_path.parent / "build-checkpoint.json")
    assert origin.recorded_at == origin_completed
    after = _files(tmp_path / "a08-variants")
    assert set(after) - set(saved) == {Path(artifact.storage_reference)}
    assert all(after[path] == data for path, data in saved.items())
    assert _files(directory) == original


@pytest.mark.asyncio
async def test_backwards_completion_is_refused_without_installing_evidence(
    primary, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, build, directory = primary
    original = _files(directory)
    job_id = uuid4()
    started = WHEN + timedelta(minutes=1)
    snapshot = original[directory / "fixture-notion.json"]
    checkpoint_bytes = original[directory / "build-checkpoint.json"]
    before = _files(tmp_path)

    with pytest.raises(ProductBuildError, match="variant run times"):
        await build_simulated_variants(
            spec=spec,
            build=build,
            snapshot=snapshot,
            checkpoint=checkpoint_bytes,
            job_id=job_id,
            run_id=uuid4(),
            started_at=started,
            completed_at=started - timedelta(seconds=1),
            evidence_root=tmp_path,
        )
    assert _files(tmp_path) == before

    monkeypatch.setattr(
        simulated_variant_builder, "_observed_now", lambda: started - timedelta(seconds=1)
    )
    with pytest.raises(ProductBuildError, match="variant completion predates"):
        await build_simulated_variants(
            spec=spec,
            build=build,
            snapshot=snapshot,
            checkpoint=checkpoint_bytes,
            job_id=job_id,
            run_id=uuid4(),
            started_at=started,
            evidence_root=tmp_path,
        )
    assert _files(tmp_path) == before
    assert not list((tmp_path / "a08-variants").rglob("variant-manifest-*.json"))

    origin_completed = started + timedelta(seconds=10)
    first = await build_simulated_variants(
        spec=spec,
        build=build,
        snapshot=snapshot,
        checkpoint=checkpoint_bytes,
        job_id=job_id,
        run_id=uuid4(),
        started_at=started,
        completed_at=origin_completed,
        evidence_root=tmp_path,
    )
    saved = _files(tmp_path / "a08-variants")
    replay_started = started + timedelta(seconds=1)
    replay_completed = started + timedelta(seconds=2)
    monkeypatch.setattr(simulated_variant_builder, "_observed_now", lambda: replay_completed)
    with pytest.raises(ProductBuildError, match="predates the originating run completion"):
        await build_simulated_variants(
            spec=spec,
            build=build,
            snapshot=snapshot,
            checkpoint=checkpoint_bytes,
            job_id=job_id,
            run_id=uuid4(),
            started_at=replay_started,
            evidence_root=tmp_path,
        )
    assert _files(tmp_path / "a08-variants") == saved

    with pytest.raises(ProductBuildError, match="predates the originating run completion"):
        await build_simulated_variants(
            spec=spec,
            build=build,
            snapshot=snapshot,
            checkpoint=checkpoint_bytes,
            job_id=job_id,
            run_id=uuid4(),
            started_at=replay_started,
            completed_at=replay_completed,
            evidence_root=tmp_path,
        )
    assert _files(tmp_path / "a08-variants") == saved
    assert _files(directory) == original
    assert first.build.completed_at == origin_completed
