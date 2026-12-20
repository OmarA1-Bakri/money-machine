"""Verify A08 completion across the runner, settlement and lease release boundary."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import event, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from money_machine.agents.base import AgentContext
from money_machine.agents.implementations import simulated_variant_builder
from money_machine.agents.implementations.simulated_variant_agent import SimulatedVariantBuildAgent
from money_machine.application.variant_build_dispatch import (
    VariantBuildDispatchError,
    VerifiedVariantBuildCompletion,
    verify_variant_build_completion,
)
from money_machine.application.variant_build_settlement import stage_variant_build_settlement
from money_machine.domain.enums import AgentRunStatus, JobStatus
from money_machine.domain.models.jobs import AgentResult
from money_machine.orchestration.leases import release_lease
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
        "replay",
        "running",
        "stale-time",
        "late-time",
        "early-release",
        "run-id",
        "competing-run",
        "wrong-attempt",
        "wrong-output",
        "build-id",
        "artifact-id",
        "id-type",
        "id-spelling",
        "mode",
        "extra-key",
        "qa-verdict",
        "stale-qa-prompt",
        "source-bytes",
        "manifest-bytes",
        "missing-link",
        "conflicting-link",
        "active-variant",
    ],
)
async def test_verify_released_variant_build_completion(
    scenario: str,
    verified_claim: VerifiedClaim,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, context, runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    agent = SimulatedVariantBuildAgent(
        verified=source, evidence_root=tmp_path, allowed_mode="simulation"
    )
    execute = agent.execute

    async def observe_completion(context: AgentContext) -> AgentResult:
        monkeypatch.setattr(
            simulated_variant_builder,
            "_observed_now",
            lambda: context.run_at + timedelta(microseconds=1),
        )
        return await execute(context)

    monkeypatch.setattr(agent, "execute", observe_completion)
    async with session_factory.begin() as session:
        result, receipt = await runner.execute(
            session,
            job=job,
            agent=agent,
            production=False,
            run_at=context.run_at,
            lease_owner=worker,
            simulation_terminal_fence=_fence(
                session=session, verified=source, job=job, worker=worker, evidence_root=tmp_path
            ),
        )
        assert receipt.status is AgentRunStatus.SUCCESS
        build = await stage_variant_build_settlement(
            session,
            job_id=job.job_id,
            worker_id=worker,
            attempt=job.attempt,
            verified=source,
            result=result,
            receipt=receipt,
            evidence_root=tmp_path,
        )
        released_at = receipt.completed_at + timedelta(microseconds=1)
        if scenario != "running":
            await release_lease(
                session,
                job_id=job.job_id,
                worker_id=worker,
                now=released_at,
                final_status=JobStatus.SUCCEEDED,
            )

    (artifact,) = build.artifacts
    payload: dict[str, object] = {
        "mode": "simulation",
        "agent_run_id": str(receipt.run_id),
        "build_result_id": str(build.result_id),
        "artifact_id": str(artifact.artifact_id),
    }
    occurred_at = released_at
    match scenario:
        case "stale-time":
            occurred_at = receipt.completed_at
        case "late-time":
            occurred_at += timedelta(microseconds=1)
        case "run-id":
            payload["agent_run_id"] = str(source.qa_run_id)
        case "build-id":
            payload["build_result_id"] = str(source.build.result_id)
        case "artifact-id":
            payload["artifact_id"] = str(uuid4())
        case "id-type":
            payload["agent_run_id"] = receipt.run_id
        case "id-spelling":
            payload["agent_run_id"] = receipt.run_id.hex
        case "mode":
            payload["mode"] = False
        case "extra-key":
            payload["product_id"] = str(source.product_id)
        case "source-bytes" | "manifest-bytes":
            path = (
                tmp_path / str(source.build_job_id) / "build-checkpoint.json"
                if scenario == "source-bytes"
                else Path(artifact.storage_reference)
            )
            path.write_bytes(path.read_bytes() + b" ")
        case (
            "early-release"
            | "wrong-attempt"
            | "competing-run"
            | "wrong-output"
            | "qa-verdict"
            | "missing-link"
            | "conflicting-link"
            | "active-variant"
        ):
            async with session_factory.begin() as session:
                if scenario in ("early-release", "wrong-attempt"):
                    saved_job = await session.get_one(t.Job, job.job_id)
                    if scenario == "early-release":
                        occurred_at = receipt.completed_at - timedelta(microseconds=1)
                        saved_job.updated_at = occurred_at
                    else:
                        saved_job.attempt += 1
                elif scenario in ("competing-run", "wrong-output"):
                    run = await session.get_one(t.AgentRun, receipt.run_id)
                    if scenario == "competing-run":
                        fields = {
                            attr.key: getattr(run, attr.key)
                            for attr in inspect(t.AgentRun).column_attrs
                            if attr.key != "id"
                        }
                        session.add(t.AgentRun(id=uuid4(), **fields))
                    else:
                        run.output = {**run.output, "inference_performed": 0}
                        flag_modified(run, "output")
                elif scenario == "qa-verdict":
                    verdict = await session.get_one(t.QaResult, source.qa_result_id)
                    verdict.checks = list(verdict.checks)[:-1]
                else:
                    variant = await session.scalar(select(t.ProductVariant).limit(1))
                    assert variant is not None
                    if scenario == "active-variant":
                        variant.active = True
                    else:
                        link = await session.scalar(
                            select(t.AssetLink).where(t.AssetLink.variant_id == variant.id)
                        )
                        assert link is not None
                        if scenario == "missing-link":
                            await session.delete(link)
                        else:
                            link.link_reference = "sha256:" + "0" * 64
        case "replay" | "running" | "stale-qa-prompt":
            pass
        case _:
            pytest.fail(f"unknown completion scenario {scenario}")

    evidence = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    async with session_factory.begin() as session:
        connection = await session.connection()

        def require_select(
            _connection: object, _cursor: object, statement: str, *_args: object
        ) -> None:
            assert statement.lstrip().upper().startswith("SELECT ")

        event.listen(connection.sync_connection, "before_cursor_execute", require_select)
        saved_job = await session.get_one(t.Job, job.job_id)
        if scenario in ("replay", "stale-qa-prompt"):
            expected = VerifiedVariantBuildCompletion(
                spec=source.spec,
                job_id=job.job_id,
                agent_run_id=receipt.run_id,
                build_result_id=build.result_id,
                artifact_id=artifact.artifact_id,
            )
            replays = 2 if scenario == "replay" else 1
            for _ in range(replays):
                assert (
                    await verify_variant_build_completion(
                        session,
                        job=saved_job,
                        payload=payload,
                        occurred_at=occurred_at,
                        evidence_root=tmp_path,
                    )
                    == expected
                )
            if scenario == "stale-qa-prompt":
                qa_run = await session.get_one(t.AgentRun, source.qa_run_id)
                cached_prompt = await session.get_one(t.PromptVersion, qa_run.prompt_version_id)
                old_version = cached_prompt.version
                async with session_factory.begin() as writer:
                    current_prompt = await writer.get_one(t.PromptVersion, cached_prompt.id)
                    # Version is outside the run's composite FK, so its pin stays intact.
                    current_prompt.version += 1
                assert cached_prompt.version == old_version
                with pytest.raises(VariantBuildDispatchError, match="configured A09 prompt"):
                    await verify_variant_build_completion(
                        session,
                        job=saved_job,
                        payload=payload,
                        occurred_at=occurred_at,
                        evidence_root=tmp_path,
                    )
                assert cached_prompt.version == old_version + 1
        else:
            with pytest.raises(VariantBuildDispatchError):
                await verify_variant_build_completion(
                    session,
                    job=saved_job,
                    payload=payload,
                    occurred_at=occurred_at,
                    evidence_root=tmp_path,
                )
        assert not session.new and not session.dirty and not session.deleted
    if scenario == "stale-qa-prompt":
        async with session_factory.begin() as fresh_session:
            connection = await fresh_session.connection()
            event.listen(connection.sync_connection, "before_cursor_execute", require_select)
            saved_job = await fresh_session.get_one(t.Job, job.job_id)
            with pytest.raises(VariantBuildDispatchError, match="configured A09 prompt"):
                await verify_variant_build_completion(
                    fresh_session,
                    job=saved_job,
                    payload=payload,
                    occurred_at=occurred_at,
                    evidence_root=tmp_path,
                )
            assert not fresh_session.new and not fresh_session.dirty and not fresh_session.deleted
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == evidence
