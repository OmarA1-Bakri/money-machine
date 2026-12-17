"""Run A09 primary QA over immutable evidence supplied by the simulation worker."""

from datetime import UTC, datetime
from uuid import uuid5

from money_machine.agents.base import AgentContext, BaseAgent
from money_machine.agents.implementations.notion_product_builder import (
    ProductBuildError,
    require_datetime,
    require_spec,
)
from money_machine.agents.implementations.simulated_product_qa import (
    MANIFEST_ROLE,
    evaluate_primary_product_qa,
)
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, JobStatus
from money_machine.domain.models._base import JsonObject
from money_machine.domain.models.common import ContractError
from money_machine.domain.models.jobs import AgentResult
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.models.products import BuildResult, ProductQAResult


def _observed_now() -> datetime:
    return datetime.now(UTC)


class SimulatedProductQAAgent(BaseAgent):
    """Evaluate the canonical A09 job using the worker's verified A07 inputs."""

    agent_id = "A09"

    def __init__(
        self,
        *,
        spec: ProductSpec,
        build: BuildResult,
        snapshot: bytes,
        checkpoint: bytes,
        allowed_mode: str,
    ) -> None:
        self._spec = require_spec(spec)
        self._build = build
        self._snapshot = snapshot
        self._checkpoint = checkpoint
        self._allowed_mode = allowed_mode

    def _bind_job(self, context: AgentContext) -> None:
        job = context.job
        if (
            self._allowed_mode != AutonomyMode.SIMULATION
            or job.input.get("mode") != AutonomyMode.SIMULATION
        ):
            raise ProductBuildError("A09 primary QA requires simulation authority")
        if (
            context.definition.agent_id != self.agent_id
            or job.owner_agent_id != self.agent_id
            or job.job_type != "ProductQAJob"
            or job.object_type != "products"
            or job.status != JobStatus.RUNNING
            or job.success_contract.output_model != "ProductQAResult"
        ):
            raise ProductBuildError("A09 primary QA requires its running ProductQAJob")
        build = self._build
        if type(build) is not BuildResult or len(build.artifacts) != 1:
            raise ProductBuildError("A09 primary QA requires one settled build manifest")
        (manifest,) = build.artifacts
        if (
            manifest.logical_role != MANIFEST_ROLE
            or job.job_id == manifest.producing_job_id
            or job.workflow_id != build.workflow_id
            or job.object_id != build.product_id
            or job.input
            != {
                "mode": AutonomyMode.SIMULATION.value,
                "parent_job_id": str(manifest.producing_job_id),
                "agent_run_id": str(manifest.producing_agent_run_id),
                "build_result_id": str(build.result_id),
                "artifact_id": str(manifest.artifact_id),
            }
        ):
            raise ProductBuildError("A09 ProductQAJob does not match the pinned A07 build")

    async def _evaluate(self, context: AgentContext) -> ProductQAResult:
        self._bind_job(context)
        started_at = require_datetime(context.run_at)
        result = await evaluate_primary_product_qa(
            self._spec,
            self._build,
            self._snapshot,
            self._checkpoint,
            result_id=uuid5(context.run_id, "primary-qa-result"),
            recorded_at=started_at,
        )
        completed_at = require_datetime(_observed_now())
        if completed_at < max(started_at, self._build.completed_at):
            raise ProductBuildError("A09 QA completion precedes its run or primary build")
        # Stamp every check with the same observation after the evaluator returns.
        evidence = tuple(
            item.model_copy(update={"observed_at": completed_at}) for item in result.evidence
        )
        checks = tuple(check.model_copy(update={"evidence": evidence}) for check in result.checks)
        return result.model_copy(
            update={"completed_at": completed_at, "evidence": evidence, "checks": checks}
        )

    async def execute(self, context: AgentContext) -> AgentResult:
        output: JsonObject = {
            "execution_mode": AutonomyMode.SIMULATION.value,
            "inference_performed": False,
        }
        qa = None
        error = None
        try:
            qa = await self._evaluate(context)
        except ProductBuildError as exc:
            error = ContractError(code="PRIMARY_QA_BLOCKED", message=str(exc))
        if qa is not None:
            output["qa_result"] = qa.model_dump(mode="json")
        return AgentResult(
            job_id=context.job.job_id,
            agent_run_id=context.run_id,
            agent_id=self.agent_id,
            agent_definition_version=context.definition.contract_version,
            prompt_reference=context.prompt_reference,
            prompt_sha256=context.prompt_sha256,
            status=AgentRunStatus.SUCCESS if qa is not None else AgentRunStatus.BLOCKED,
            output=output,
            evidence=qa.evidence if qa is not None else (),
            error=error,
        )
