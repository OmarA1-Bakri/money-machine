"""Successor job creation with workflow boundary enforcement.

Session 03 Wave 4: create successor jobs transactionally with parent results,
enforcing the winner/successor boundary for MULTIPLY decisions.
Session 03 Wave 7: YAML-driven event → successor job type mapping.
"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from re import fullmatch
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

from sqlalchemy import or_, select

from money_machine.application.build_dispatch import (
    BuildDispatchError,
    build_input,
    dedupe_pass_key,
    load_dispatched_build_spec,
    require_matching_event,
    strict_json_equal,
    verify_dedupe_pass,
)
from money_machine.application.build_settlement import (
    BuildSettlementError,
    verify_settled_primary_build,
)
from money_machine.application.primary_qa_dispatch import (
    PrimaryQADispatchError,
    verify_primary_qa_pass,
)
from money_machine.domain.enums import AutonomyMode, DecisionType, JobStatus, ProductLifecycleState
from money_machine.domain.events import EventName
from money_machine.domain.models.portfolio import PortfolioDecision
from money_machine.orchestration.transition_guard import require_successor_spawn
from money_machine.orchestration.variant_successor import (
    VariantSuccessorError,
    completion_payload,
    validate_publish_input,
    variant_publish_input,
    variant_publish_key,
    variants_completed_key,
)

if TYPE_CHECKING:
    from money_machine.application.simulated_delivery_package import SimulatedDeliveryPackage
    from money_machine.config.settings import WorkflowJobDefinition, WorkflowsConfig
    from money_machine.domain.models.product_spec import ProductSpec
    from money_machine.persistence.tables import Job
    from money_machine.persistence.unit_of_work import UnitOfWork


@lru_cache(maxsize=1)
def load_workflows_config() -> tuple[dict[str, list[str]], WorkflowsConfig]:
    """Load WorkflowsConfig once and return both event map and full config.

    This is the SINGLE source of truth for YAML loading (should-fix B-2).
    Returns (event_successor_map, workflows_config) tuple.
    Both are cached together to ensure consistency.
    """
    from money_machine.config.loader import ConfigLoadError, load_yaml_model
    from money_machine.config.settings import WorkflowsConfig

    # Navigate from src/money_machine/orchestration/ up to repo root, then to config/
    config_path = Path(__file__).parent.parent.parent.parent / "config" / "workflows.yaml"

    if not config_path.exists():
        raise FileNotFoundError(
            f"Workflow configuration not found at {config_path}. Cannot determine event successors."
        )

    try:
        workflows_config = load_yaml_model(config_path, WorkflowsConfig)
    except ConfigLoadError as e:
        raise ValueError(f"Failed to load workflow configuration: {e}") from e

    return workflows_config.event_successor_map, workflows_config


@lru_cache(maxsize=1)
def load_event_successor_map() -> dict[str, list[str]]:
    """Load the event → successor job types map from workflows.yaml.

    Uses load_workflows_config as the single source of truth - no dual YAML loading.
    Returns a dict mapping event names to lists of successor job types.
    Cached for performance (config rarely changes during runtime).
    Fails closed: missing file or invalid structure raises an exception.
    """
    event_map, _config = load_workflows_config()
    return event_map


def _job_definition(job_type: str) -> WorkflowJobDefinition:
    _, config = load_workflows_config()
    for workflow in config.workflows:
        for job in workflow.jobs:
            if job.job_type == job_type:
                return job
    raise ValueError(f"Job type '{job_type}' not found in workflow configuration")


class SuccessorFactory:
    """Create successor jobs in response to workflow events."""

    def __init__(self, uow: UnitOfWork) -> None:
        self.uow = uow

    async def dispatch_simulated_publication(
        self,
        *,
        run_id: UUID,
        package: SimulatedDeliveryPackage,
        evidence_root: Path,
        preflight_at: datetime,
    ) -> UUID:
        """Stage only the exact, verified simulation preflight's publication successor."""
        from money_machine.application.simulated_delivery_package import admit_simulated_preflight
        from money_machine.application.simulated_publication import bind_fixture_draft
        from money_machine.domain.services.publication_attribution import (
            PUBLICATION_IDEMPOTENCY_PREFIX,
            PUBLICATION_JOB_TYPE,
        )
        from money_machine.persistence.tables import IdempotencyRecord, Job, JobDependency

        definition = _job_definition(PUBLICATION_JOB_TYPE)
        if (
            load_event_successor_map().get(EventName.PREFLIGHT_PASSED) != [PUBLICATION_JOB_TYPE]
            or definition.owner_agent_id != "A13"
            or definition.side_effect_class != "EXTERNAL_WRITE"
            or definition.retry_class != "RECONCILE_FIRST"
            or "simulation" not in definition.allowed_modes
        ):
            raise ValueError("invalid simulation publication route")
        session = self.uow.session
        async with session.begin_nested():
            verdict = await admit_simulated_preflight(
                session,
                package=package,
                evidence_root=evidence_root,
                completed_at=preflight_at,
                verify_only=True,
            )
            parent = await session.get_one(Job, verdict.job_id)
            job_id = self._derive_successor_job_id(
                workflow_id=parent.workflow_id,
                parent_job_id=parent.id,
                job_type=PUBLICATION_JOB_TYPE,
            )
            key = f"{PUBLICATION_IDEMPOTENCY_PREFIX}:{parent.object_id}"
            if (
                await session.scalar(
                    select(Job.id).where(
                        or_(
                            Job.id == job_id,
                            Job.idempotency_key == key,
                            (Job.job_type == PUBLICATION_JOB_TYPE)
                            & (Job.object_id == parent.object_id),
                        )
                    )
                )
                is not None
                or await session.scalar(
                    select(IdempotencyRecord.id).where(IdempotencyRecord.idempotency_key == key)
                )
                is not None
            ):
                raise ValueError("publication successor already exists")
            provider_listing_id = await bind_fixture_draft(
                session, run_id=run_id, parent=parent, evidence_root=evidence_root
            )
            session.add(
                Job(
                    id=job_id,
                    workflow_id=parent.workflow_id,
                    job_type=PUBLICATION_JOB_TYPE,
                    object_type="listing_versions",
                    object_id=parent.object_id,
                    owner_agent_id=definition.owner_agent_id,
                    status="PENDING",
                    input={
                        "parent_job_id": str(parent.id),
                        "listing_version_id": str(parent.object_id),
                        "provider_listing_id": provider_listing_id,
                        "package_sha256": package.package_sha256,
                        "run_id": str(run_id),
                    },
                    success_contract={"output_model": definition.output_contracts[0]},
                    scheduled_at=preflight_at,
                    attempt=0,
                    max_attempts=3,
                    idempotency_key=key,
                    side_effect_class=definition.side_effect_class,
                    retry_class=definition.retry_class,
                    allowed_mode="simulation",
                    version=1,
                )
            )
            await session.flush()
            session.add(
                JobDependency(job_id=job_id, depends_on_job_id=parent.id, satisfied_at=preflight_at)
            )
            await session.flush()
            return job_id

    async def dispatch_dedupe_pass(
        self,
        *,
        workflow_id: UUID | None,
        parent_job_id: UUID | None,
        aggregate_id: UUID,
        aggregate_type: str,
        payload: dict[str, object],
        occurred_at: datetime,
    ) -> tuple[UUID, ...]:
        """Validate and record an A06 completion and its build in the caller's transaction."""
        from money_machine.persistence.tables import Job, JobDependency

        if (
            workflow_id is None
            or parent_job_id is None
            or aggregate_type != "Job"
            or aggregate_id != parent_job_id
        ):
            raise BuildDispatchError("dedupe event requires its A06 job aggregate and workflow")
        build_type = "ProductBuildJob"
        mode = AutonomyMode.SIMULATION.value
        output_contract = "BuildResult"
        definition = _job_definition(build_type)
        if (
            load_event_successor_map().get(EventName.DEDUPE_PASSED) != [build_type]
            or definition.owner_agent_id != "A07"
            or mode not in definition.allowed_modes
            or output_contract not in definition.output_contracts
        ):
            raise BuildDispatchError("workflow configuration does not admit the simulation build")

        session = self.uow.session
        spec, result_id = await verify_dedupe_pass(
            session,
            workflow_id=workflow_id,
            parent_job_id=parent_job_id,
            payload=payload,
            lock=True,
        )
        key = dedupe_pass_key(workflow_id, parent_job_id)
        event = await self.uow.events.by_dedupe_key(key)
        if event is not None:
            require_matching_event(
                event, workflow_id=workflow_id, parent_job_id=parent_job_id, key=key
            )
            if not strict_json_equal(event.payload, payload):
                raise BuildDispatchError("dedupe replay conflicts with the persisted event payload")

        # One build per spec version. Detect legacy rows for this parent as well.
        job_id = self._derive_job_id(workflow_id, spec.spec_id, build_type)
        idempotency_key = f"{build_type}:{workflow_id}:{spec.spec_id}"
        job_input = build_input(spec, parent_job_id=parent_job_id, result_id=result_id)
        existing = (
            await session.scalars(
                select(Job)
                .where(
                    or_(
                        Job.id == job_id,
                        Job.idempotency_key == idempotency_key,
                        (Job.job_type == build_type)
                        & (Job.workflow_id == workflow_id)
                        & or_(
                            Job.input["parent_job_id"].astext == str(parent_job_id),
                            Job.input["spec_id"].astext == str(spec.spec_id),
                        ),
                    )
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        if existing:
            if (
                len(existing) != 1
                or event is None
                or existing[0].id != job_id
                or existing[0].idempotency_key != idempotency_key
                or not strict_json_equal(existing[0].input, job_input)
            ):
                raise BuildDispatchError("dedupe delivery conflicts with an existing build job")
            await load_dispatched_build_spec(session, existing[0])
            return ()

        if event is not None:
            occurred_at = event.occurred_at
        async with session.begin_nested():
            if event is None:
                await self.uow.events.append(
                    event_name=EventName.DEDUPE_PASSED,
                    aggregate_type=aggregate_type,
                    aggregate_id=aggregate_id,
                    workflow_id=workflow_id,
                    job_id=parent_job_id,
                    payload=payload,
                    dedupe_key=key,
                    occurred_at=occurred_at,
                )
            session.add(
                Job(
                    id=job_id,
                    workflow_id=workflow_id,
                    job_type=build_type,
                    object_type="products",
                    object_id=spec.product_id,
                    owner_agent_id=definition.owner_agent_id,
                    status="PENDING",
                    input=job_input,
                    success_contract={"output_model": output_contract},
                    scheduled_at=occurred_at,
                    idempotency_key=idempotency_key,
                    side_effect_class=definition.side_effect_class,
                    retry_class=definition.retry_class,
                    allowed_mode=mode,
                )
            )
            await session.flush()
            session.add(
                JobDependency(
                    job_id=job_id, depends_on_job_id=parent_job_id, satisfied_at=occurred_at
                )
            )
            await session.flush()
        return (job_id,)

    async def dispatch_build_completion(
        self,
        *,
        workflow_id: UUID | None,
        parent_job_id: UUID | None,
        aggregate_id: UUID,
        aggregate_type: str,
        payload: dict[str, object],
        occurred_at: datetime,
    ) -> tuple[UUID, ...]:
        """Dispatch a validated, run-linked simulation build to exactly one QA job."""
        from money_machine.persistence.tables import Job, JobDependency

        if (
            workflow_id is None
            or parent_job_id is None
            or aggregate_type != "Job"
            or aggregate_id != parent_job_id
        ):
            raise BuildSettlementError("BUILD_COMPLETED requires its build job aggregate")
        qa_type = "ProductQAJob"
        mode = AutonomyMode.SIMULATION.value
        output_contract = "ProductQAResult"
        definition = _job_definition(qa_type)
        if (
            load_event_successor_map().get(EventName.BUILD_COMPLETED) != [qa_type]
            or definition.owner_agent_id != "A09"
            or mode not in definition.allowed_modes
            or output_contract not in definition.output_contracts
        ):
            raise BuildSettlementError("workflow configuration does not admit simulation QA")

        session = self.uow.session
        parent = await session.get(Job, parent_job_id, populate_existing=True, with_for_update=True)
        if parent is None or parent.workflow_id != workflow_id:
            raise BuildSettlementError("BUILD_COMPLETED requires the build job in its workflow")
        build = await verify_settled_primary_build(
            session, job=parent, payload=payload, event_occurred_at=occurred_at
        )
        (manifest,) = build.artifacts
        key = f"{EventName.BUILD_COMPLETED}:{parent.id}:{workflow_id}:{parent.id}"
        event = await self.uow.events.by_dedupe_key(key)
        job_input = {"parent_job_id": str(parent.id), **payload}
        qa_id = self._derive_successor_job_id(
            workflow_id=workflow_id, parent_job_id=parent.id, job_type=qa_type
        )
        idempotency_key = f"{qa_type}:{workflow_id}:{parent.id}"
        existing = (
            await session.scalars(
                select(Job)
                .where(
                    or_(
                        Job.id == qa_id,
                        Job.idempotency_key == idempotency_key,
                        (Job.job_type == qa_type)
                        & (Job.input["parent_job_id"].astext == str(parent.id)),
                    )
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        # The JSON aliases above miss a QA row that records no parent in its input and is
        # linked to this build only by a durable dependency. Count every dependency-linked
        # ProductQAJob, satisfied or not, so an alias cannot hide beside the canonical row.
        dependent = (
            await session.scalars(
                select(Job)
                .join(JobDependency, JobDependency.job_id == Job.id)
                .where(
                    JobDependency.depends_on_job_id == parent.id,
                    Job.job_type == qa_type,
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        if event is not None or existing:
            if (
                event is None
                or event.event_name != EventName.BUILD_COMPLETED
                or event.workflow_id != workflow_id
                or event.aggregate_type != aggregate_type
                or event.aggregate_id != aggregate_id
                or event.job_id != parent.id
                or event.agent_run_id != manifest.producing_agent_run_id
                or event.payload != payload
                or len(existing) != 1
            ):
                raise BuildSettlementError("build replay conflicts with the stored event or QA job")
            (qa,) = existing
            dependencies = (
                await session.scalars(
                    select(JobDependency)
                    .where(JobDependency.job_id == qa.id)
                    .execution_options(populate_existing=True)
                )
            ).all()
            if (
                qa.id != qa_id
                or qa.idempotency_key != idempotency_key
                or qa.workflow_id != workflow_id
                or qa.job_type != qa_type
                or qa.object_type != "products"
                or qa.object_id != build.product_id
                or qa.owner_agent_id != definition.owner_agent_id
                or qa.allowed_mode != mode
                or qa.input != job_input
                or qa.success_contract != {"output_model": output_contract}
                or len(dependencies) != 1
                or dependencies[0].depends_on_job_id != parent.id
                or dependencies[0].satisfied_at != event.occurred_at
                or len(dependent) != 1
                or dependent[0].id != qa.id
            ):
                raise BuildSettlementError("build replay conflicts with the stored QA lineage")
            return ()
        if dependent:
            raise BuildSettlementError("build completion conflicts with a durable dependent QA job")

        async with session.begin_nested():
            await self.uow.events.append(
                event_name=EventName.BUILD_COMPLETED,
                aggregate_type=aggregate_type,
                aggregate_id=aggregate_id,
                workflow_id=workflow_id,
                job_id=parent.id,
                agent_run_id=manifest.producing_agent_run_id,
                payload=payload,
                dedupe_key=key,
                occurred_at=occurred_at,
            )
            session.add(
                Job(
                    id=qa_id,
                    workflow_id=workflow_id,
                    job_type=qa_type,
                    object_type="products",
                    object_id=build.product_id,
                    owner_agent_id=definition.owner_agent_id,
                    status="PENDING",
                    input=job_input,
                    success_contract={"output_model": output_contract},
                    scheduled_at=occurred_at,
                    idempotency_key=idempotency_key,
                    side_effect_class=definition.side_effect_class,
                    retry_class=definition.retry_class,
                    allowed_mode=mode,
                )
            )
            await session.flush()
            session.add(
                JobDependency(job_id=qa_id, depends_on_job_id=parent.id, satisfied_at=occurred_at)
            )
            await session.flush()
        return (qa_id,)

    async def dispatch_fixture_qa(
        self,
        *,
        parent_job_id: UUID,
        spec: ProductSpec,
        checkpoint_path: Path,
        occurred_at: datetime,
    ) -> Job:
        """Route a prebuilt fixture checkpoint through the configured QA successor."""
        from money_machine.agents.implementations.notion_product_builder import (
            ProductBuildError,
            require_same_spec,
        )
        from money_machine.agents.implementations.notion_variants import (
            PHASE_QA,
            load_variant_checkpoint,
        )
        from money_machine.application.build_spec import load_build_spec
        from money_machine.application.fixture_run import fixture_run_namespace
        from money_machine.persistence.tables import Job, Product, Shop, WorkflowRun

        session = self.uow.session
        simulation = AutonomyMode.SIMULATION.value
        build_type = "ProductBuildJob"
        parent = await session.get(Job, parent_job_id, populate_existing=True, with_for_update=True)
        if (
            parent is None
            or parent.job_type != build_type
            or parent.owner_agent_id != "A07"
            or parent.allowed_mode != simulation
            or parent.status not in {"RUNNING", "SUCCEEDED"}
            or parent.lease_owner is not None
            or parent.lease_expires_at is not None
            or parent.object_type != "products"
            or parent.object_id != spec.product_id
            or parent.workflow_id != spec.workflow_id
            or parent.success_contract != {"output_model": "FixtureLibraryOutput"}
        ):
            raise ProductBuildError("fixture QA requires its simulation build job")
        run_id = parent.input.get("run_id")
        if (
            not isinstance(run_id, str)
            or fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", run_id) is None
            or parent.input != {"mode": "fixture", "run_id": run_id}
            or parent.idempotency_key != f"fixture:{run_id}:{build_type}"
        ):
            raise ProductBuildError("fixture QA build input does not identify a fixture run")
        namespace = fixture_run_namespace(run_id)
        if (parent.id, spec.workflow_id, spec.product_id, spec.spec_id) != (
            uuid5(namespace, build_type),
            uuid5(namespace, "workflow"),
            uuid5(namespace, "product"),
            uuid5(namespace, "spec"),
        ):
            raise ProductBuildError("fixture QA build identity disagrees with the fixture run")

        workflow = await session.get(WorkflowRun, spec.workflow_id, populate_existing=True)
        product = await session.get(Product, spec.product_id, populate_existing=True)
        if (
            workflow is None
            or workflow.workflow_type != "fixture_recovery"
            or product is None
            or product.workflow_id != workflow.id
            or product.shop_id != workflow.shop_id
        ):
            raise ProductBuildError("fixture QA product and workflow disagree")
        shop = await session.get(Shop, workflow.shop_id, populate_existing=True)
        if shop is None or shop.name != f"fixture:{run_id}":
            raise ProductBuildError("fixture QA workflow does not belong to the fixture shop")
        persisted_spec = await load_build_spec(
            session,
            spec_id=spec.spec_id,
            product_id=spec.product_id,
            workflow_id=spec.workflow_id,
            version=spec.version,
        )
        if persisted_spec != spec:
            raise ProductBuildError("fixture QA spec disagrees with the persisted build spec")
        checkpoint, _ = load_variant_checkpoint(checkpoint_path)
        require_same_spec(checkpoint, persisted_spec)
        if not checkpoint.variants or checkpoint.next_phase != PHASE_QA:
            raise ProductBuildError("fixture QA requires the variants checkpoint")

        event_name = EventName.BUILD_COMPLETED
        qa_type = "ProductQAJob"
        definition = _job_definition(qa_type)
        if (
            load_event_successor_map().get(event_name) != [qa_type]
            or definition.owner_agent_id != "A09"
            or definition.allowed_modes[:1] != (simulation,)
        ):
            raise ProductBuildError("workflow configuration does not admit fixture QA")

        key = f"fixture-qa:{event_name}:{parent.id}"
        payload: dict[str, object] = {
            "mode": "fixture",
            "run_id": run_id,
            "spec_id": str(spec.spec_id),
        }
        output_model = (
            definition.output_contracts[0] if definition.output_contracts else "AgentResult"
        )
        qa_input = {"parent_job_id": str(parent.id), **payload}
        qa_id = self._derive_successor_job_id(
            workflow_id=workflow.id, parent_job_id=parent.id, job_type=qa_type
        )
        qa_key = f"{qa_type}:{workflow.id}:{parent.id}"
        event = await self.uow.events.by_dedupe_key(key)
        existing = (
            await session.scalars(
                select(Job)
                .where(
                    or_(
                        Job.id == qa_id,
                        Job.idempotency_key == qa_key,
                        (Job.job_type == qa_type)
                        & (Job.input["parent_job_id"].astext == str(parent.id)),
                    )
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        if event is not None or existing:
            if (
                event is None
                or event.event_name != event_name
                or event.workflow_id != workflow.id
                or event.aggregate_type != "products"
                or event.aggregate_id != product.id
                or event.job_id != parent.id
                or event.agent_run_id is not None
                or event.payload != payload
                or len(existing) != 1
            ):
                raise ProductBuildError("fixture QA replay conflicts with the stored handoff")
            (qa,) = existing
            if (
                qa.id != qa_id
                or qa.idempotency_key != qa_key
                or qa.workflow_id != workflow.id
                or qa.job_type != qa_type
                or qa.object_type != "products"
                or qa.object_id != product.id
                or qa.owner_agent_id != definition.owner_agent_id
                or qa.allowed_mode != simulation
                or qa.success_contract != {"output_model": output_model}
                or qa.input != qa_input
            ):
                raise ProductBuildError("fixture QA replay conflicts with the stored QA job")
            return qa

        async with session.begin_nested():
            await self.uow.events.append(
                event_name=event_name,
                aggregate_type="products",
                aggregate_id=product.id,
                workflow_id=workflow.id,
                job_id=parent.id,
                payload=payload,
                dedupe_key=key,
                occurred_at=occurred_at,
            )
            await self._create_successor_job(
                workflow_id=workflow.id,
                parent_job_id=parent.id,
                aggregate_id=product.id,
                job_type=qa_type,
                occurred_at=occurred_at,
            )
            qa = await session.get(Job, qa_id)
            assert qa is not None
            qa.object_id = product.id
            qa.input = qa_input
            await session.flush()
        return qa

    async def dispatch_qa_verdict(
        self,
        *,
        event_name: EventName,
        workflow_id: UUID | None,
        parent_job_id: UUID | None,
        aggregate_id: UUID,
        aggregate_type: str,
        payload: dict[str, object],
        occurred_at: datetime,
    ) -> tuple[UUID, ...]:
        """Route canonical A09 PASS and the isolated fixture verdicts."""
        from money_machine.persistence.tables import Job

        if (
            event_name not in {EventName.BUILD_QA_PASSED, EventName.BUILD_QA_FAILED}
            or workflow_id is None
            or parent_job_id is None
        ):
            raise PrimaryQADispatchError("QA verdict requires its parent job and workflow")
        session = self.uow.session
        parent = await session.get(Job, parent_job_id, populate_existing=True, with_for_update=True)
        qa_type = "ProductQAJob"
        qa_def = _job_definition(qa_type)
        mode = AutonomyMode.SIMULATION.value
        if (
            parent is None
            or parent.workflow_id != workflow_id
            or parent.job_type != qa_type
            or parent.owner_agent_id != "A09"
            or parent.status != JobStatus.SUCCEEDED
            or parent.lease_owner is not None
            or parent.lease_expires_at is not None
            or parent.object_type != "products"
            or parent.allowed_mode != mode
            or parent.side_effect_class != qa_def.side_effect_class
            or parent.retry_class != qa_def.retry_class
        ):
            raise PrimaryQADispatchError(
                "QA verdict requires a successful released simulation A09 job"
            )
        if aggregate_type == "products":
            if payload:
                raise PrimaryQADispatchError("Fixture QA verdict requires an empty payload")
            return await self._dispatch_fixture_qa_verdict(
                parent, event_name, occurred_at, product_id=aggregate_id
            )
        if (
            event_name is not EventName.BUILD_QA_PASSED
            or aggregate_type != "Job"
            or aggregate_id != parent.id
        ):
            raise PrimaryQADispatchError("Primary QA dispatch requires PASS on its Job aggregate")

        variant_type = "VariantBuildJob"
        definition = _job_definition(variant_type)
        if (
            load_event_successor_map().get(event_name) != [variant_type]
            or event_name not in qa_def.admitted_events
            or qa_def.owner_agent_id != "A09"
            or mode not in qa_def.allowed_modes
            or "ProductQAResult" not in qa_def.output_contracts
            or variant_type not in qa_def.successor_job_types
            or definition.owner_agent_id != "A08"
            or mode not in definition.allowed_modes
            or "BuildResult" not in definition.output_contracts
        ):
            raise PrimaryQADispatchError(
                "Workflow configuration does not admit simulation variants"
            )
        parent_input = parent.input.get("parent_job_id")
        if not isinstance(parent_input, str):
            raise PrimaryQADispatchError("QA job lacks the canonical A07 build pin")
        try:
            build_id = UUID(parent_input)
        except ValueError:
            raise PrimaryQADispatchError("QA job lacks the canonical A07 build pin") from None
        if (
            parent.id
            != self._derive_successor_job_id(
                workflow_id=workflow_id, parent_job_id=build_id, job_type=qa_type
            )
            or parent.idempotency_key != f"{qa_type}:{workflow_id}:{build_id}"
            or parent.success_contract != {"output_model": "ProductQAResult"}
        ):
            raise PrimaryQADispatchError("QA verdict requires the canonical A09 job identity")
        spec, run_id, qa_result_id = await verify_primary_qa_pass(
            session, job=parent, payload=payload, occurred_at=occurred_at
        )
        variant = Job(
            id=self._derive_successor_job_id(
                workflow_id=workflow_id, parent_job_id=parent.id, job_type=variant_type
            ),
            workflow_id=workflow_id,
            job_type=variant_type,
            object_type="products",
            object_id=spec.product_id,
            owner_agent_id=definition.owner_agent_id,
            status="PENDING",
            input={
                **payload,
                "parent_job_id": str(parent.id),
                "spec_id": str(spec.spec_id),
                "spec_version": spec.version,
            },
            success_contract={"output_model": "BuildResult"},
            scheduled_at=occurred_at,
            idempotency_key=f"{variant_type}:{workflow_id}:{parent.id}",
            side_effect_class=definition.side_effect_class,
            retry_class=definition.retry_class,
            allowed_mode=mode,
        )
        return await self._persist_primary_variant(variant, parent, run_id, qa_result_id, payload)

    async def _persist_primary_variant(
        self,
        variant: Job,
        parent: Job,
        run_id: UUID,
        qa_result_id: UUID,
        payload: dict[str, object],
    ) -> tuple[UUID, ...]:
        from money_machine.persistence.tables import Event, Job, JobDependency

        session = self.uow.session
        event_name = EventName.BUILD_QA_PASSED
        key = f"{event_name}:{parent.id}:{parent.workflow_id}:{parent.id}"
        occurred_at = variant.scheduled_at
        events = (
            await session.scalars(
                select(Event)
                .where(
                    or_(
                        Event.dedupe_key == key,
                        Event.event_name.in_((event_name, EventName.BUILD_QA_FAILED))
                        & or_(
                            Event.job_id == parent.id,
                            (Event.aggregate_type == "Job") & (Event.aggregate_id == parent.id),
                            Event.agent_run_id == run_id,
                        ),
                    )
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        existing = (
            await session.scalars(
                select(Job)
                .where(
                    or_(
                        Job.id == variant.id,
                        Job.idempotency_key == variant.idempotency_key,
                        (Job.job_type == variant.job_type)
                        & or_(
                            Job.input["parent_job_id"].astext == str(parent.id),
                            Job.input["qa_result_id"].astext == str(qa_result_id),
                            Job.input["agent_run_id"].astext == str(run_id),
                        ),
                    )
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        # The JSON aliases above miss a VariantBuildJob that records no parent in its
        # input and is linked to this A09 job only by a durable dependency. Count every
        # dependency-linked variant, satisfied or not, so an alias cannot coexist with
        # the single canonical successor.
        dependent = (
            await session.scalars(
                select(Job)
                .join(JobDependency, JobDependency.job_id == Job.id)
                .where(
                    JobDependency.depends_on_job_id == parent.id,
                    Job.job_type == variant.job_type,
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        if events or existing:
            if len(events) != 1 or len(existing) != 1:
                raise PrimaryQADispatchError("QA PASS replay has conflicting or partial lineage")
            (event,), (saved,) = events, existing
            dependencies = (
                await session.scalars(
                    select(JobDependency)
                    .where(JobDependency.job_id == saved.id)
                    .execution_options(populate_existing=True)
                )
            ).all()
            if (
                event.event_name != event_name
                or event.dedupe_key != key
                or event.aggregate_type != "Job"
                or event.aggregate_id != parent.id
                or event.job_id != parent.id
                or event.workflow_id != parent.workflow_id
                or event.agent_run_id != run_id
                or event.occurred_at != occurred_at
                or event.payload != payload
                or any(
                    getattr(saved, field) != getattr(variant, field)
                    for field in (
                        "id",
                        "workflow_id",
                        "idempotency_key",
                        "job_type",
                        "object_type",
                        "object_id",
                        "owner_agent_id",
                        "allowed_mode",
                        "success_contract",
                        "side_effect_class",
                        "retry_class",
                        "scheduled_at",
                    )
                )
                or not strict_json_equal(saved.input, variant.input)
                or len(dependencies) != 1
                or dependencies[0].depends_on_job_id != parent.id
                or dependencies[0].satisfied_at != occurred_at
                or len(dependent) != 1
                or dependent[0].id != saved.id
            ):
                raise PrimaryQADispatchError(
                    "QA PASS replay conflicts with the stored variant lineage"
                )
            return ()
        if dependent:
            raise PrimaryQADispatchError("QA PASS conflicts with a durable dependent successor")
        async with session.begin_nested():
            await self.uow.events.append(
                event_name=event_name,
                aggregate_type="Job",
                aggregate_id=parent.id,
                workflow_id=parent.workflow_id,
                job_id=parent.id,
                agent_run_id=run_id,
                payload=payload,
                dedupe_key=key,
                occurred_at=occurred_at,
            )
            session.add(variant)
            await session.flush()
            session.add(
                JobDependency(
                    job_id=variant.id, depends_on_job_id=parent.id, satisfied_at=occurred_at
                )
            )
            await session.flush()
        return (variant.id,)

    async def _dispatch_fixture_qa_verdict(
        self, parent: Job, event_name: EventName, occurred_at: datetime, *, product_id: UUID
    ) -> tuple[UUID, ...]:
        from money_machine.application.fixture_run import fixture_run_namespace
        from money_machine.persistence.tables import AgentRun, Product, Shop, WorkflowRun

        session = self.uow.session
        workflow_id = parent.workflow_id
        workflow = await session.get(WorkflowRun, workflow_id, populate_existing=True)
        product = await session.get(Product, product_id, populate_existing=True)
        if (
            workflow is None
            or workflow.workflow_type != "fixture_recovery"
            or product is None
            or product.workflow_id != workflow_id
            or product.shop_id != workflow.shop_id
            or parent.success_contract != {"output_model": "AgentResult"}
        ):
            raise PrimaryQADispatchError(
                "Product aggregate requires an isolated fixture QA verdict"
            )
        shop = await session.get(Shop, workflow.shop_id, populate_existing=True)
        if shop is None or not shop.name.startswith("fixture:"):
            raise PrimaryQADispatchError("Fixture QA requires its fixture shop")
        run_id = shop.name.removeprefix("fixture:")
        if fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", run_id) is None:
            raise PrimaryQADispatchError("Fixture QA requires a valid fixture run")
        namespace = fixture_run_namespace(run_id)
        if workflow_id != uuid5(namespace, "workflow") or product_id != uuid5(namespace, "product"):
            raise PrimaryQADispatchError("Fixture QA requires the deterministic fixture identity")
        build_id = uuid5(namespace, "ProductBuildJob")
        first_qa_id = self._derive_successor_job_id(
            workflow_id=workflow_id, parent_job_id=build_id, job_type="ProductQAJob"
        )
        repair_id = self._derive_successor_job_id(
            workflow_id=workflow_id, parent_job_id=first_qa_id, job_type="BuildRepairJob"
        )
        retest_id = self._derive_successor_job_id(
            workflow_id=workflow_id, parent_job_id=repair_id, job_type="ProductQAJob"
        )
        handoff = await self.uow.events.by_dedupe_key(f"fixture-qa:BUILD_COMPLETED:{build_id}")
        fixture_input = {
            "mode": "fixture",
            "run_id": run_id,
            "spec_id": str(uuid5(namespace, "spec")),
        }
        if (
            handoff is None
            or handoff.event_name != EventName.BUILD_COMPLETED
            or handoff.workflow_id != workflow_id
            or handoff.aggregate_type != "products"
            or handoff.aggregate_id != product_id
            or handoff.job_id != build_id
            or handoff.agent_run_id is not None
            or handoff.payload != fixture_input
        ):
            raise PrimaryQADispatchError("Fixture QA requires its recorded fixture build handoff")
        if parent.id == first_qa_id and parent.object_id == product_id:
            source_id = build_id
            expected_input = {**fixture_input, "parent_job_id": str(build_id)}
        elif (
            parent.id == retest_id
            and event_name is EventName.BUILD_QA_PASSED
            and parent.object_id in {workflow_id, product_id}
        ):
            # The generic fixture retest was historically created with a workflow object ID.
            source_id = repair_id
            expected_input = {"parent_job_id": str(repair_id)}
            repair = await self.uow.events.by_dedupe_key(
                f"REPAIR_APPLIED:{product_id}:{workflow_id}:{repair_id}"
            )
            if (
                repair is None
                or repair.event_name != EventName.REPAIR_APPLIED
                or repair.workflow_id != workflow_id
                or repair.job_id != repair_id
                or repair.aggregate_type != "products"
                or repair.aggregate_id != product_id
                or repair.payload
            ):
                raise PrimaryQADispatchError("Fixture QA retest requires the recorded repair")
        else:
            raise PrimaryQADispatchError(
                "Fixture QA verdict does not belong to its build or retest"
            )
        if (
            parent.idempotency_key != f"ProductQAJob:{workflow_id}:{source_id}"
            or parent.input != expected_input
        ):
            raise PrimaryQADispatchError("Fixture QA job disagrees with its handoff")
        runs = (
            await session.scalars(
                select(AgentRun)
                .where(
                    AgentRun.job_id == parent.id,
                    AgentRun.agent_id == "A09",
                    AgentRun.status == "SUCCESS",
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        verdict = "PASS" if event_name is EventName.BUILD_QA_PASSED else "FAIL_REPAIRABLE"
        if (
            len(runs) != 1
            or runs[0].completed_at is None
            or not strict_json_equal(
                runs[0].output,
                {
                    "verdict": verdict,
                    "execution_kind": "deterministic_fixture_library",
                    "prompt_used": False,
                },
            )
        ):
            raise PrimaryQADispatchError("Fixture QA verdict requires the observed fixture result")
        job_type = "VariantBuildJob" if verdict == "PASS" else "BuildRepairJob"
        if (
            load_event_successor_map().get(event_name) != [job_type]
            or _job_definition(job_type).allowed_modes[0] != AutonomyMode.SIMULATION
        ):
            raise PrimaryQADispatchError(
                "Workflow configuration does not admit this fixture successor"
            )
        key = f"{event_name}:{product_id}:{workflow_id}:{parent.id}"
        existing = await self.uow.events.by_dedupe_key(key)
        if existing is not None:
            if (
                existing.event_name != event_name
                or existing.workflow_id != workflow_id
                or existing.job_id != parent.id
                or existing.agent_run_id is not None
                or existing.aggregate_type != "products"
                or existing.aggregate_id != product_id
                or existing.payload
            ):
                raise PrimaryQADispatchError(
                    "Fixture QA replay disagrees with the recorded verdict"
                )
            return ()
        async with session.begin_nested():
            await self.uow.events.append(
                event_name=event_name,
                aggregate_type="products",
                aggregate_id=product_id,
                workflow_id=workflow_id,
                job_id=parent.id,
                occurred_at=occurred_at,
                dedupe_key=key,
            )
            job_id = await self._create_successor_job(
                workflow_id=workflow_id,
                parent_job_id=parent.id,
                aggregate_id=product_id,
                job_type=job_type,
                occurred_at=occurred_at,
            )
        return (job_id,)

    async def dispatch_variants_completed(
        self,
        *,
        workflow_id: UUID | None,
        parent_job_id: UUID | None,
        aggregate_id: UUID,
        aggregate_type: str,
        payload: dict[str, object],
        occurred_at: datetime,
        evidence_root: Path | None,
    ) -> tuple[UUID, ...]:
        """Validate and stage one product-bound simulation ``VariantPublishJob``.

        The candidate is a released A08 job whose run, build, manifest and spec are
        re-read from their original evidence on every dispatch. Nothing is written
        until the exact event, one PENDING successor and one satisfied dependency
        have all been proven absent. An existing exact graph is replayed without
        resetting a state the scheduler or worker has since promoted.
        """
        from money_machine.application.variant_build_dispatch import (
            VariantBuildDispatchError,
            verify_variant_build_completion,
        )
        from money_machine.persistence.tables import (
            Event,
            Job,
            JobDependency,
            Product,
            WorkflowRun,
        )

        if (
            workflow_id is None
            or parent_job_id is None
            or aggregate_type != "Job"
            or aggregate_id != parent_job_id
            or evidence_root is None
        ):
            raise VariantSuccessorError(
                "variant completion requires its released A08 Job aggregate and evidence root"
            )
        if occurred_at.utcoffset() is None:
            raise VariantSuccessorError("variant completion requires an aware release timestamp")

        build_type = "VariantBuildJob"
        publish_type = "VariantPublishJob"
        mode = AutonomyMode.SIMULATION.value
        build_def = _job_definition(build_type)
        publish_def = _job_definition(publish_type)
        if (
            load_event_successor_map().get(EventName.VARIANTS_COMPLETED) != [publish_type]
            or EventName.VARIANTS_COMPLETED not in build_def.admitted_events
            or publish_type not in build_def.successor_job_types
            or build_def.owner_agent_id != "A08"
            or mode not in build_def.allowed_modes
            or "BuildResult" not in build_def.output_contracts
            or publish_def.owner_agent_id != "A08"
            or mode not in publish_def.allowed_modes
            or "AgentResult" not in publish_def.output_contracts
            or publish_def.side_effect_class != "EXTERNAL_WRITE"
            or publish_def.retry_class != "RECONCILE_FIRST"
        ):
            raise VariantSuccessorError(
                "workflow configuration does not admit one simulation variant publication"
            )

        session = self.uow.session
        parent = await session.get(Job, parent_job_id, populate_existing=True, with_for_update=True)
        if (
            parent is None
            or parent.id != parent_job_id
            or parent.workflow_id != workflow_id
            or parent.job_type != build_type
            or parent.owner_agent_id != build_def.owner_agent_id
            or parent.status != JobStatus.SUCCEEDED
            or parent.lease_owner is not None
            or parent.lease_expires_at is not None
            or parent.heartbeat_at is not None
            or parent.object_type != "products"
            or parent.allowed_mode != mode
            or parent.success_contract != {"output_model": "BuildResult"}
            or parent.side_effect_class != build_def.side_effect_class
            or parent.retry_class != build_def.retry_class
            or parent.updated_at != occurred_at
        ):
            raise VariantSuccessorError(
                "variant completion requires one released simulation A08 job at its settlement time"
            )
        product = await session.get(
            Product, parent.object_id, populate_existing=True, with_for_update=True
        )
        workflow = await session.get(WorkflowRun, workflow_id, populate_existing=True)
        if (
            product is None
            or workflow is None
            or product.id != parent.object_id
            or product.workflow_id != workflow_id
            or product.shop_id != workflow.shop_id
        ):
            raise VariantSuccessorError("variant completion requires its workflow and shop product")

        try:
            completion = await verify_variant_build_completion(
                session,
                job=parent,
                payload=payload,
                occurred_at=occurred_at,
                evidence_root=evidence_root,
            )
        except VariantBuildDispatchError as error:
            raise VariantSuccessorError(str(error)) from error
        spec = completion.spec
        if (
            completion.job_id != parent.id
            or spec.workflow_id != workflow_id
            or spec.product_id != product.id
        ):
            raise VariantSuccessorError("variant completion disagrees with the locked product")
        expected_payload = completion_payload(
            agent_run_id=completion.agent_run_id,
            build_result_id=completion.build_result_id,
            artifact_id=completion.artifact_id,
        )
        if not strict_json_equal(payload, expected_payload):
            raise VariantSuccessorError("variant completion requires its exact A08 payload")

        successor_input = variant_publish_input(
            spec=spec, parent_job_id=parent.id, payload=expected_payload
        )
        validate_publish_input(successor_input)
        successor_id = self._derive_successor_job_id(
            workflow_id=workflow_id, parent_job_id=parent.id, job_type=publish_type
        )
        successor = Job(
            id=successor_id,
            workflow_id=workflow_id,
            job_type=publish_type,
            object_type="products",
            object_id=product.id,
            owner_agent_id=publish_def.owner_agent_id,
            status=JobStatus.PENDING.value,
            input=successor_input,
            success_contract={"output_model": "AgentResult"},
            scheduled_at=occurred_at,
            attempt=0,
            max_attempts=3,
            idempotency_key=variant_publish_key(workflow_id=workflow_id, parent_job_id=parent.id),
            side_effect_class=publish_def.side_effect_class,
            retry_class=publish_def.retry_class,
            allowed_mode=mode,
        )

        # Legacy dispatch could identify completion by product or payload alone.
        event_key = variants_completed_key(job_id=parent.id, workflow_id=workflow_id)
        events = (
            await session.scalars(
                select(Event)
                .where(
                    or_(
                        Event.dedupe_key == event_key,
                        (Event.event_name == EventName.VARIANTS_COMPLETED)
                        & or_(
                            Event.job_id == parent.id,
                            (Event.aggregate_type == "Job") & (Event.aggregate_id == parent.id),
                            Event.agent_run_id == completion.agent_run_id,
                            (Event.aggregate_type == "products")
                            & (Event.aggregate_id == product.id),
                            Event.payload["agent_run_id"].astext == str(completion.agent_run_id),
                            Event.payload["build_result_id"].astext
                            == str(completion.build_result_id),
                            Event.payload["artifact_id"].astext == str(completion.artifact_id),
                        ),
                    )
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        saved_jobs = (
            await session.scalars(
                select(Job)
                .where(
                    or_(
                        Job.id == successor.id,
                        Job.idempotency_key == successor.idempotency_key,
                        (Job.job_type == publish_type)
                        & or_(
                            Job.input["parent_job_id"].astext == str(parent.id),
                            Job.input["agent_run_id"].astext == str(completion.agent_run_id),
                            Job.input["build_result_id"].astext == str(completion.build_result_id),
                            Job.input["artifact_id"].astext == str(completion.artifact_id),
                            Job.input["spec_id"].astext == str(spec.spec_id),
                            (Job.workflow_id == workflow_id)
                            & Job.input["parent_job_id"].astext.is_(None),
                        ),
                    )
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        # A publication linked to the parent only by a durable dependency is still
        # an alias. Count it whether or not that dependency is satisfied.
        dependent = (
            await session.scalars(
                select(Job)
                .join(JobDependency, JobDependency.job_id == Job.id)
                .where(
                    JobDependency.depends_on_job_id == parent.id,
                    Job.job_type == publish_type,
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        dependencies = (
            await session.scalars(
                select(JobDependency)
                .where(JobDependency.job_id == successor.id)
                .execution_options(populate_existing=True)
            )
        ).all()

        if events or saved_jobs or dependent or dependencies:
            if (
                len(events) != 1
                or len(saved_jobs) != 1
                or len(dependent) != 1
                or saved_jobs[0].id != successor.id
            ):
                raise VariantSuccessorError(
                    "variant completion replay has conflicting or partial publication lineage"
                )
            (event,) = events
            (saved,) = saved_jobs
            stored_dependencies = (
                await session.scalars(
                    select(JobDependency)
                    .where(JobDependency.job_id == saved.id)
                    .execution_options(populate_existing=True)
                )
            ).all()
            if (
                event.event_name != EventName.VARIANTS_COMPLETED
                or event.dedupe_key != event_key
                or event.aggregate_type != "Job"
                or event.aggregate_id != parent.id
                or event.job_id != parent.id
                or event.workflow_id != workflow_id
                or event.agent_run_id != completion.agent_run_id
                or event.occurred_at != occurred_at
                or not strict_json_equal(event.payload, expected_payload)
                or any(
                    getattr(saved, field) != getattr(successor, field)
                    for field in (
                        "workflow_id",
                        "job_type",
                        "object_type",
                        "object_id",
                        "owner_agent_id",
                        "success_contract",
                        "scheduled_at",
                        "max_attempts",
                        "idempotency_key",
                        "side_effect_class",
                        "retry_class",
                        "allowed_mode",
                    )
                )
                or not strict_json_equal(saved.input, successor_input)
                or len(stored_dependencies) != 1
                or stored_dependencies[0].depends_on_job_id != parent.id
                or stored_dependencies[0].satisfied_at != occurred_at
                or dependent[0].id != saved.id
            ):
                raise VariantSuccessorError(
                    "variant completion replay conflicts with the stored publication lineage"
                )
            return ()

        async with session.begin_nested():
            await self.uow.events.append(
                event_name=EventName.VARIANTS_COMPLETED,
                aggregate_type="Job",
                aggregate_id=parent.id,
                workflow_id=workflow_id,
                job_id=parent.id,
                agent_run_id=completion.agent_run_id,
                payload=expected_payload,
                dedupe_key=event_key,
                occurred_at=occurred_at,
            )
            session.add(successor)
            await session.flush()
            session.add(
                JobDependency(
                    job_id=successor.id,
                    depends_on_job_id=parent.id,
                    satisfied_at=occurred_at,
                )
            )
            await session.flush()
        return (successor.id,)

    async def create_successors(
        self,
        *,
        event_name: EventName,
        workflow_id: UUID,
        parent_job_id: UUID | None,
        aggregate_id: UUID | None = None,
        aggregate_type: str | None = None,
        payload: dict[str, object] | None = None,
        occurred_at: datetime | None = None,
    ) -> tuple[UUID, ...]:
        """Create successor jobs for a workflow event.

        CONTRACT (Wave 7):
        - Loads event → successor mappings from config/workflows.yaml
        - WINNER_DETECTED is still routed through dispatch_decision/create_multiply_successor
        - Unknown events (not in the map) fail closed with ValueError
        - Events mapped to empty list return empty tuple (no successors)
        - Creates all successor job types listed for the event
        - A ``Job`` aggregate does not insert ``DraftListingJob`` (D-0034)

        Returns the IDs of created successor jobs.
        Raises ValueError if event is unknown (fail closed).
        """
        if event_name is EventName.DEDUPE_PASSED:
            raise BuildDispatchError("DEDUPE_PASSED requires validated event dispatch")
        if event_name is EventName.BUILD_COMPLETED:
            raise BuildSettlementError("BUILD_COMPLETED requires validated event dispatch")
        if event_name in {EventName.BUILD_QA_PASSED, EventName.BUILD_QA_FAILED}:
            raise PrimaryQADispatchError("QA verdict requires validated event dispatch")
        if event_name is EventName.VARIANTS_COMPLETED:
            raise VariantSuccessorError("VARIANTS_COMPLETED requires validated event dispatch")
        if event_name is EventName.VARIANT_LINKS_VERIFIED:
            raise VariantSuccessorError("ScreenshotJob requires verified publication links")
        if occurred_at is None:
            occurred_at = datetime.now(UTC)

        # Load the event successor map
        successor_map = load_event_successor_map()

        # Fail closed: unknown events are rejected
        event_key = event_name.value
        if event_key not in successor_map:
            raise ValueError(
                f"Unknown event '{event_key}' not found in event_successor_map. "
                f"Cannot determine successors. Known events: {sorted(successor_map.keys())}"
            )

        successor_job_types = successor_map[event_key]
        if "ScreenshotJob" in successor_job_types:
            raise VariantSuccessorError("ScreenshotJob requires verified publication links")
        if {"VariantBuildJob", "BuildRepairJob"}.intersection(successor_job_types):
            raise PrimaryQADispatchError("QA successor requires validated event dispatch")

        # Empty list means no successors (valid, return empty tuple)
        if not successor_job_types:
            return ()

        # Create all successor jobs for this event
        created_job_ids: list[UUID] = []

        for job_type in successor_job_types:
            # The worker keys completion on the job, not the product (D-0034).
            if job_type == "DraftListingJob" and aggregate_type == "Job":
                continue
            job_id = await self._create_successor_job(
                workflow_id=workflow_id,
                parent_job_id=parent_job_id,
                aggregate_id=aggregate_id,
                job_type=job_type,
                occurred_at=occurred_at,
            )
            created_job_ids.append(job_id)

        return tuple(created_job_ids)

    async def create_multiply_successor(
        self,
        *,
        decision: PortfolioDecision,
        parent_job_id: UUID,
        occurred_at: datetime | None = None,
    ) -> tuple[UUID, ...]:
        """Create a MULTIPLY successor workflow and initial job.

        This enforces the winner/successor boundary:
        - Parent workflow transitions to OBSERVING
        - Successor workflow starts at DEDUPE_CHECK in a new workflow_id
        - require_successor_spawn validates the boundary

        Wave 6: Defense in depth — guard enforced at TWO layers:
        1. Early check before helper call (fail-fast, prevents helper invocation)
        2. Guard inside _create_successor_workflow (prevents direct helper bypass)

        Additional validation:
        - Pydantic validation rejects same-workflow successors at construction
        """
        if occurred_at is None:
            occurred_at = datetime.now(UTC)

        if decision.decision != DecisionType.MULTIPLY:
            return ()

        # Verify this is a legal successor spawn
        parent_workflow = await self.uow.workflows.get(decision.workflow_id)
        if parent_workflow is None:
            raise ValueError(f"parent workflow {decision.workflow_id} not found")

        # Wave 6: Defense in depth — validate at caller AND helper
        # Early check rejects before helper call (fail-fast)
        current_state = ProductLifecycleState(parent_workflow.product_state)
        _successor_entry_state = require_successor_spawn(
            parent_state=current_state,
            parent_workflow_id=decision.workflow_id,
            successor_workflow_id=decision.successor_workflow_id,  # type: ignore[arg-type]
        )

        # Transition parent workflow to OBSERVING (guarded)
        from money_machine.orchestration.transition_guard import require_product_transition

        target_state = ProductLifecycleState.OBSERVING
        require_product_transition(current_state, target_state)

        parent_workflow.product_state = target_state.value
        parent_workflow.version += 1
        await self.uow.session.flush()

        # Create successor workflow
        # Wave 6: Guard also enforced inside _create_successor_workflow (defense in depth)
        successor_workflow_id = await self._create_successor_workflow(
            parent_workflow_id=decision.workflow_id,
            parent_state=current_state,
            parent_decision_id=decision.decision_id,
            successor_workflow_id=decision.successor_workflow_id,  # type: ignore[arg-type]
            shop_id=parent_workflow.shop_id,
        )

        # Create the initial successor job (BuildSlotJob -> DedupeJob path)
        # In a full implementation, this would create the appropriate entry job
        # based on the workflow configuration
        successor_job_id = await self._create_successor_entry_job(
            successor_workflow_id=successor_workflow_id,
            successor_spec_id=decision.successor_spec_id,  # type: ignore[arg-type]
            occurred_at=occurred_at,
        )

        # Wave 7: SUCCESSOR_CREATED emission moved to dispatch_decision
        # to ensure correct event order: WINNER_DETECTED → SUCCESSOR_CREATED
        # Return both job_id and workflow_id so dispatch can emit the event
        return (successor_job_id,)

    async def _create_successor_workflow(
        self,
        *,
        parent_workflow_id: UUID,
        parent_state: ProductLifecycleState,
        parent_decision_id: UUID,
        successor_workflow_id: UUID,
        shop_id: UUID,
    ) -> UUID:
        """Create a new workflow row for the successor and return its ID.

        Wave 6: This helper ALWAYS calls require_successor_spawn before creating
        the successor workflow, so even a direct call to this private method
        cannot bypass the guard. The guard is the enforcement mechanism, not privacy.
        """
        # Wave 6: MANDATORY guard enforced at helper level
        # Validates parent state and cross-workflow boundary
        successor_entry_state = require_successor_spawn(
            parent_state=parent_state,
            parent_workflow_id=parent_workflow_id,
            successor_workflow_id=successor_workflow_id,
        )

        from money_machine.persistence.tables import WorkflowRun

        workflow = WorkflowRun(
            id=successor_workflow_id,
            shop_id=shop_id,
            workflow_type="ProductLifecycleWorkflow",
            workflow_version=1,
            product_state=successor_entry_state.value,
            parent_workflow_id=parent_workflow_id,
            parent_decision_id=parent_decision_id,
            started_at=datetime.now(UTC),
            version=1,
        )
        self.uow.session.add(workflow)
        await self.uow.session.flush()
        return workflow.id

    async def _create_successor_entry_job(
        self,
        *,
        successor_workflow_id: UUID,
        successor_spec_id: UUID,
        occurred_at: datetime,
    ) -> UUID:
        """Create the initial DedupeJob for the successor workflow.

        This creates a real DedupeJob that will be picked up by the appropriate
        agent (A06 Catalogue Dedupe). The job is fully specified with all required
        fields per the job schema.
        """
        from money_machine.persistence.tables import Job

        # Derive job ID deterministically from workflow and spec IDs
        job_id = self._derive_job_id(successor_workflow_id, successor_spec_id, "DedupeJob")
        job = Job(
            id=job_id,
            workflow_id=successor_workflow_id,
            job_type="DedupeJob",
            object_type="product_specs",
            object_id=successor_spec_id,
            owner_agent_id="A06",
            status="PENDING",
            input={"successor_spec_id": str(successor_spec_id)},
            success_contract={"output_model": "DedupeResult"},
            scheduled_at=occurred_at,
            attempt=0,
            max_attempts=3,
            idempotency_key=f"DEDUPE:{successor_spec_id}",
            side_effect_class="NONE",
            retry_class="SAFE",
            allowed_mode="simulation",
            version=1,
        )
        self.uow.session.add(job)
        await self.uow.session.flush()
        return job_id

    async def _create_successor_job(
        self,
        *,
        workflow_id: UUID,
        parent_job_id: UUID | None,
        aggregate_id: UUID | None,
        job_type: str,
        occurred_at: datetime,
    ) -> UUID:
        """Create a single successor job with real job spec from workflows.yaml.

        Loads the job definition from workflow configuration to get proper:
        - owner_agent_id
        - side_effect_class
        - retry_class
        - allowed_modes
        - output_contracts

        object_type/object_id are inferred from job type patterns.

        Uses the unified cached YAML config from load_workflows_config (should-fix B-2).
        """
        from money_machine.persistence.tables import Job

        if job_type == "ProductBuildJob":
            raise BuildDispatchError("ProductBuildJob requires a verified dedupe PASS")
        if job_type == "VariantPublishJob":
            raise VariantSuccessorError("VariantPublishJob requires validated event dispatch")
        if job_type == "ScreenshotJob":
            raise VariantSuccessorError("ScreenshotJob requires verified publication links")
        job_def = _job_definition(job_type)

        # DraftListingJob is one row per product aggregate (D-0034).
        # A second workflow must not insert another.
        if job_type == "DraftListingJob":
            if aggregate_id is None:
                raise ValueError("DraftListingJob requires the product aggregate")
            job_id = self.derive_product_job_id(aggregate_id, job_type)
            existing = await self.uow.session.get(Job, job_id)
            if isinstance(existing, Job):
                return existing.id
            idempotency_key = f"{job_type}:{aggregate_id}"
        else:
            job_id = self._derive_successor_job_id(
                workflow_id=workflow_id,
                parent_job_id=parent_job_id,
                job_type=job_type,
            )
            idempotency_key = f"{job_type}:{workflow_id}:{parent_job_id or 'none'}"

        # Infer object_type from job type patterns (real heuristics, not placeholders)
        object_type = self._infer_object_type(job_type)
        object_id = workflow_id  # Default to workflow_id

        # Use first allowed mode (simulation is typically first for safety)
        allowed_mode = job_def.allowed_modes[0] if job_def.allowed_modes else "simulation"

        # Use first output contract if available
        output_model = job_def.output_contracts[0] if job_def.output_contracts else "AgentResult"

        # Create real job with specs from workflow config
        job = Job(
            id=job_id,
            workflow_id=workflow_id,
            job_type=job_type,
            object_type=object_type,
            object_id=object_id,
            owner_agent_id=job_def.owner_agent_id,
            status="PENDING",
            input={"parent_job_id": str(parent_job_id) if parent_job_id else None},
            success_contract={"output_model": output_model},
            scheduled_at=occurred_at,
            attempt=0,
            max_attempts=3,
            idempotency_key=idempotency_key,
            side_effect_class=job_def.side_effect_class,
            retry_class=job_def.retry_class,
            allowed_mode=allowed_mode,
            version=1,
        )
        self.uow.session.add(job)
        await self.uow.session.flush()
        return job_id

    @staticmethod
    def _infer_object_type(job_type: str) -> str:
        """Infer object_type from job_type based on domain patterns.

        Until payload-based determination is implemented, use job type patterns
        to infer the most likely object type.
        """
        job_type_lower = job_type.lower()

        # Dedupe and spec jobs work with product_specs
        if "dedupe" in job_type_lower or "spec" in job_type_lower or "niche" in job_type_lower:
            return "product_specs"

        # Build and QA jobs work with products
        if "build" in job_type_lower or "qa" in job_type_lower or "variant" in job_type_lower:
            return "products"

        # Decision and evaluation jobs work with decisions
        if (
            "decision" in job_type_lower
            or "evaluation" in job_type_lower
            or "slot" in job_type_lower
        ):
            return "decisions"

        # Research and collection jobs work with research_runs
        if "research" in job_type_lower or "collection" in job_type_lower:
            return "research_runs"

        # Listing, copy, asset jobs work with listing_versions
        if "listing" in job_type_lower or "copy" in job_type_lower or "asset" in job_type_lower:
            return "listing_versions"

        # Incident and repair jobs work with incidents
        if "incident" in job_type_lower or "repair" in job_type_lower:
            return "incidents"

        # Metrics and review jobs work with metrics_snapshots
        if "metric" in job_type_lower or "review" in job_type_lower:
            return "metrics_snapshots"

        # Default to workflow_runs for orchestration/provisioning jobs
        return "workflow_runs"

    @staticmethod
    def derive_product_job_id(product_id: UUID, job_type: str) -> UUID:
        """One stable id for a product-scoped job, independent of workflow and parent."""
        digest = sha256(f"{product_id}:{job_type}".encode()).digest()[:16]
        return UUID(bytes=digest)

    @staticmethod
    def is_simulated_publication(job_id: UUID, workflow_id: UUID, version_id: UUID) -> bool:
        """Identify fixture successors even when their input pins are missing."""
        from money_machine.domain.services.publication_attribution import PUBLICATION_JOB_TYPE

        return job_id == SuccessorFactory._derive_successor_job_id(
            workflow_id=workflow_id,
            parent_job_id=uuid5(version_id, "simulation-preflight"),
            job_type=PUBLICATION_JOB_TYPE,
        )

    @staticmethod
    def _derive_successor_job_id(
        *,
        workflow_id: UUID,
        parent_job_id: UUID | None,
        job_type: str,
    ) -> UUID:
        """Derive a deterministic job ID for a successor job.

        Uses workflow ID, parent job ID, and job type to create a stable hash.
        This ensures tests can assert exact job IDs without randomness.
        """
        parent_str = str(parent_job_id) if parent_job_id else "none"
        hash_input = f"{workflow_id}:{parent_str}:{job_type}".encode()
        hash_digest = sha256(hash_input).digest()[:16]
        return UUID(bytes=hash_digest)

    @staticmethod
    def _derive_job_id(workflow_id: UUID, spec_id: UUID, job_type: str) -> UUID:
        """Derive a deterministic job ID from workflow, spec, and job type.

        This ensures tests can assert exact job IDs without randomness.
        (Legacy method for create_multiply_successor path)
        """
        # Create a stable hash from the inputs
        hash_input = f"{workflow_id}:{spec_id}:{job_type}".encode()
        hash_digest = sha256(hash_input).digest()[:16]

        # Convert to UUID (version 5-style deterministic UUID)
        return UUID(bytes=hash_digest)
