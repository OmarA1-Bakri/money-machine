"""Exercise A08 settlement inside the caller's fenced runner transaction."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from money_machine.agents.base import AgentContext
from money_machine.agents.implementations import simulated_variant_builder
from money_machine.agents.implementations.simulated_variant_agent import SimulatedVariantBuildAgent
from money_machine.application.variant_build_settlement import (
    VariantBuildSettlementError,
    stage_variant_build_settlement,
)
from money_machine.domain.enums import AgentRunStatus, JobStatus
from money_machine.domain.models.jobs import AgentResult
from money_machine.observability import agent_runs
from money_machine.persistence import tables as t
from tests.integration.test_simulated_qa_worker import claimed_qa as claimed_qa
from tests.integration.test_simulated_variant_agent import verified_claim as verified_claim
from tests.integration.test_variant_agent_runtime import (
    VerifiedClaim,
    _fence,  # pyright: ignore[reportPrivateUsage]
)
from tests.integration.test_variant_build_input import claimed_variant as claimed_variant


@pytest.mark.parametrize(
    "scenario",
    [
        "commit",
        "rollback",
        "wrong-attempt",
        "wrong-owner",
        "expired",
        "foreign-run",
        "failed-run",
        "input-hash",
        "output",
        "chronology",
        "tampered-source",
        "tampered-bytes",
        "foreign-build",
        "partial-replay",
        "broken-link-replay",
        "verified-link-replay",
        "link-timestamp-replay",
        "variant-timestamp-replay",
    ],
)
async def test_stage_variant_build_settlement(
    scenario: str,
    verified_claim: VerifiedClaim,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stages_rows = scenario in {"commit", "rollback"} or scenario.endswith("-replay")
    verified, context, runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    # Derive the completion from the actual observed start. This gives unequal
    # deterministic times and leaves runner completion sampling to the real runner.
    execute = agent.execute

    async def observe_completion(context: AgentContext) -> AgentResult:
        monkeypatch.setattr(
            simulated_variant_builder,
            "_observed_now",
            lambda: context.run_at + timedelta(microseconds=1),
        )
        return await execute(context)

    monkeypatch.setattr(agent, "execute", observe_completion)
    if scenario == "input-hash":
        # Start evidence is write-once. Inject the faulty observer hash before
        # it inserts the run while settlement retains the real hasher.
        def bad_input_hash(payload: object) -> str:
            return "0" * 64

        monkeypatch.setattr(agent_runs, "_hash_payload", bad_input_hash)
    async with session_factory() as session:
        result, receipt = await runner.execute(
            session,
            job=job,
            agent=agent,
            production=False,
            run_at=context.run_at,
            lease_owner=worker,
            simulation_terminal_fence=_fence(
                session=session,
                verified=verified,
                job=job,
                worker=worker,
                evidence_root=tmp_path,
            ),
        )
        assert result.status is receipt.status is AgentRunStatus.SUCCESS
        typed = agent.variant_build
        assert typed is not None
        assert receipt.started_at < typed.build.completed_at <= receipt.completed_at
        (artifact,) = result.artifacts
        run = await session.get_one(t.AgentRun, receipt.run_id)
        evidence_path = Path(artifact.storage_reference)
        evidence_bytes = evidence_path.read_bytes()

        async def stage(*, attempt: int = job.attempt, owner: str = worker) -> None:
            assert (
                await stage_variant_build_settlement(
                    session,
                    job_id=job.job_id,
                    worker_id=owner,
                    attempt=attempt,
                    verified=verified,
                    result=result,
                    receipt=receipt,
                    evidence_root=tmp_path,
                )
                == typed.build
            )

        match scenario:
            case "wrong-attempt" | "wrong-owner":
                with pytest.raises(VariantBuildSettlementError, match="lease"):
                    await stage(
                        attempt=job.attempt + (scenario == "wrong-attempt"),
                        owner="foreign-worker" if scenario == "wrong-owner" else worker,
                    )
            case "expired" | "foreign-run" | "failed-run" | "input-hash" | "output" | "chronology":
                if scenario == "expired":
                    saved_job = await session.get_one(t.Job, job.job_id)
                    saved_job.lease_expires_at = datetime.now(UTC)
                elif scenario == "foreign-run":
                    result = result.model_copy(update={"agent_run_id": verified.qa_run_id})
                elif scenario == "failed-run":
                    run.status = AgentRunStatus.FAILURE
                    run.error = {"code": "TEST_RUN_FAILED", "message": "fixture failure"}
                elif scenario == "input-hash":
                    assert run.input_hash == "0" * 64
                elif scenario == "output":
                    run.output = {**run.output, "inference_performed": 0}
                    flag_modified(run, "output")
                else:
                    run.completed_at = run.started_at
                    receipt = replace(receipt, completed_at=run.started_at)
                await session.flush()
                with pytest.raises(VariantBuildSettlementError):
                    await stage()
            case "tampered-source":
                checkpoint = tmp_path / str(verified.build_job_id) / "build-checkpoint.json"
                tampered = checkpoint.read_bytes() + b" "
                checkpoint.write_bytes(tampered)
                with pytest.raises(VariantBuildSettlementError, match="source evidence"):
                    await stage()
                assert checkpoint.read_bytes() == tampered
            case "tampered-bytes":
                manifest = Path(artifact.storage_reference)
                tampered = manifest.read_bytes() + b" "
                manifest.write_bytes(tampered)
                with pytest.raises(VariantBuildSettlementError, match="evidence"):
                    await stage()
                assert manifest.read_bytes() == tampered
            case "foreign-build":
                session.add(
                    t.NotionBuild(
                        id=uuid4(),
                        product_id=verified.product_id,
                        spec_id=verified.spec_id,
                        job_id=verified.build_job_id,
                        agent_run_id=verified.build_run_id,
                        build_kind="VARIANT",
                        build_version=typed.build.build_version,
                    )
                )
                await session.flush()
                with pytest.raises(VariantBuildSettlementError, match="settlement"):
                    await stage()
            case _ if stages_rows:
                await stage()
                if scenario.endswith("-replay"):
                    saved_link = (
                        await session.scalars(select(t.AssetLink).order_by(t.AssetLink.id))
                    ).first()
                    assert saved_link is not None and saved_link.variant_id is not None
                    variant = await session.get_one(t.ProductVariant, saved_link.variant_id)
                    match scenario:
                        case "partial-replay":
                            await session.delete(saved_link)
                        case "broken-link-replay":
                            saved_link.verification_result = "BROKEN"
                        case "verified-link-replay":
                            saved_link.verification_result = "VERIFIED"
                        case "link-timestamp-replay":
                            saved_link.verified_at = receipt.completed_at
                        case "variant-timestamp-replay":
                            variant.links_verified_at = receipt.completed_at
                        case _:
                            pytest.fail(f"unknown replay scenario {scenario}")
                    await session.flush()
                    expected_link = (saved_link.verification_result, saved_link.verified_at)
                    expected_timestamp = variant.links_verified_at
                    with pytest.raises(VariantBuildSettlementError, match="settlement"):
                        await stage()
                    assert not session.new and not session.dirty and not session.deleted
                    assert variant.links_verified_at == expected_timestamp
                    if scenario == "partial-replay":
                        assert await session.get(t.AssetLink, saved_link.id) is None
                    else:
                        assert (
                            saved_link.verification_result,
                            saved_link.verified_at,
                        ) == expected_link
                else:
                    await stage()
                assert evidence_path.read_bytes() == evidence_bytes
            case _:
                pytest.fail(f"unknown settlement scenario {scenario}")

        if not stages_rows:
            assert await session.get(t.NotionBuild, typed.build.result_id) is None
            assert await session.get(t.Artifact, artifact.artifact_id) is None
            assert await session.scalar(select(t.ProductVariant.id).limit(1)) is None
            assert await session.scalar(select(t.AssetLink.id).limit(1)) is None

        async with session_factory() as independent:
            assert await independent.get(t.AgentRun, receipt.run_id) is None
            assert await independent.get(t.NotionBuild, typed.build.result_id) is None
            assert await independent.get(t.Artifact, artifact.artifact_id) is None
            assert await independent.scalar(select(t.ProductVariant.id).limit(1)) is None
            assert await independent.scalar(select(t.AssetLink.id).limit(1)) is None
        if scenario == "commit":
            await session.commit()
        else:
            await session.rollback()

    async with session_factory() as session:
        saved_job = await session.get_one(t.Job, job.job_id)
        assert (saved_job.status, saved_job.lease_owner, saved_job.attempt) == (
            JobStatus.RUNNING,
            worker,
            job.attempt,
        )
        assert await session.scalar(select(t.Event.id).where(t.Event.job_id == job.job_id)) is None
        assert (
            await session.scalar(select(t.Job.id).where(t.Job.job_type == "VariantPublishJob"))
            is None
        )
        assert await session.get(t.NotionBuild, verified.build.result_id) is not None
        assert await session.get(t.QaResult, verified.qa_result_id) is not None
        saved_run = await session.get(t.AgentRun, receipt.run_id)
        build = await session.get(t.NotionBuild, typed.build.result_id)
        manifest = await session.get(t.Artifact, artifact.artifact_id)
        rows = (await session.scalars(select(t.ProductVariant))).all()
        links = (await session.scalars(select(t.AssetLink))).all()
        if scenario != "commit":
            assert saved_run is build is manifest is None
            assert not rows and not links
            return
        assert saved_run is not None and build is not None and manifest is not None
        assert build.job_id == manifest.producing_job_id == job.job_id
        assert (
            build.agent_run_id == manifest.producing_agent_run_id == saved_run.id == receipt.run_id
        )
        assert build.build_kind == "VARIANT"
        assert build.created_at == saved_run.started_at == receipt.started_at
        assert build.completed_at == manifest.created_at == typed.build.completed_at
        assert manifest.sha256 == artifact.sha256
        assert len(rows) == len(links) == len(typed.variants)
        by_name = {row.variant_name: row for row in rows}
        by_variant = {link.variant_id: link for link in links}
        for variant in typed.variants:
            row = by_name[variant.name]
            link = by_variant[row.id]
            assert row.spec_id == verified.spec_id and row.product_id == verified.product_id
            assert not row.active and row.links_verified_at is None
            assert row.duplicate_as_template_enabled and row.search_indexing_disabled
            assert link.asset_id is None
            assert link.link_role == "simulation_variant_delivery"
            assert link.verification_result == "UNKNOWN" and link.verified_at is None
            assert (
                link.link_reference == "sha256:" + sha256(variant.secret_link.encode()).hexdigest()
            )
            assert variant.secret_link not in json.dumps(saved_run.output)
        assert (
            await stage_variant_build_settlement(
                session,
                job_id=job.job_id,
                worker_id=worker,
                attempt=job.attempt,
                verified=verified,
                result=result,
                receipt=receipt,
                evidence_root=tmp_path,
            )
            == typed.build
        )
        assert not session.new and not session.dirty and not session.deleted
        assert evidence_path.read_bytes() == evidence_bytes
