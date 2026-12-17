"""Compose and run one existing durable A05 job."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import UUID

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from money_machine.application.inference_authorization import current_grant
from money_machine.application.inference_grant_reader import SignedInferenceGrantReader
from money_machine.application.product_inference import InferenceRuntime
from money_machine.config.inference import InferenceSettings, load_inference_settings
from money_machine.integrations.llm.inference_trace import InferenceTrace
from money_machine.orchestration import worker
from money_machine.orchestration._foundation import EXIT_UNAVAILABLE


def _verify_trace(trace: InferenceTrace, settings: InferenceSettings) -> None:
    import mlflow

    database = settings.tracking_database
    root = database.parent
    if (
        database.resolve(strict=True) != database
        or not database.is_file()
        or root.stat().st_mode & 0o077
        or mlflow.get_tracking_uri() != settings.tracking_uri
    ):
        raise ValueError("A05 inference requires a private persistent MLflow database")
    experiment = trace.client().get_experiment(trace.experiment_id)
    location = urlsplit(experiment.artifact_location)
    artifact_path = Path(unquote(location.path))
    if (
        experiment.lifecycle_stage != "active"
        or location.scheme != "file"
        or location.netloc
        or location.query
        or location.fragment
        or not artifact_path.is_absolute()
        or not artifact_path.resolve().is_relative_to(root)
    ):
        raise ValueError("A05 inference requires a private active MLflow experiment")


def build_runtime(
    job_id: UUID, settings: InferenceSettings, *, transport: httpx.MockTransport | None = None
) -> InferenceRuntime:
    reader = SignedInferenceGrantReader(
        settings.grant_directory, Ed25519PublicKey.from_public_bytes(settings.owner_public_key)
    )
    trace = InferenceTrace(settings.experiment_id)
    runtime = InferenceRuntime(
        job_id, settings.runtime, reader, settings.project, settings.model, trace, transport
    )
    runtime.provider(current_grant(reader, job_id))
    _verify_trace(trace, settings)
    return runtime


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_id", type=UUID, help="UUID of the existing A05 ProductStrategyJob")
    args = parser.parse_args(argv)
    try:
        runtime = build_runtime(args.job_id, load_inference_settings())
    except Exception as error:
        print(f"A05 inference preflight refused ({type(error).__name__})", file=sys.stderr)
        return EXIT_UNAVAILABLE
    return worker.main(inference=runtime)


if __name__ == "__main__":
    sys.exit(main())
