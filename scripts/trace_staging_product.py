"""Project a committed joined fixture workflow into a private local MLflow store."""

from __future__ import annotations

import importlib
import json
import os
import re
from pathlib import Path
from typing import Any, TypedDict, cast
from unittest.mock import patch
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.agents.implementations.notion_progress import load_payload
from money_machine.assets.fixture_bundle import sha, write_json
from money_machine.domain.models.products import BuildResult, ProductQAResult
from money_machine.persistence import tables as t


class StagingExport(TypedDict):
    schema_version: int
    candidate_commit: str
    workflow_id: str
    listing_version_id: str
    package_sha256: str
    executed_agents: list[dict[str, Any]]
    harness_jobs: list[dict[str, Any]]
    pending_jobs: list[dict[str, str]]
    product: dict[str, Any]


class TraceReceipt(TypedDict):
    tracking_uri: str
    experiment_id: str
    run_id: str
    trace_id: str


def _require(condition: bool, label: str) -> None:
    if not condition:
        raise ValueError(f"joined simulation evidence mismatch: {label}")


def _artifact(row: t.Artifact, root: Path) -> dict[str, Any]:
    source = root / row.storage_reference
    _require(not source.is_symlink() and source.resolve().is_relative_to(root), "artifact path")
    data = source.read_bytes()
    _require(
        row.retention_class == "simulation"
        and len(data) == row.byte_size
        and sha(data) == row.sha256,
        "artifact bytes",
    )
    return {
        "artifact_id": str(row.id),
        "role": row.logical_role,
        "sha256": row.sha256,
        "byte_size": row.byte_size,
    }


async def _home_structure(
    read: AsyncSession, root: Path, manifest: dict[str, Any], spec_id: UUID
) -> dict[str, Any]:
    row = await read.get_one(t.Artifact, UUID(manifest["artifact_id"]))
    path = root / row.storage_reference
    manifest_bytes = path.read_bytes()
    _require(sha(manifest_bytes) == manifest["sha256"], "home manifest digest")
    pin = json.loads(manifest_bytes)["files"]["build-checkpoint.json"]
    checkpoint_path = path.with_name("build-checkpoint.json")
    _require(
        not checkpoint_path.is_symlink()
        and checkpoint_path.resolve().is_relative_to(root)
        and sha(checkpoint_path.read_bytes()) == pin["sha256"],
        "home checkpoint digest",
    )
    envelope = load_payload(checkpoint_path)
    checkpoint = envelope.payload
    if (
        checkpoint is None
        or checkpoint["spec_id"] != str(spec_id)
        or envelope.created_notion_ids is None
    ):
        raise ValueError("home checkpoint specification mismatch")
    saved = cast(dict[str, Any], envelope.created_notion_ids)
    tokens = cast(list[list[str]], checkpoint["palette_tokens"])
    return {
        "pieces": [piece["kind"] for piece in saved["dashboard"]],
        "hubs": [
            {
                "name": hub["name"],
                "sections": [section["role"] for section in hub["sections"]],
                "views": [view["slug"] for view in hub["views"]],
            }
            for hub in saved["hubs"]
        ],
        "palette": {
            "name": checkpoint["palette_name"],
            "tokens": [{"name": name, "hex": colour} for name, colour in tokens],
        },
    }


async def _executed(
    read: AsyncSession, job: t.Job, workflow_id: UUID, agent: str, kind: str
) -> t.AgentRun:
    _require(
        (job.workflow_id, job.owner_agent_id, job.job_type, job.status, job.allowed_mode)
        == (workflow_id, agent, kind, "SUCCEEDED", "simulation"),
        kind,
    )
    run = (await read.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job.id))).one()
    _require(
        run.agent_id == agent
        and run.status == "SUCCESS"
        and run.completed_at is not None
        # A06 and A07 record the configured fake provider even without an inference call.
        and run.model in (None, "fake-model-1")
        and run.token_count in (None, 0)
        and run.cost_usd in (None, 0),
        "completed deterministic agent",
    )
    return run


def _observation(
    job: t.Job, run: t.AgentRun, output: dict[str, Any], execution_kind: str
) -> dict[str, Any]:
    return {
        "agent_id": run.agent_id,
        "job_id": str(job.id),
        "job_type": job.job_type,
        "job_status": job.status,
        "agent_run_id": str(run.id),
        "run_status": run.status,
        "started_at": run.started_at.isoformat(),
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "execution_kind": execution_kind,
        "inference_performed": False,
        "output": output,
    }


async def _build_output(
    read: AsyncSession, run: t.AgentRun, root: Path, workflow_id: UUID, spec_id: UUID, role: str
) -> dict[str, Any]:
    build = BuildResult.model_validate_json(json.dumps(run.output["build_result"]))
    (reference,) = build.artifacts
    row = await read.get_one(t.Artifact, reference.artifact_id)
    saved = await read.get_one(t.NotionBuild, build.result_id)
    _require(
        build.workflow_id == workflow_id
        and build.spec_id == saved.spec_id == spec_id
        and saved.job_id == row.producing_job_id == run.job_id
        and saved.agent_run_id == row.producing_agent_run_id == run.id
        and saved.checkpoint_names == list(build.checkpoint_names)
        and row.logical_role == reference.logical_role == role
        and row.sha256 == reference.sha256
        and run.output.get("execution_mode") == "simulation"
        and run.output.get("inference_performed") is False,
        role,
    )
    return {
        "build_result_id": str(build.result_id),
        "spec_id": str(build.spec_id),
        "build_kind": build.build_kind,
        "build_version": build.build_version,
        "checkpoints": list(build.checkpoint_names),
        "manifest": _artifact(row, root),
    }


async def collect_staging_product(
    read: AsyncSession, *, publication_id: UUID, evidence_root: Path, candidate_commit: str
) -> StagingExport:
    """Read a synthetic joined publication in a fresh session and allowlist its evidence."""
    root = evidence_root.resolve(strict=True)
    publication = await read.get_one(t.Job, publication_id)
    workflow_id = publication.workflow_id
    workflow = await read.get_one(t.WorkflowRun, workflow_id)
    shop = await read.get_one(t.Shop, workflow.shop_id)
    _require(
        (publication.job_type, publication.status, publication.allowed_mode)
        == ("PublishListingJob", "SUCCEEDED", "simulation")
        and shop.name == f"fixture:{UUID(publication.input['run_id'])}"
        and re.fullmatch(r"[a-f0-9]{40}", candidate_commit) is not None,
        "synthetic publication",
    )
    listing = await read.get_one(t.ListingVersion, publication.object_id)
    receipt = (
        await read.scalars(select(t.Receipt).where(t.Receipt.job_id == publication.id))
    ).one()
    _require(
        receipt.autonomy_mode == "simulation"
        and receipt.effect_state == "CONFIRMED"
        and receipt.safe_detail.get("readback") == "matched"
        and receipt.safe_detail.get("listing_version_id") == str(listing.id)
        and receipt.safe_detail.get("package_sha256") == listing.package_sha256,
        "simulation receipt",
    )
    package_qa = await read.get_one(t.QaResult, listing.qa_result_id)
    check_job = await read.get_one(t.Job, package_qa.job_id)
    render_job = await read.get_one(t.Job, listing.producing_job_id)
    preflight = await read.get_one(t.Job, UUID(publication.input["parent_job_id"]))
    handoff = await read.get_one(t.Job, UUID(render_job.input["publication_job_id"]))
    variant = await read.get_one(t.Job, UUID(handoff.input["parent_job_id"]))
    primary_qa = await read.get_one(t.Job, UUID(variant.input["parent_job_id"]))
    build = await read.get_one(t.Job, UUID(primary_qa.input["parent_job_id"]))
    dedupe = await read.get_one(t.Job, UUID(build.input["parent_job_id"]))
    _require(
        (handoff.workflow_id, handoff.job_type, handoff.status, handoff.allowed_mode)
        == (workflow_id, "VariantPublishJob", "PENDING", "simulation")
        and await read.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == handoff.id)) is None,
        "pending handoff",
    )
    dedupe_run = await _executed(read, dedupe, workflow_id, "A06", "DedupeJob")
    build_run = await _executed(read, build, workflow_id, "A07", "ProductBuildJob")
    qa_run = await _executed(read, primary_qa, workflow_id, "A09", "ProductQAJob")
    variant_run = await _executed(read, variant, workflow_id, "A08", "VariantBuildJob")
    spec = await read.get_one(t.ProductSpec, listing.spec_id)
    dedupe_result = await read.get_one(t.DedupeResult, UUID(dedupe_run.output["result_id"]))
    _require(
        dedupe_result.job_id == dedupe.id
        and dedupe_result.spec_id == spec.id
        and dedupe_run.output["outcome"] == dedupe_result.outcome == "PASS",
        "deduplication verdict",
    )
    primary = await _build_output(
        read, build_run, root, workflow_id, spec.id, "primary_build_manifest"
    )
    isolated = await _build_output(
        read, variant_run, root, workflow_id, spec.id, "variant_build_manifest"
    )
    qa = ProductQAResult.model_validate_json(json.dumps(qa_run.output["qa_result"]))
    saved_qa = await read.get_one(t.QaResult, qa.result_id)
    _require(
        str(qa.build_result_id) == str(saved_qa.build_id) == primary["build_result_id"]
        and [str(value) for value in qa.checked_artifact_ids]
        == [primary["manifest"]["artifact_id"]]
        and saved_qa.job_id == primary_qa.id
        and qa.outcome == saved_qa.outcome == package_qa.outcome == "PASS"
        and qa_run.output.get("inference_performed") is False,
        "QA output",
    )
    executed = [
        _observation(
            dedupe,
            dedupe_run,
            {
                key: dedupe_run.output[key]
                for key in (
                    "result_id",
                    "spec_id",
                    "outcome",
                    "rule_version",
                    "compared_specs",
                    "collisions",
                )
            },
            "leased_simulation_agent",
        ),
        _observation(build, build_run, primary, "leased_simulation_agent"),
        _observation(
            primary_qa,
            qa_run,
            {
                "result_id": str(qa.result_id),
                "build_result_id": str(qa.build_result_id),
                "outcome": qa.outcome.value,
                "checks": [{"name": check.name, "passed": check.passed} for check in qa.checks],
            },
            "leased_simulation_agent",
        ),
        _observation(variant, variant_run, isolated, "leased_simulation_agent"),
    ]

    render = await _executed(read, render_job, workflow_id, "A08", "SimulationDelivery_render")
    check = await _executed(read, check_job, workflow_id, "A09", "SimulationDelivery_check")
    member = (
        await read.scalars(
            select(t.ListingVersionArtifact).where(
                t.ListingVersionArtifact.listing_version_id == listing.id
            )
        )
    ).one()
    pdf = await read.get_one(t.Artifact, member.artifact_id)
    _require(
        pdf.producing_agent_run_id == render.id
        and pdf.sha256 == render.output.get("sha256")
        and check.output.get("qa_result_id") == str(package_qa.id)
        and check.output.get("outcome") == package_qa.outcome
        and all(
            job.input.get("package_sha256") == listing.package_sha256
            for job in (render_job, check_job, preflight, publication)
        )
        and preflight.workflow_id == workflow_id
        and preflight.job_type == "SimulationPreflight"
        and preflight.status == "SUCCEEDED"
        and preflight.allowed_mode == "simulation",
        "delivery and preflight",
    )
    harness_jobs = [
        _observation(render_job, render, {"delivery_pdf": _artifact(pdf, root)}, "fixture_library"),
        _observation(
            check_job,
            check,
            {"qa_result_id": str(package_qa.id), "outcome": package_qa.outcome},
            "fixture_library",
        ),
        {"job_id": str(preflight.id), "job_type": preflight.job_type, "status": preflight.status},
        {
            "job_id": str(publication.id),
            "job_type": publication.job_type,
            "status": publication.status,
            "receipt_id": str(receipt.id),
            "readback": "matched",
        },
    ]

    fact_names = (
        "page_count",
        "hubs",
        "databases",
        "variants",
        "dashboard_outputs",
        "build_version",
    )
    facts: dict[str, Any] = {}
    for fact in await read.scalars(
        select(t.ProductFact).where(
            t.ProductFact.spec_id == spec.id, t.ProductFact.fact_key.in_(fact_names)
        )
    ):
        provenance = fact.fact_value["provenance"]
        _require(
            fact.verification_job_id == render_job.id
            and fact.fact_value["mode"] == "simulation"
            and provenance["workflow_id"] == str(workflow_id)
            and provenance["primary_run_id"] == str(build_run.id)
            and provenance["variant_run_id"] == str(variant_run.id),
            "product fact lineage",
        )
        facts[fact.fact_key] = fact.fact_value["value"]
    _require(set(facts) == set(fact_names), "product fact coverage")
    dashboard: dict[str, str] = dict(
        item.split("=", 1) for item in facts.pop("dashboard_outputs").split(";")
    )
    samples = {
        key.removeprefix("sample:"): dashboard.pop(key)
        for key in tuple(dashboard)
        if key.startswith("sample:")
    }
    variants = [
        {key: entry[key] for key in ("variant_id", "name", "colour")}
        for entry in facts.pop("variants")
    ]
    home = await _home_structure(read, root, primary["manifest"], spec.id)
    return {
        "schema_version": 1,
        "candidate_commit": candidate_commit,
        "workflow_id": str(workflow_id),
        "listing_version_id": str(listing.id),
        "package_sha256": listing.package_sha256,
        "executed_agents": executed,
        "harness_jobs": harness_jobs,
        "pending_jobs": [
            {"job_id": str(handoff.id), "job_type": handoff.job_type, "status": handoff.status}
        ],
        "product": {
            "title": spec.title,
            "spec_id": str(spec.id),
            "spec_version": spec.version,
            "facts": facts,
            "variants": variants,
            "home_dashboard": home,
            "notification_dashboard": {
                "row": dashboard.pop("row"),
                "formulas": dashboard,
                "samples": samples,
            },
        },
    }


def write_export(export: StagingExport, root: Path) -> tuple[Path, Path]:
    """Retain the sanitized SQL projection even when the optional SDK is unavailable."""
    root.mkdir(parents=True, exist_ok=True)
    evidence_path, product_path = root / "workflow.json", root / "product.json"
    write_json(evidence_path, export)
    write_json(product_path, {"workflow_id": export["workflow_id"], **export["product"]})
    return evidence_path, product_path


def log_local_mlflow(export: StagingExport, files: tuple[Path, Path], root: Path) -> TraceReceipt:
    """Record retrospective export spans. Original execution times come from SQL."""
    root = root.resolve(strict=True)
    uri = f"sqlite:///{(root / 'tracking.sqlite3').as_posix()}"
    local_settings = {
        "MLFLOW_DISABLE_TELEMETRY": "true",
        "MLFLOW_ENABLE_ASYNC_TRACE_LOGGING": "false",
        "MLFLOW_ENABLE_OTLP_EXPORTER": "false",
        "MLFLOW_TRACE_SAMPLING_RATIO": "1",
    }
    with patch.dict(os.environ, local_settings):
        mlflow = importlib.import_module("mlflow")
        previous_uri = mlflow.get_tracking_uri()
        mlflow.set_tracking_uri(uri)
        try:
            client = mlflow.MlflowClient(tracking_uri=uri)
            experiment_id = client.create_experiment(
                f"staging-fixture-{export['workflow_id']}",
                artifact_location=(root / "mlflow-artifacts").as_uri(),
            )
            tags = {
                "workflow_id": export["workflow_id"],
                "candidate_commit": export["candidate_commit"],
                "execution_mode": "simulation",
                "observation": "retrospective_sql_export",
            }
            with mlflow.start_run(experiment_id=experiment_id, tags=tags) as run:
                trace = client.start_trace(
                    "joined staging workflow export",
                    inputs=tags,
                    tags=tags,
                    experiment_id=experiment_id,
                )
                for row in export["executed_agents"]:
                    span = client.start_span(
                        row["job_type"], trace_id=trace.trace_id, parent_id=trace.span_id
                    )
                    client.end_span(trace.trace_id, span.span_id, outputs=row)
                client.end_trace(
                    trace.trace_id,
                    outputs={
                        "workflow_id": export["workflow_id"],
                        "package_sha256": export["package_sha256"],
                        "pending_jobs": export["pending_jobs"],
                        "harness_jobs": export["harness_jobs"],
                    },
                )
                for path in files:
                    client.log_artifact(run.info.run_id, str(path))
                receipt: TraceReceipt = {
                    "tracking_uri": uri,
                    "experiment_id": experiment_id,
                    "run_id": run.info.run_id,
                    "trace_id": trace.trace_id,
                }
        finally:
            mlflow.set_tracking_uri(previous_uri)
    write_json(root / "mlflow-receipt.json", receipt)
    return receipt
