"""Exercise primary-only A09 QA over immutable A07 fixture evidence."""

import asyncio
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from money_machine.agents.base import AgentContext, AgentDefinition
from money_machine.agents.implementations.notion_product_builder import (
    BUILD_PHASES,
    ProductBuildError,
)
from money_machine.agents.implementations.notion_qa import dashboard_formula_expressions
from money_machine.agents.implementations.simulated_product_build import (
    SimulatedProductBuildAgent,
)
from money_machine.agents.implementations.simulated_product_qa import (
    evaluate_primary_product_qa,
)
from money_machine.config.settings import AgentCommissioningState
from money_machine.domain.enums import (
    AgentRunStatus,
    AutonomyMode,
    BranchOutcome,
    JobStatus,
    RetryClass,
    SideEffectClass,
)
from money_machine.domain.models.common import SuccessContract
from money_machine.domain.models.jobs import JobEnvelope
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.models.products import BuildResult
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from tests.unit.agents.test_notion_product_builder_variants import planner_spec

WHEN = datetime(2026, 12, 12, 12, tzinfo=UTC)
RESULT_ID = UUID(int=101)
EXPECTED_CHECKS = frozenset(
    {
        "structure",
        "spec_coverage",
        "design_shell",
        "identity_content",
        "linked_views",
        "formulas_compile",
        "notification_row",
        "palette",
        "page_count",
        "isolation",
    }
)


def _context(spec: ProductSpec) -> AgentContext:
    definition = AgentDefinition(
        agent_id="A07",
        name="Notion Product Builder",
        contract_version=1,
        system_prompt_reference="agent://A07/system/v1",
        input_contracts=("ProductSpec",),
        output_contracts=("BuildResult",),
        allowed_tools=(),
        default_side_effect_class="EXTERNAL_WRITE",
        timeout_seconds=300,
        commissioning_state=AgentCommissioningState.DESIGNED,
        commissioning_evidence=(),
    )
    return AgentContext(
        job=JobEnvelope(
            job_id=uuid4(),
            workflow_id=spec.workflow_id,
            object_id=spec.product_id,
            job_type="ProductBuildJob",
            object_type="products",
            owner_agent_id="A07",
            status=JobStatus.RUNNING,
            input={
                "mode": "simulation",
                "parent_job_id": str(uuid4()),
                "workflow_id": str(spec.workflow_id),
                "product_id": str(spec.product_id),
                "spec_id": str(spec.spec_id),
                "spec_version": spec.version,
                "dedupe_result_id": str(uuid4()),
            },
            scheduled_at=WHEN,
            attempt=1,
            max_attempts=3,
            idempotency_key="test-primary-qa",
            side_effect_class=SideEffectClass.EXTERNAL_WRITE,
            retry_class=RetryClass.IDEMPOTENT,
            success_contract=SuccessContract(output_model="BuildResult"),
        ),
        definition=definition,
        run_id=uuid4(),
        prompt_text="",
        prompt_reference=definition.system_prompt_reference,
        prompt_sha256="0" * 64,
        prompt_version=1,
        provider=FakeLLMProvider(),
        run_at=WHEN,
    )


async def _primary_build(spec: ProductSpec, root: Path) -> tuple[BuildResult, Path, bytes, bytes]:
    """Run the real A07 agent and return its build plus the saved evidence bytes."""
    context = _context(spec)
    agent = SimulatedProductBuildAgent(
        spec=spec, evidence_root=root, allowed_mode=AutonomyMode.SIMULATION
    )
    result = await agent.execute(context)
    assert result.status is AgentRunStatus.SUCCESS
    build = BuildResult.model_validate_json(json.dumps(result.output["build_result"]))
    directory = root / str(context.job.job_id)
    return (
        build,
        directory,
        (directory / "fixture-notion.json").read_bytes(),
        (directory / "build-checkpoint.json").read_bytes(),
    )


@pytest.fixture(scope="module")
def built(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[ProductSpec, BuildResult, Path, bytes, bytes]:
    spec = planner_spec()
    root = tmp_path_factory.mktemp("primary")
    build, directory, snapshot, checkpoint = asyncio.run(_primary_build(spec, root))
    return spec, build, directory, snapshot, checkpoint


def _files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def _document(snapshot: bytes) -> dict[str, Any]:
    return json.loads(snapshot)


def _damaged(snapshot: bytes, mutate: Callable[[dict[str, Any]], None]) -> bytes:
    payload = json.loads(snapshot)
    mutate(payload)
    return json.dumps(payload).encode("utf-8")


def _dumped(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, sort_keys=True) + "\n").encode("utf-8")


def _mutate_dashboard_formula(
    document: dict[str, Any], checkpoint: bytes, spec: ProductSpec, expression: str
) -> None:
    """Change one shared-database formula QA compares with the pinned spec."""
    name = "current_date"
    kind, expected = dashboard_formula_expressions(spec)[name]
    references = json.loads(checkpoint)["provider_object_references"]
    database_id = next(
        str(row["database_id"]) for row in references["shared_databases"] if row["kind"] == kind
    )
    properties = document["databases"][database_id]["fields"]["properties"]
    item = next(
        row
        for row in properties
        if row["fields"]["name"] == name
        and row["fields"]["type"] == "formula"
        and row["fields"]["config"]["formula"] is not None
    )
    formula = item["fields"]["config"]["formula"]["fields"]
    assert formula["expression"] == expected
    formula["expression"] = expression


def _remove_home_accent(document: dict[str, Any], home_page_id: str) -> None:
    accents = [
        block_id
        for block_id, block in document["blocks"].items()
        if block["fields"]["parent_id"] == home_page_id
        and str(block["fields"]["content"]).startswith("palette ")
        and block["type"] == "NotionCalloutBlock"
    ]
    assert accents
    del document["blocks"][accents[0]]


def _assert_fail(result: Any, code: str) -> None:
    assert result.outcome is BranchOutcome.FAIL
    assert code in result.defect_codes
    assert result.defect_codes
    assert any(not check.passed for check in result.checks)
    assert all(check.defect_code is not None for check in result.checks if not check.passed)


@pytest.mark.asyncio
async def test_primary_qa_passes_real_six_phase_build_without_variants(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, directory, snapshot, checkpoint = built
    before = _files(directory)

    result = await evaluate_primary_product_qa(
        spec, build, snapshot, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
    )

    assert result.outcome is BranchOutcome.PASS
    assert result.defect_codes == ()
    assert all(check.passed for check in result.checks)
    assert result.result_id == RESULT_ID
    assert result.build_result_id == build.result_id
    assert result.completed_at == WHEN
    assert result.checked_artifact_ids == (build.artifacts[0].artifact_id,)
    assert {check.name for check in result.checks} == EXPECTED_CHECKS
    assert EXPECTED_CHECKS.isdisjoint({"public_links", "fresh_duplicate", "variant_count"})
    assert result.evidence
    manifest = build.artifacts[0]
    assert {reference.artifact_id for reference in result.evidence} == {manifest.artifact_id}
    assert all(
        reference.artifact_id == manifest.artifact_id
        for check in result.checks
        for reference in check.evidence
    )
    assert {reference.sha256 for reference in result.evidence} == {
        manifest.sha256,
        sha256(snapshot).hexdigest(),
        sha256(checkpoint).hexdigest(),
    }
    references = json.loads(checkpoint)["provider_object_references"]
    assert json.loads(checkpoint)["checkpoint_names"] == list(BUILD_PHASES)
    assert {"variants", "qa", "fact_ledger"}.isdisjoint(references)
    assert all(
        page["fields"]["is_published"] is False for page in _document(snapshot)["pages"].values()
    )
    assert _files(directory) == before


@pytest.mark.asyncio
async def test_primary_qa_fails_a_genuine_missing_hub_defect(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, directory, snapshot, checkpoint = built
    hub_page_id = str(
        json.loads(checkpoint)["provider_object_references"]["identity_hubs"][0]["page_id"]
    )
    damaged = _damaged(snapshot, lambda document: document["pages"].pop(hub_page_id))
    before = _files(directory)

    result = await evaluate_primary_product_qa(
        spec, build, damaged, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
    )

    _assert_fail(result, "SPEC_COVERAGE")
    assert "PRIMARY_STRUCTURE" in result.defect_codes
    assert _files(directory) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", ["1", 'prop("Due")'])
async def test_primary_qa_fails_a_genuine_formula_defect(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes], expression: str
) -> None:
    spec, build, directory, snapshot, checkpoint = built
    damaged = _damaged(
        snapshot, lambda document: _mutate_dashboard_formula(document, checkpoint, spec, expression)
    )
    before = _files(directory)

    result = await evaluate_primary_product_qa(
        spec, build, damaged, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
    )

    checks = {check.name: check for check in result.checks}
    assert checks["formulas_compile"].passed is False
    assert checks["formulas_compile"].defect_code == "FORMULAS_COMPILE"
    assert checks["notification_row"].passed is True
    _assert_fail(result, "FORMULAS_COMPILE")
    assert _files(directory) == before


@pytest.mark.asyncio
async def test_primary_qa_reports_damaged_notification_row_independently(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, checkpoint = built
    notice = json.loads(checkpoint)["provider_object_references"]["notification_dashboard"]

    def relocate_row(document: dict[str, Any]) -> None:
        document["pages"][notice["row_page_id"]]["fields"]["parent_id"] = "unrelated-database"

    damaged = _damaged(snapshot, relocate_row)
    result = await evaluate_primary_product_qa(
        spec, build, damaged, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
    )

    checks = {check.name: check for check in result.checks}
    assert checks["formulas_compile"].passed is True
    assert checks["notification_row"].passed is False
    assert checks["notification_row"].defect_code == "NOTIFICATION_ROW"
    _assert_fail(result, "NOTIFICATION_ROW")


@pytest.mark.asyncio
async def test_primary_qa_reports_only_the_checked_manifest(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, checkpoint = built
    manifest = build.artifacts[0]
    unrelated = manifest.model_copy(update={"artifact_id": UUID(int=102), "logical_role": "extra"})
    augmented = build.model_copy(update={"artifacts": (unrelated, manifest)})

    result = await evaluate_primary_product_qa(
        spec, augmented, snapshot, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
    )

    assert result.outcome is BranchOutcome.PASS
    assert result.checked_artifact_ids == (manifest.artifact_id,)
    assert {reference.artifact_id for reference in result.evidence} == {manifest.artifact_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("manifest_count", [0, 2])
async def test_primary_qa_requires_exactly_one_primary_manifest(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes], manifest_count: int
) -> None:
    spec, build, _, snapshot, checkpoint = built
    manifest = build.artifacts[0]
    duplicate = manifest.model_copy(update={"artifact_id": UUID(int=102)})
    invalid = build.model_copy(update={"artifacts": (manifest, duplicate)[:manifest_count]})

    with pytest.raises(ProductBuildError, match="requires one primary build manifest"):
        await evaluate_primary_product_qa(
            spec, invalid, snapshot, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
        )


@pytest.mark.asyncio
async def test_primary_qa_fails_a_genuine_palette_defect(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, directory, snapshot, checkpoint = built
    home_page_id = str(json.loads(checkpoint)["provider_object_references"]["top_level_page_id"])
    damaged = _damaged(snapshot, lambda document: _remove_home_accent(document, home_page_id))
    before = _files(directory)

    result = await evaluate_primary_product_qa(
        spec, build, damaged, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
    )

    _assert_fail(result, "PALETTE")
    assert _files(directory) == before


@pytest.mark.asyncio
async def test_primary_qa_rejects_missing_evidence(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, checkpoint = built

    with pytest.raises(ProductBuildError, match="snapshot evidence is missing"):
        await evaluate_primary_product_qa(
            spec, build, b"", checkpoint, result_id=RESULT_ID, recorded_at=WHEN
        )
    with pytest.raises(ProductBuildError, match="checkpoint evidence is missing"):
        await evaluate_primary_product_qa(
            spec, build, snapshot, b"", result_id=RESULT_ID, recorded_at=WHEN
        )


@pytest.mark.asyncio
async def test_primary_qa_rejects_corrupt_evidence(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, checkpoint = built

    with pytest.raises(ProductBuildError, match="snapshot evidence is not verified"):
        await evaluate_primary_product_qa(
            spec, build, b"{", checkpoint, result_id=RESULT_ID, recorded_at=WHEN
        )
    with pytest.raises(ProductBuildError, match="checkpoint evidence is not verified"):
        await evaluate_primary_product_qa(
            spec, build, snapshot, b"{\n", result_id=RESULT_ID, recorded_at=WHEN
        )
    with pytest.raises(ProductBuildError, match="checkpoint evidence is not verified"):
        await evaluate_primary_product_qa(
            spec, build, snapshot, b"{}\n", result_id=RESULT_ID, recorded_at=WHEN
        )


@pytest.mark.asyncio
async def test_primary_qa_rejects_a_checkpoint_with_an_oversized_integer(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, _ = built
    previous_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        with pytest.raises(ProductBuildError, match="checkpoint evidence is not verified"):
            await evaluate_primary_product_qa(
                spec,
                build,
                snapshot,
                b'{"unexpected": ' + b"1" * 4301 + b"}\n",
                result_id=RESULT_ID,
                recorded_at=WHEN,
            )
    finally:
        sys.set_int_max_str_digits(previous_limit)


@pytest.mark.asyncio
async def test_primary_qa_rejects_a_forged_checkpoint_digest(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, checkpoint = built
    document = json.loads(checkpoint)
    document["palette_name"] = "Tampered"
    forged = _dumped(document)

    with pytest.raises(ProductBuildError, match="checkpoint evidence is not verified"):
        await evaluate_primary_product_qa(
            spec, build, snapshot, forged, result_id=RESULT_ID, recorded_at=WHEN
        )


@pytest.mark.asyncio
async def test_primary_qa_rejects_a_mismatched_checkpoint(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes], tmp_path: Path
) -> None:
    spec, build, _, snapshot, _ = built
    _, _, _, other_checkpoint = await _primary_build(spec, tmp_path / "second")

    with pytest.raises(ProductBuildError, match="checkpoint does not match the BuildResult"):
        await evaluate_primary_product_qa(
            spec, build, snapshot, other_checkpoint, result_id=RESULT_ID, recorded_at=WHEN
        )


@pytest.mark.asyncio
async def test_primary_qa_rejects_a_mismatched_snapshot(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes], tmp_path: Path
) -> None:
    spec, build, _, _, checkpoint = built
    _, _, other_snapshot, _ = await _primary_build(spec, tmp_path / "second")

    with pytest.raises(ProductBuildError, match="snapshot home page is missing"):
        await evaluate_primary_product_qa(
            spec, build, other_snapshot, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
        )


@pytest.mark.asyncio
async def test_primary_qa_rejects_a_mismatched_or_non_primary_build(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, checkpoint = built
    foreign = build.model_copy(update={"spec_id": UUID(int=999)})
    variant = build.model_copy(update={"build_kind": "VARIANT"})
    incomplete = build.model_copy(
        update={"checkpoint_names": ("aesthetics_and_content_completion",)}
    )

    with pytest.raises(ProductBuildError, match="does not match the ProductSpec"):
        await evaluate_primary_product_qa(
            spec, foreign, snapshot, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
        )
    with pytest.raises(ProductBuildError, match="completed primary build"):
        await evaluate_primary_product_qa(
            spec, variant, snapshot, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
        )
    with pytest.raises(ProductBuildError, match="completed primary build"):
        await evaluate_primary_product_qa(
            spec, incomplete, snapshot, checkpoint, result_id=RESULT_ID, recorded_at=WHEN
        )


@pytest.mark.asyncio
async def test_primary_qa_rejects_a_non_uuid_result_identity(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, checkpoint = built

    with pytest.raises(ProductBuildError, match="identity must be a UUID"):
        await evaluate_primary_product_qa(
            spec,
            build,
            snapshot,
            checkpoint,
            result_id="not-a-uuid",  # pyright: ignore[reportArgumentType]
            recorded_at=WHEN,
        )


@pytest.mark.asyncio
async def test_primary_qa_rejects_a_naive_completion_time(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, checkpoint = built

    with pytest.raises(ProductBuildError, match="timezone-aware"):
        await evaluate_primary_product_qa(
            spec,
            build,
            snapshot,
            checkpoint,
            result_id=RESULT_ID,
            recorded_at=datetime(2026, 12, 12, 12),
        )


@pytest.mark.asyncio
async def test_primary_qa_records_a_later_completion_time_verbatim(
    built: tuple[ProductSpec, BuildResult, Path, bytes, bytes],
) -> None:
    spec, build, _, snapshot, checkpoint = built
    later = WHEN + timedelta(hours=1)

    result = await evaluate_primary_product_qa(
        spec, build, snapshot, checkpoint, result_id=RESULT_ID, recorded_at=later
    )

    assert result.outcome is BranchOutcome.PASS
    assert result.completed_at == later
