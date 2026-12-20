"""Read current catalogue inputs and stage the observed simulation verdict."""

from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.application.build_dispatch import strict_json_equal
from money_machine.application.build_spec import load_build_spec
from money_machine.config.loader import load_yaml_model
from money_machine.config.settings import ProductRulesConfig
from money_machine.domain.enums import AutonomyMode, JobStatus
from money_machine.domain.models.product_spec import ProductSpec as BuildSpec
from money_machine.domain.models.products import DedupeResult, ProductSpec
from money_machine.domain.models.rules import ProductShapeRules
from money_machine.persistence import tables as t


def _dedupe_spec(spec: BuildSpec, rules: ProductShapeRules) -> ProductSpec:
    return ProductSpec.model_validate(
        {
            **spec.model_dump(include=set(ProductSpec.model_fields)),
            "shape_rules": rules,
            "hubs": tuple(hub.name for hub in spec.hubs),
            "features": (spec.flagship_feature,),
            "experiment_plan": spec.experiment_hypothesis,
            "source_evidence": spec.evidence,
        }
    )


async def load_dedupe_inputs(
    session: AsyncSession, job: t.Job
) -> tuple[ProductSpec, list[ProductSpec]]:
    if (
        job.owner_agent_id != "A06"
        or job.allowed_mode != AutonomyMode.SIMULATION
        or job.object_type != "product_specs"
        or job.side_effect_class != "NONE"
        or job.retry_class != "SAFE"
        or job.success_contract.get("output_model") != "DedupeResult"
        or job.input.get("spec_id", job.input.get("successor_spec_id")) != str(job.object_id)
    ):
        raise ValueError("invalid simulation dedupe job")
    rules = load_yaml_model(
        Path(__file__).resolve().parents[3] / "config/product_rules.yaml", ProductRulesConfig
    ).product_shape_rules()
    products = (
        await session.scalars(
            select(t.Product.id).where(t.Product.active).order_by(t.Product.id).with_for_update()
        )
    ).all()
    rows = (
        await session.execute(
            select(
                t.ProductSpec.id,
                t.ProductSpec.product_id,
                t.ProductSpec.workflow_id,
                t.ProductSpec.version,
            )
            .where(t.ProductSpec.product_id.in_(products))
            .distinct(t.ProductSpec.product_id)
            .order_by(t.ProductSpec.product_id, t.ProductSpec.version.desc())
        )
    ).all()
    if len(rows) != len(products):
        raise ValueError("active catalogue product has no specification")
    candidate = None
    catalogue: list[ProductSpec] = []
    for spec_id, product_id, workflow_id, version in rows:
        spec = await load_build_spec(
            session,
            spec_id=spec_id,
            product_id=product_id,
            workflow_id=workflow_id,
            version=version,
        )
        if spec_id == job.object_id:
            pins = {
                "spec_id": str(spec_id),
                "successor_spec_id": str(spec_id),
                "workflow_id": str(workflow_id),
                "product_id": str(product_id),
                "spec_version": version,
                "mode": "simulation",
                "allowed_mode": "simulation",
            }
            if workflow_id != job.workflow_id or any(
                not strict_json_equal(job.input[key], value)
                for key, value in pins.items()
                if key in job.input
            ):
                raise ValueError("dedupe identity mismatch")
            await _require_source(session, job, spec)
            candidate = _dedupe_spec(spec, rules)
        else:
            catalogue.append(_dedupe_spec(spec, rules))
    if candidate is None:
        raise ValueError("missing or stale dedupe candidate")
    return candidate, catalogue


async def _require_source(session: AsyncSession, job: t.Job, spec: BuildSpec) -> None:
    dependencies = (
        await session.execute(
            select(t.JobDependency, t.Job)
            .join(t.Job, t.Job.id == t.JobDependency.depends_on_job_id)
            .where(t.JobDependency.job_id == job.id)
            .with_for_update()
        )
    ).all()
    source = await session.get(t.AgentRun, spec.producing_agent_run_id, populate_existing=True)
    product = await session.get(t.Product, spec.product_id, populate_existing=True)
    if (
        product is None
        or product.workflow_id != job.workflow_id
        or source is None
        or source.job_id != spec.producing_job_id
        or source.status != "SUCCESS"
        or not any(
            parent.id == spec.producing_job_id and parent.workflow_id == job.workflow_id
            for _, parent in dependencies
        )
        or any(
            dep.satisfied_at is None or parent.status != JobStatus.SUCCEEDED
            for dep, parent in dependencies
        )
        or await session.scalar(
            select(t.DedupeResult.id)
            .where((t.DedupeResult.job_id == job.id) | (t.DedupeResult.spec_id == spec.spec_id))
            .limit(1)
        )
        is not None
    ):
        raise ValueError("dedupe source missing, unresolved or already checked")


async def stage_dedupe(session: AsyncSession, job_id: UUID, verdict: DedupeResult) -> None:
    session.add(
        t.DedupeResult(
            id=verdict.result_id,
            job_id=job_id,
            workflow_id=verdict.workflow_id,
            spec_id=verdict.spec_id,
            outcome=verdict.outcome.value,
            rule_version=verdict.rule_version,
            normalized_title=verdict.normalized_title,
            concept_fingerprint=verdict.concept_fingerprint,
            title_similarity_threshold=verdict.title_similarity_threshold,
            completed_at=verdict.completed_at,
            differentiation_evidence=list(verdict.differentiation_evidence),
        )
    )
    await session.flush()
    session.add_all(
        t.DedupeComparison(dedupe_result_id=verdict.result_id, compared_spec_id=other)
        for other in verdict.compared_spec_ids
    )
    session.add_all(
        t.DedupeCollision(
            dedupe_result_id=verdict.result_id,
            other_spec_id=c.other_spec_id,
            reason=c.reason,
            similarity=c.similarity,
        )
        for c in verdict.collisions
    )
    await session.flush()
