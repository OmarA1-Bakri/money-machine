"""Run A08 against the exact A07 evidence and A09 PASS verified for its claim."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from money_machine.agents.base import AgentContext, BaseAgent
from money_machine.agents.implementations.notion_product_builder import (
    ProductBuildError,
    require_datetime,
)
from money_machine.agents.implementations.notion_progress import ProviderFailure
from money_machine.agents.implementations.simulated_variant_builder import (
    SimulatedVariantBuild,
    build_simulated_variants,
)
from money_machine.application.build_dispatch import strict_json_equal
from money_machine.assets.fixture_bundle import sha
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, JobStatus, RetryClass
from money_machine.domain.models._base import JsonObject
from money_machine.domain.models.common import ContractError, SuccessContract
from money_machine.domain.models.jobs import AgentResult

if TYPE_CHECKING:
    from pathlib import Path

    from money_machine.application.variant_build_input import VariantBuildInput


class SimulatedVariantBuildAgent(BaseAgent):
    """Build fixture variants for one verified simulation claim at a time."""

    agent_id = "A08"

    def __init__(
        self, *, verified: VariantBuildInput, evidence_root: Path, allowed_mode: str
    ) -> None:
        self._verified = verified
        self._evidence_root = evidence_root
        self._allowed_mode = allowed_mode
        self._variant_build: SimulatedVariantBuild | None = None

    @property
    def variant_build(self) -> SimulatedVariantBuild | None:
        """Keep the latest successful invocation's typed records available in memory."""
        return self._variant_build

    def _bind_job(self, context: AgentContext) -> None:
        job, verified = context.job, self._verified
        if (
            self._allowed_mode != AutonomyMode.SIMULATION
            or job.input.get("mode") != AutonomyMode.SIMULATION
        ):
            raise ProductBuildError("A08 requires simulation authority")
        if (
            context.definition.agent_id != self.agent_id
            or job.owner_agent_id != self.agent_id
            or job.job_type != "VariantBuildJob"
            or job.object_type != "products"
            or job.status != JobStatus.RUNNING
            or not context.lease_owner
            or job.success_contract != SuccessContract(output_model="BuildResult")
            or job.side_effect_class != context.definition.default_side_effect_class
            or job.retry_class != RetryClass.IDEMPOTENT
        ):
            raise ProductBuildError("A08 requires its running VariantBuildJob")
        if (
            context.prompt_reference != "agent://A08/system/v1"
            or context.prompt_reference != context.definition.system_prompt_reference
            or context.prompt_version != 1
            or context.definition.contract_version != 1
            or context.prompt_sha256 != sha(context.prompt_text.encode("utf-8"))
        ):
            raise ProductBuildError("A08 requires its version 1 prompt and definition")
        if (
            type(context.run_id) is not UUID
            or context.run_id in (verified.qa_run_id, verified.build_run_id)
            or job.job_id != verified.variant_job_id
            or job.workflow_id != verified.workflow_id
            or job.object_id != verified.product_id
            or job.idempotency_key != f"VariantBuildJob:{verified.workflow_id}:{verified.qa_job_id}"
        ):
            raise ProductBuildError("A08 run does not match the verified variant claim")
        if len(verified.build.artifacts) != 1:
            raise ProductBuildError("A08 requires one verified A07 manifest")
        (manifest,) = verified.build.artifacts
        if (
            manifest.producing_job_id != verified.build_job_id
            or manifest.producing_agent_run_id != verified.build_run_id
            or (verified.workflow_id, verified.product_id, verified.spec_id)
            != (verified.spec.workflow_id, verified.spec.product_id, verified.spec.spec_id)
            or not strict_json_equal(
                job.input,
                {
                    "mode": AutonomyMode.SIMULATION.value,
                    "agent_run_id": str(verified.qa_run_id),
                    "qa_result_id": str(verified.qa_result_id),
                    "build_result_id": str(verified.build.result_id),
                    "artifact_id": str(manifest.artifact_id),
                    "parent_job_id": str(verified.qa_job_id),
                    "spec_id": str(verified.spec_id),
                    "spec_version": verified.spec.version,
                },
            )
        ):
            raise ProductBuildError("A08 input does not match the pinned A09 PASS and A07 build")

    async def _build(self, context: AgentContext) -> SimulatedVariantBuild:
        self._bind_job(context)
        started_at = require_datetime(context.run_at)
        verified = self._verified
        if not verified.build.completed_at <= started_at:
            raise ProductBuildError("A08 run times must follow primary build completion")
        try:
            return await build_simulated_variants(
                spec=verified.spec,
                build=verified.build,
                snapshot=verified.snapshot,
                checkpoint=verified.checkpoint,
                # The builder expects a native UUID. The job row can carry asyncpg's UUID subclass.
                job_id=verified.variant_job_id,
                run_id=context.run_id,
                started_at=started_at,
                evidence_root=self._evidence_root,
            )
        except (OSError, ProductBuildError, ProviderFailure):
            # Lower-level errors can include fixture data. Keep them out of run logs.
            raise ProductBuildError(
                "A08 could not verify or build the local variant evidence"
            ) from None

    async def execute(self, context: AgentContext) -> AgentResult:
        self._variant_build = None
        output: JsonObject = {
            "execution_mode": AutonomyMode.SIMULATION.value,
            "inference_performed": False,
        }
        variant_build = None
        error = None
        try:
            variant_build = await self._build(context)
        except ProductBuildError as exc:
            error = ContractError(code="VARIANT_BUILD_BLOCKED", message=str(exc))
        if variant_build is not None:
            output["build_result"] = variant_build.build.model_dump(mode="json")
        result = AgentResult(
            job_id=context.job.job_id,
            agent_run_id=context.run_id,
            agent_id=self.agent_id,
            agent_definition_version=context.definition.contract_version,
            prompt_reference=context.prompt_reference,
            prompt_sha256=context.prompt_sha256,
            status=AgentRunStatus.SUCCESS if variant_build is not None else AgentRunStatus.BLOCKED,
            output=output,
            artifacts=variant_build.build.artifacts if variant_build is not None else (),
            error=error,
        )
        self._variant_build = variant_build
        return result
