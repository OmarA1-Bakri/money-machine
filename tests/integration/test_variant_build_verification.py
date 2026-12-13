"""Read back evidence from a claimed A07 → A09 → A08 simulation."""

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from money_machine.agents.base import AgentContext
from money_machine.agents.implementations import simulated_variant_agent, simulated_variant_builder
from money_machine.agents.implementations.notion_product_builder import ProductBuildError
from money_machine.agents.implementations.notion_progress import (
    PROGRESS_KEY,
    stamp_integrity_digest,
)
from money_machine.agents.implementations.simulated_variant_agent import SimulatedVariantBuildAgent
from money_machine.agents.implementations.simulated_variant_builder import SimulatedVariantBuild
from money_machine.agents.runtime import AgentRunner
from money_machine.application.variant_build_evidence import (
    canonical_bytes,
    fingerprint,
    read_object,
)
from money_machine.application.variant_build_input import VariantBuildInput
from money_machine.application.variant_build_verification import verify_variant_build
from money_machine.domain.enums import AgentRunStatus
from money_machine.domain.models.products import BuildResult
from tests.integration.test_simulated_qa_worker import claimed_qa as claimed_qa
from tests.integration.test_simulated_variant_agent import verified_claim as verified_claim
from tests.integration.test_variant_build_input import claimed_variant as claimed_variant

type SavedRuns = tuple[
    VariantBuildInput, AgentContext, SimulatedVariantBuild, AgentContext, SimulatedVariantBuild
]


@pytest.fixture
async def saved_runs(
    verified_claim: tuple[VariantBuildInput, AgentContext, AgentRunner],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> SavedRuns:
    verified, origin, _ = verified_claim
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    origin_end = origin.run_at + timedelta(seconds=1)
    monkeypatch.setattr(simulated_variant_builder, "_observed_now", lambda: origin_end)
    assert (await agent.execute(origin)).status is AgentRunStatus.SUCCESS
    first = agent.variant_build
    assert first is not None
    replay = replace(origin, run_id=uuid4(), run_at=origin_end + timedelta(seconds=1))
    replay_end = replay.run_at + timedelta(seconds=1)
    monkeypatch.setattr(simulated_variant_builder, "_observed_now", lambda: replay_end)
    assert (await agent.execute(replay)).status is AgentRunStatus.SUCCESS
    second = agent.variant_build
    assert second is not None

    async def refuse_builder(**kwargs: object) -> SimulatedVariantBuild:
        pytest.fail("readback invoked the builder")

    monkeypatch.setattr(simulated_variant_agent, "build_simulated_variants", refuse_builder)
    monkeypatch.setattr(simulated_variant_builder, "build_simulated_variants", refuse_builder)
    return verified, origin, first, replay, second


def _tree(root: Path) -> dict[Path, tuple[bytes | None, int]]:
    return {
        path.relative_to(root): (
            path.read_bytes() if path.is_file() else None,
            path.stat().st_mtime_ns,
        )
        for path in root.rglob("*")
    }


async def test_reads_origin_and_later_replay_without_touching_evidence(
    saved_runs: SavedRuns, tmp_path: Path
) -> None:
    verified, origin, first, replay, second = saved_runs
    assert first.build.completed_at == origin.run_at + timedelta(seconds=1)
    assert first.build.completed_at < replay.run_at
    assert second.build.completed_at == replay.run_at + timedelta(seconds=1)
    assert first.variants == second.variants
    before = _tree(tmp_path)
    for context, expected in ((origin, first), (replay, second)):
        result = await verify_variant_build(
            verified=verified,
            build=expected.build,
            job_id=verified.variant_job_id,
            run_id=context.run_id,
            started_at=context.run_at,
            evidence_root=tmp_path,
        )
        assert result == expected
        assert _tree(tmp_path) == before


def _rewrite_manifest(build: BuildResult, document: dict[str, object]) -> BuildResult:
    (artifact,) = build.artifacts
    raw = canonical_bytes(document)
    Path(artifact.storage_reference).write_bytes(raw)
    return build.model_copy(update={"artifacts": (artifact.model_copy(update=fingerprint(raw)),)})


@pytest.mark.parametrize(
    "damage",
    [
        "missing_directory",
        "missing_output",
        "missing_origin",
        "missing_replay",
        "foreign_artifact",
        "foreign_link",
        "checkpoint_semantics",
        "manifest_type",
        "primary_member",
        "job_pin",
        "run_pin",
        "time_pin",
        "source_pin",
    ],
)
async def test_refuses_changed_or_missing_evidence_without_repair(
    saved_runs: SavedRuns, tmp_path: Path, damage: str
) -> None:
    verified, origin, first, replay, second = saved_runs
    build = second.build
    job_id, run_id, started_at = verified.variant_job_id, replay.run_id, replay.run_at
    path = Path(build.artifacts[0].storage_reference)
    directory = path.parent
    if damage == "missing_directory":
        directory.rename(directory.with_name("unrelated"))
    elif damage == "missing_output":
        (directory / "fixture-notion.json").unlink()
    elif damage == "missing_origin":
        Path(first.build.artifacts[0].storage_reference).unlink()
    elif damage == "missing_replay":
        path.unlink()
    elif damage == "foreign_artifact":
        build = build.model_copy(update={"artifacts": first.build.artifacts})
    elif damage in {"foreign_link", "checkpoint_semantics", "manifest_type"}:
        # Use the origin so a stale sibling manifest cannot account for the rejection.
        path.unlink()
        build = first.build
        run_id, started_at = origin.run_id, origin.run_at
        path = Path(build.artifacts[0].storage_reference)
        document = read_object(path.read_bytes())
        if damage == "manifest_type":
            document["schema_version"] = True
        else:
            member = directory / (
                "fixture-notion.json" if damage == "foreign_link" else "build-checkpoint.json"
            )
            payload = read_object(member.read_bytes())
            if damage == "foreign_link":
                pages = payload["pages"]
                assert isinstance(pages, dict)
                page_id = first.variants[0].page_id
                pages[page_id]["fields"]["public_url"] = "https://fixture.notion.site/foreign"
                raw = canonical_bytes(payload)
            else:
                progress = payload[PROGRESS_KEY]
                assert isinstance(progress, dict)
                progress["page_counts"]["pages"] += 1
                signed = stamp_integrity_digest(payload)
                raw = (json.dumps(signed, sort_keys=True, separators=(",", ":")) + "\n").encode()
            member.write_bytes(raw)
            files = document["files"]
            assert isinstance(files, dict)
            files[member.name] = fingerprint(raw)
        build = _rewrite_manifest(build, document)
    elif damage == "primary_member":
        (tmp_path / str(verified.build_job_id) / "fixture-notion.json").unlink()
    elif damage == "job_pin":
        job_id = uuid4()
    elif damage == "run_pin":
        run_id = uuid4()
    elif damage == "time_pin":
        started_at -= timedelta(microseconds=1)
    else:
        verified = replace(verified, build_run_id=uuid4())

    before = _tree(tmp_path)
    with pytest.raises(ProductBuildError) as error:
        await verify_variant_build(
            verified=verified,
            build=build,
            job_id=job_id,
            run_id=run_id,
            started_at=started_at,
            evidence_root=tmp_path,
        )
    assert "https://" not in str(error.value)
    assert _tree(tmp_path) == before
