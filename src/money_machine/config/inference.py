"""Settings for the explicit one-job A05 launcher."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from money_machine.config.runtime import (
    ProviderSettings,
    RuntimeSettings,
    RuntimeSettingsError,
    Secret,
    load_runtime_settings,
)
from money_machine.config.settings import RuntimeEnvironment


@dataclass(frozen=True)
class InferenceSettings:
    runtime: RuntimeSettings
    grant_directory: Path
    owner_public_key: bytes
    project: str
    model: str
    tracking_uri: str
    tracking_database: Path
    experiment_id: str


def _required(source: Mapping[str, str], name: str) -> str:
    value = source.get(name, "").strip()
    if not value:
        raise RuntimeSettingsError(f"{name} is required for A05 inference")
    return value


def load_inference_settings(environ: Mapping[str, str] | None = None) -> InferenceSettings:
    source = os.environ if environ is None else environ
    runtime = load_runtime_settings(source)
    if runtime.environment is not RuntimeEnvironment.PRODUCTION:
        raise RuntimeSettingsError("A05 inference requires production settings")

    grant_directory = Path(_required(source, "MONEY_MACHINE_A05_GRANT_DIRECTORY"))
    key = _required(source, "MONEY_MACHINE_A05_OWNER_PUBLIC_KEY")
    project = _required(source, "MONEY_MACHINE_A05_OPENAI_PROJECT")
    model = _required(source, "MONEY_MACHINE_A05_OPENAI_MODEL")
    api_key = _required(source, "MONEY_MACHINE_A05_OPENAI_API_KEY")
    experiment_id = _required(source, "MONEY_MACHINE_A05_MLFLOW_EXPERIMENT_ID")
    tracking_uri = _required(source, "MLFLOW_TRACKING_URI")
    tracking_database = Path(tracking_uri.removeprefix("sqlite:///"))
    if (
        not grant_directory.is_absolute()
        or not re.fullmatch(r"[0-9a-fA-F]{64}", key)
        or not re.fullmatch(r"proj_[a-zA-Z0-9_-]{1,100}", project)
        or not re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", model)
        or not re.fullmatch(r"[0-9]+", experiment_id)
        or not tracking_database.is_absolute()
        or tracking_uri != f"sqlite:///{tracking_database}"
        or tracking_uri.startswith("sqlite://///")
        or any(character in tracking_uri for character in "?#%")
        or source.get("MLFLOW_DISABLE_TELEMETRY") != "true"
        or source.get("MLFLOW_ENABLE_OTLP_EXPORTER", "false") != "false"
        or source.get("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false") != "false"
    ):
        raise RuntimeSettingsError("invalid A05 inference settings")

    llm = ProviderSettings(name="llm", api_key=Secret(api_key), effect_mode="live")
    scoped_runtime = RuntimeSettings(
        environment=runtime.environment,
        database=runtime.database,
        api=runtime.api,
        worker=runtime.worker,
        scheduler=runtime.scheduler,
        storage=runtime.storage,
        providers=(llm, *(p for p in runtime.providers if p.name != llm.name)),
    )
    return InferenceSettings(
        scoped_runtime,
        grant_directory,
        bytes.fromhex(key),
        project,
        model,
        tracking_uri,
        tracking_database,
        experiment_id,
    )
