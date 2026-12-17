"""Recover one confirmed A05 result without loading an inference grant or provider."""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import UUID

from money_machine.config.runtime import load_runtime_settings
from money_machine.integrations.llm.inference_trace import InferenceTrace
from money_machine.orchestration.worker import recover_inference
from money_machine.persistence.database import create_engine, create_session_factory


async def recover(job_id: UUID, run_id: UUID) -> bool:
    trace = InferenceTrace(os.environ["MONEY_MACHINE_A05_MLFLOW_EXPERIMENT_ID"])
    uri = os.environ["MLFLOW_TRACKING_URI"]
    database = Path(uri.removeprefix("sqlite:///"))
    if (
        not trace.experiment_id.isdecimal()
        or not database.is_absolute()
        or database.resolve(strict=True) != database
        or not database.is_file()
        or database.parent.stat().st_mode & 0o077
        or uri != f"sqlite:///{database}"
        or any(c in uri for c in "?#%")
    ):
        raise ValueError("private MLflow database required")
    client = trace.client()
    experiment = client.get_experiment(trace.experiment_id)
    location = urlsplit(experiment.artifact_location)
    if (
        client.tracking_uri != uri
        or experiment.lifecycle_stage != "active"
        or location.scheme != "file"
        or location.netloc
        or location.query
        or location.fragment
        or not Path(unquote(location.path)).resolve().is_relative_to(database.parent)
    ):
        raise ValueError("private MLflow experiment required")
    engine = create_engine(load_runtime_settings().database)
    try:
        async with create_session_factory(engine).begin() as session:
            return await recover_inference(session, job_id, run_id, trace)
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_id", type=UUID)
    parser.add_argument("run_id", type=UUID)
    args = parser.parse_args(argv)
    try:
        return 0 if asyncio.run(recover(args.job_id, args.run_id)) else 1
    except Exception:
        print("A05 local recovery refused", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
