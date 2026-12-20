"""Export one joined staging workflow and compare the trace with committed SQL."""

import json
import os
import subprocess
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.simulated_delivery_package import SimulatedDeliveryPackage
from money_machine.persistence import tables as t
from scripts.trace_staging_product import collect_staging_product, log_local_mlflow, write_export
from tests.integration.test_joined_staging import (
    claimed_qa as claimed_qa,
)
from tests.integration.test_joined_staging import (
    claimed_variant as claimed_variant,
)
from tests.integration.test_joined_staging import (
    delivery as delivery,
)
from tests.integration.test_joined_staging import (
    exercise_joined_publication,
)
from tests.integration.test_joined_staging import (
    pending_publication as pending_publication,
)
from tests.integration.test_joined_staging import (
    released_variant as released_variant,
)
from tests.integration.test_joined_staging import (
    run_id as run_id,
)
from tests.integration.test_joined_staging import (
    verified_claim as verified_claim,
)
from tests.integration.test_simulated_qa_worker import EXECUTED_DEDUPE


@pytest.mark.parametrize("claimed_qa", [EXECUTED_DEDUPE], indirect=True)
async def test_staging_product_trace(
    run_id: UUID,
    delivery: SimulatedDeliveryPackage,
    tmp_path: Path,
    repository_root: Path,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = await exercise_joined_publication(run_id, delivery, tmp_path, session, session_factory)
    publication_id = UUID(jobs[-1]["id"])
    async with session_factory() as read:
        pg_version = await read.scalar(text("SHOW server_version_num"))
        assert isinstance(pg_version, str) and pg_version.startswith("16")
        publication = await read.get_one(t.Job, publication_id)
        assert publication.workflow_id is not None
        expected_ids = [UUID(job["id"]) for job in jobs[:4]]
        durable = dict(
            (
                await read.execute(
                    select(t.AgentRun.job_id, t.AgentRun.id).where(
                        t.AgentRun.job_id.in_(expected_ids)
                    )
                )
            )
            .tuples()
            .all()
        )
        candidate = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repository_root, text=True
        ).strip()
        export = await collect_staging_product(
            read, publication_id=publication_id, evidence_root=tmp_path, candidate_commit=candidate
        )
    assert export["workflow_id"] == str(publication.workflow_id)
    assert {row["job_id"]: row["agent_run_id"] for row in export["executed_agents"]} == {
        str(job_id): str(agent_run_id) for job_id, agent_run_id in durable.items()
    }
    assert [row["agent_id"] for row in export["executed_agents"]] == ["A06", "A07", "A09", "A08"]
    assert export["pending_jobs"] == [
        {"job_id": jobs[4]["id"], "job_type": "VariantPublishJob", "status": "PENDING"}
    ]
    assert export["product"]["facts"]["page_count"] == 15
    assert "hub_navigation" in export["product"]["home_dashboard"]["pieces"]
    assert export["product"]["notification_dashboard"]["samples"]["Tasks"] == "SAMPLE Tasks"
    assert [variant["name"] for variant in export["product"]["variants"]] == [
        "Blue",
        "Green",
        "Purple",
    ]
    for forbidden in ("https://", "prompt_reference", "fixture.notion", "provider_"):
        assert forbidden not in json.dumps(export)

    output_root = tmp_path / "trace-export"
    if os.environ.get("MONEY_MACHINE_KEEP_STAGING_TRACE") == "1":
        output_root = repository_root / ".omx/state/product52"
    files = write_export(export, output_root)
    monkeypatch.setenv("MLFLOW_DISABLE_TELEMETRY", "true")
    monkeypatch.chdir(tmp_path)
    mlflow = pytest.importorskip("mlflow")
    receipt = log_local_mlflow(export, files, output_root)
    client = mlflow.MlflowClient(tracking_uri=receipt["tracking_uri"])
    trace = client.get_trace(receipt["trace_id"])
    assert trace is not None
    assert trace.info.request_metadata["mlflow.sourceRun"] == receipt["run_id"]
    assert trace.data.spans[0].outputs["workflow_id"] == export["workflow_id"]
    assert [span.outputs for span in trace.data.spans[1:]] == export["executed_agents"]
    run = client.get_run(receipt["run_id"])
    assert run.info.status == "FINISHED"
    assert run.data.tags["workflow_id"] == export["workflow_id"]
    for path in files:
        recovered = client.download_artifacts(receipt["run_id"], path.name)
        assert Path(recovered).read_bytes() == path.read_bytes()
    print(
        f"workflow_id={export['workflow_id']} "
        f"run_id={receipt['run_id']} trace_id={receipt['trace_id']}"
    )
