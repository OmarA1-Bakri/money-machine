"""A07 primary build against the durable, local Notion fixture."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid5

from money_machine.agents.base import AgentContext, BaseAgent
from money_machine.agents.implementations.notion_product_builder import (
    BUILD_KIND_PRIMARY,
    BUILD_PHASES,
    BUILD_PHASES_COMPLETE,
    ProductBuildError,
    require_datetime,
    require_spec,
)
from money_machine.agents.implementations.notion_progress import load_payload
from money_machine.application.fixture_product import SPEC_BINDING, build_primary_fixture
from money_machine.assets.fixture_bundle import sha, write_json
from money_machine.domain.enums import AgentRunStatus, AutonomyMode
from money_machine.domain.models._base import JsonObject
from money_machine.domain.models.common import ArtifactReference
from money_machine.domain.models.jobs import AgentResult
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.models.products import BuildResult

_CHECKPOINT = "build-checkpoint.json"
_PRIMARY_FILES = (_CHECKPOINT, "fixture-notion.json", SPEC_BINDING)
_MANIFEST_PREFIX = "primary-manifest-"
_RUN_TIMES_PREFIX = "primary-run-times-"
_EXECUTION: JsonObject = {
    "execution_mode": AutonomyMode.SIMULATION.value,
    "inference_performed": False,
}


def _uuid_string(value: object) -> str:
    if isinstance(value, str):
        try:
            if str(UUID(value)) == value:
                return value
        except ValueError:
            pass
    raise ProductBuildError("simulation build requires canonical UUID references")


def _observed_now() -> datetime:
    """The wall clock at which this run's build work is observed."""
    return datetime.now(UTC)


def _run_times_name(run_id: UUID | str) -> str:
    return f"{_RUN_TIMES_PREFIX}{run_id}.json"


def _run_times_path(directory: Path, run_id: UUID | str) -> Path:
    return directory / _run_times_name(run_id)


def _aware_datetime(value: object) -> datetime:
    if type(value) is not str:
        raise ProductBuildError("primary run observation must use ISO datetimes")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ProductBuildError("primary run observation must use ISO datetimes") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ProductBuildError("primary run observation must be timezone-aware")
    return parsed


def _parse_run_times(data: bytes) -> tuple[datetime, datetime]:
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise ProductBuildError("primary run observation is invalid") from None
    if type(payload) is not dict or set(payload) != {"started_at", "completed_at"}:
        raise ProductBuildError("primary run observation is invalid")
    started_at = _aware_datetime(payload["started_at"])
    completed_at = _aware_datetime(payload["completed_at"])
    if completed_at < started_at:
        raise ProductBuildError("primary run observation ends before it starts")
    return started_at, completed_at


def _read_run_times(path: Path) -> tuple[datetime, datetime]:
    if path.is_symlink() or not path.is_file():
        raise ProductBuildError("primary run observation must be a local file")
    try:
        data = path.read_bytes()
    except OSError:
        raise ProductBuildError("primary run observation could not be read") from None
    return _parse_run_times(data)


def _fingerprint_files(directory: Path, run_id: UUID | str) -> JsonObject:
    """Fingerprint the shared fixture evidence plus the observation of one run.

    The observation is per run, so a retry verifies its own timestamps while every
    earlier run's manifest is checked against that earlier run's own observation.
    """
    files: JsonObject = {}
    for name in (*_PRIMARY_FILES, _run_times_name(run_id)):
        try:
            data = (directory / name).read_bytes()
        except OSError:
            raise ProductBuildError("primary build evidence file is unavailable") from None
        files[name] = {"byte_size": len(data), "sha256": sha(data)}
    return files


def _manifest_bytes(path: Path, document: JsonObject) -> bytes:
    try:
        data = path.read_bytes()
    except OSError:
        raise ProductBuildError("primary build manifest could not be read") from None
    expected = (json.dumps(document, sort_keys=True, indent=2) + "\n").encode()
    if data != expected:
        raise ProductBuildError("primary build manifest does not match verified evidence")
    return data


class SimulatedProductBuildAgent(BaseAgent):
    """Run the pinned ProductSpec under persisted simulation authority."""

    agent_id = "A07"

    def __init__(self, *, spec: ProductSpec, evidence_root: Path, allowed_mode: str) -> None:
        self._spec = require_spec(spec)
        self._evidence_root = evidence_root
        self._allowed_mode = allowed_mode

    def _bind_job(self, context: AgentContext) -> JsonObject:
        job = context.job
        spec = self._spec
        if (
            self._allowed_mode != AutonomyMode.SIMULATION
            or job.input.get("mode") != AutonomyMode.SIMULATION
        ):
            raise ProductBuildError("A07 primary fixture requires simulation authority")
        if (
            context.definition.agent_id != self.agent_id
            or job.owner_agent_id != self.agent_id
            or job.job_type != "ProductBuildJob"
            or job.object_type != "products"
            or job.success_contract.output_model != "BuildResult"
        ):
            raise ProductBuildError("A07 primary fixture requires its ProductBuildJob")
        if (
            job.workflow_id != spec.workflow_id
            or job.object_id != spec.product_id
            or job.input.get("workflow_id") != str(spec.workflow_id)
            or job.input.get("product_id") != str(spec.product_id)
            or job.input.get("spec_id") != str(spec.spec_id)
            or type(job.input.get("spec_version")) is not int
            or job.input["spec_version"] != spec.version
        ):
            raise ProductBuildError("A07 ProductBuildJob does not match the pinned ProductSpec")
        parent_job_id = _uuid_string(job.input.get("parent_job_id"))
        if parent_job_id == str(job.job_id):
            raise ProductBuildError("A07 ProductBuildJob cannot be its own dedupe predecessor")
        return {
            **_EXECUTION,
            "schema_version": 1,
            "producing_job_id": str(job.job_id),
            "parent_job_id": parent_job_id,
            "dedupe_result_id": _uuid_string(job.input.get("dedupe_result_id")),
            "workflow_id": str(spec.workflow_id),
            "product_id": str(spec.product_id),
            "spec_id": str(spec.spec_id),
            "spec_version": spec.version,
            "build_kind": BUILD_KIND_PRIMARY,
            "checkpoint_names": list(BUILD_PHASES),
        }

    async def execute(self, context: AgentContext) -> AgentResult:
        document = self._bind_job(context)
        require_datetime(context.run_at)
        directory = self._evidence_root.resolve() / str(context.job.job_id)
        if directory.is_symlink():
            raise ProductBuildError("primary build evidence must use a local job directory")
        previous = tuple(directory.glob(f"{_MANIFEST_PREFIX}*.json"))
        recorded_runs = tuple(
            _uuid_string(recorded.stem.removeprefix(_MANIFEST_PREFIX)) for recorded in previous
        )
        run_id = context.agent_run_id
        path = directory / f"{_MANIFEST_PREFIX}{run_id}.json"
        times_path = _run_times_path(directory, run_id)
        paths = (
            *previous,
            path,
            times_path,
            *(_run_times_path(directory, recorded) for recorded in recorded_runs),
            *(directory / name for name in _PRIMARY_FILES),
        )
        if any(
            entry.is_symlink() or entry.with_suffix(".json.next").is_symlink() for entry in paths
        ):
            raise ProductBuildError("primary build evidence must be local files")
        if previous:
            # A successful run makes the shared fixture evidence immutable. Refuse a
            # replay that would recreate missing or modified verified state. Each
            # earlier manifest is checked against that run's own observation, not
            # this run's timestamps.
            saved = load_payload(directory / _CHECKPOINT).payload
            if saved is None or saved.get("checkpoint_names") != list(BUILD_PHASES):
                raise ProductBuildError("recorded primary build is incomplete")
            for recorded, recorded_run in zip(previous, recorded_runs, strict=True):
                _manifest_bytes(
                    recorded,
                    {
                        **document,
                        "producing_agent_run_id": recorded_run,
                        "files": _fingerprint_files(directory, recorded_run),
                    },
                )

        manifest_exists = path.exists()
        times_exists = times_path.exists()
        if manifest_exists != times_exists:
            raise ProductBuildError("primary run observation is inconsistent with its manifest")
        if manifest_exists:
            started_at, completed_at = _read_run_times(times_path)
        else:
            started_at = _observed_now()
            completed_at = started_at

        directory.mkdir(parents=True, exist_ok=True)
        # The checkpoint is shared, immutable fixture evidence. A retry keeps the
        # previously completed checkpoint time; only this run's observation changes.
        _, built = await build_primary_fixture(self._spec, directory, started_at)
        if (
            built.build_kind != BUILD_KIND_PRIMARY
            or built.checkpoint_names != BUILD_PHASES
            or built.next_phase != BUILD_PHASES_COMPLETE
        ):
            raise ProductBuildError("all six primary build phases must be verified")
        if not manifest_exists:
            completed_at = _observed_now()
            if completed_at < started_at:
                completed_at = started_at
            write_json(
                times_path,
                {
                    "started_at": started_at.isoformat(),
                    "completed_at": completed_at.isoformat(),
                },
            )
        if built.recorded_at > completed_at:
            raise ProductBuildError("recorded primary checkpoint postdates this observed run")

        document["producing_agent_run_id"] = str(run_id)
        document["files"] = _fingerprint_files(directory, run_id)
        if not manifest_exists:
            write_json(path, document)
        data = _manifest_bytes(path, document)
        artifact = ArtifactReference(
            artifact_id=uuid5(run_id, "primary-build-manifest"),
            logical_role="primary_build_manifest",
            media_type="application/json",
            sha256=sha(data),
            byte_size=len(data),
            storage_reference=str(path),
            producing_job_id=context.job.job_id,
            producing_agent_run_id=run_id,
            created_at=completed_at,
            sensitivity="INTERNAL",
            retention_class="simulation",
        )
        build = BuildResult(
            result_id=uuid5(run_id, "primary-build-result"),
            workflow_id=self._spec.workflow_id,
            product_id=self._spec.product_id,
            spec_id=self._spec.spec_id,
            build_version=built.build_version,
            build_kind=BUILD_KIND_PRIMARY,
            artifacts=(artifact,),
            checkpoint_names=built.checkpoint_names,
            provider_object_references={
                "workspace_id": built.workspace_id,
                "page_id": built.page_id,
                "shell_block_id": built.shell_block_id,
            },
            completed_at=completed_at,
        )
        return AgentResult(
            job_id=context.job.job_id,
            agent_run_id=run_id,
            agent_id=self.agent_id,
            agent_definition_version=context.definition.contract_version,
            prompt_reference=context.prompt_reference,
            prompt_sha256=context.prompt_sha256,
            status=AgentRunStatus.SUCCESS,
            output={**_EXECUTION, "build_result": build.model_dump(mode="json")},
            artifacts=(artifact,),
        )
