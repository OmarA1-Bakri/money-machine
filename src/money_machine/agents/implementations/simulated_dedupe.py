"""Run the deterministic catalogue check on validated simulation inputs."""

from datetime import UTC, datetime
from uuid import uuid4, uuid5

from money_machine.agents.base import AgentContext, BaseAgent
from money_machine.agents.implementations.catalogue_dedupe import DEDUPE_RULE_VERSION
from money_machine.domain.enums import AgentRunStatus, BranchOutcome
from money_machine.domain.events import EventName
from money_machine.domain.models.jobs import AgentResult
from money_machine.domain.models.products import DedupeResult, ProductSpec
from money_machine.domain.services.dedupe import check_dedupe


class SimulatedDedupeAgent(BaseAgent):
    agent_id = "A06"

    def __init__(self, candidate: ProductSpec, catalogue: list[ProductSpec]) -> None:
        self.candidate = candidate
        self.catalogue = catalogue
        self.verdict: DedupeResult | None = None

    async def execute(self, context: AgentContext) -> AgentResult:
        if (
            context.definition.agent_id != self.agent_id
            or context.job.object_id != self.candidate.spec_id
            or context.job.workflow_id != self.candidate.workflow_id
            or not context.lease_owner
        ):
            raise ValueError("invalid simulation dedupe context")
        checked = check_dedupe(self.candidate, self.catalogue, DEDUPE_RULE_VERSION)
        verdict = checked.model_copy(
            update={"result_id": uuid4(), "completed_at": datetime.now(UTC)}
        )
        self.verdict = verdict
        event = (
            EventName.DEDUPE_PASSED
            if verdict.outcome == BranchOutcome.PASS
            else EventName.DEDUPE_FAILED
        )
        return AgentResult(
            job_id=context.job.job_id,
            agent_run_id=context.agent_run_id,
            agent_id=self.agent_id,
            agent_definition_version=context.definition.contract_version,
            prompt_reference=context.prompt_reference,
            prompt_sha256=context.prompt_sha256,
            status=AgentRunStatus.SUCCESS,
            output={
                "result_id": str(verdict.result_id),
                "spec_id": str(verdict.spec_id),
                "outcome": verdict.outcome.value,
                "rule_version": verdict.rule_version,
                "compared_specs": len(verdict.compared_spec_ids),
                "collisions": len(verdict.collisions),
                "collision_reasons": [c.reason for c in verdict.collisions],
            },
            emitted_events=(event,),
            evidence=tuple(
                evidence.model_copy(
                    update={
                        "evidence_id": uuid5(
                            verdict.result_id, f"{collision.other_spec_id}:{collision.reason}:{i}"
                        )
                    }
                )
                for collision in verdict.collisions
                for i, evidence in enumerate(collision.evidence)
            ),
        )
