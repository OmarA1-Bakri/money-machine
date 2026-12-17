"""Verify released A08 variant completion from persisted evidence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from money_machine.application.build_dispatch import strict_json_equal
from money_machine.application.build_settlement import BuildSettlementError
from money_machine.application.variant_build_input import (
    _load_variant_build_input,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.application.variant_build_settlement import (
    _check_variant_settlement,  # pyright: ignore[reportPrivateUsage]
    _parse_build,  # pyright: ignore[reportPrivateUsage]
    _verify_saved_run,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.domain.enums import AutonomyMode
from money_machine.persistence import tables as t

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.domain.models.product_spec import ProductSpec


class VariantBuildDispatchError(BuildSettlementError):
    """The released simulation A08 job has no exact completion proof."""


@dataclass(frozen=True, slots=True)
class VerifiedVariantBuildCompletion:
    """The product specification and persisted identities authorized by A08."""

    spec: ProductSpec
    job_id: UUID
    agent_run_id: UUID
    build_result_id: UUID
    artifact_id: UUID


async def verify_variant_build_completion(
    session: AsyncSession,
    *,
    job: t.Job,
    payload: dict[str, object],
    occurred_at: datetime,
    evidence_root: Path,
) -> VerifiedVariantBuildCompletion:
    """Read the released A08 proof using the QA verifier's transaction-scoped source locks."""
    if occurred_at.utcoffset() is None:
        raise VariantBuildDispatchError("variant completion requires an aware release timestamp")
    run_id_value = payload.get("agent_run_id")
    if type(run_id_value) is not str:
        raise VariantBuildDispatchError("variant completion requires a canonical A08 run ID")
    try:
        run_id = UUID(run_id_value)
    except ValueError:
        raise VariantBuildDispatchError(
            "variant completion requires a canonical A08 run ID"
        ) from None

    try:
        with session.no_autoflush:
            source = await _load_variant_build_input(
                session, job=job, evidence_root=evidence_root, released_at=occurred_at
            )
            run = await session.get(t.AgentRun, run_id, populate_existing=True)
            if run is None:
                raise VariantBuildDispatchError("variant completion requires its persisted A08 run")
            await _verify_saved_run(session, job, run)
            build = _parse_build(run, occurred_at)
            if len(build.artifacts) != 1:
                raise VariantBuildDispatchError("variant completion requires its single manifest")
            (artifact,) = build.artifacts
            expected = {
                "mode": AutonomyMode.SIMULATION.value,
                "agent_run_id": str(run.id),
                "build_result_id": str(build.result_id),
                "artifact_id": str(artifact.artifact_id),
            }
            if not strict_json_equal(payload, expected):
                raise VariantBuildDispatchError("variant completion requires its exact A08 payload")
            replay, _, _ = await _check_variant_settlement(
                session, job=job, source=source, run=run, build=build, evidence_root=evidence_root
            )
            if not replay:
                raise VariantBuildDispatchError(
                    "variant completion requires a persisted settlement"
                )
    except VariantBuildDispatchError:
        raise
    except BuildSettlementError as error:
        raise VariantBuildDispatchError(str(error)) from error

    return VerifiedVariantBuildCompletion(
        spec=source.spec,
        job_id=job.id,
        agent_run_id=run.id,
        build_result_id=build.result_id,
        artifact_id=artifact.artifact_id,
    )
