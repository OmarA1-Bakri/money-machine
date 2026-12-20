import json
import os
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

ROOT = Path(__file__).parents[2]
GRANT_PATH = "/run/money-machine/a05-grants"
TRACE_PATH = "/var/lib/money-machine/a05-mlflow"


@pytest.fixture
def inference_env(tmp_path: Path) -> dict[str, str]:
    return {
        **{key: value for key, value in os.environ.items() if not key.startswith("COMPOSE_")},
        "COMPOSE_DISABLE_ENV_FILE": "1",
        "POSTGRES_DB": "a05_contract",
        "POSTGRES_USER": "a05_contract",
        "POSTGRES_PASSWORD": "synthetic-db-password",
        "CONSOLE_HOST": "console.example.test",
        "CONSOLE_PASSWORD_HASH": "$2a$14$" + "A" * 53,
        "MONEY_MACHINE_A05_GRANT_DIRECTORY": str(tmp_path / "grants"),
        "MONEY_MACHINE_A05_MLFLOW_DIRECTORY": str(tmp_path / "mlflow"),
        "MONEY_MACHINE_A05_OWNER_PUBLIC_KEY": "00" * 32,
        "MONEY_MACHINE_A05_OPENAI_PROJECT": "proj_contract",
        "MONEY_MACHINE_A05_OPENAI_MODEL": "contract-model",
        "MONEY_MACHINE_A05_OPENAI_API_KEY": "synthetic-scoped-key",
        "MONEY_MACHINE_A05_MLFLOW_EXPERIMENT_ID": "42",
        "OPENAI_API_KEY": "synthetic-unscoped-key",
        "MLFLOW_TRACKING_URI": "https://trace.example.test",
    }


def _config(
    environment: dict[str, str], *, overlay: bool = True, profile: bool = False
) -> dict[str, Any]:
    args = ["docker", "compose", "-f", "compose.prod.yaml"]
    if overlay:
        args.extend(("-f", "compose.inference.yaml"))
    args.extend(("--profile", "ingress"))
    if profile:
        args.extend(("--profile", "a05-inference"))
    args.extend(("config", "--no-path-resolution", "--format", "json"))
    if "WSL_DISTRO_NAME" in environment:
        environment = {
            **environment,
            "WSLENV": ":".join(
                key
                for key in environment
                if key.startswith(("MONEY_MACHINE_A05_", "POSTGRES_", "CONSOLE_", "COMPOSE_"))
            ),
        }
    try:
        result = subprocess.run(
            args, cwd=ROOT, env=environment, capture_output=True, check=True, text=True
        )
    except FileNotFoundError as error:
        pytest.skip(f"Docker Compose CLI unavailable: {error}")
    return cast(dict[str, Any], json.loads(result.stdout))


def test_inference_overlay_leaves_production_services_unchanged(
    inference_env: dict[str, str],
) -> None:
    base = _config(inference_env, overlay=False)
    default = _config(inference_env)
    opted_in = _config(inference_env, profile=True)
    assert default["services"] == base["services"]
    assert default["networks"] == opted_in["networks"] == base["networks"]
    assert default["volumes"] == opted_in["volumes"] == base["volumes"]
    assert set(opted_in["services"]) == {*base["services"], "a05-inference"}
    assert all(opted_in["services"][name] == service for name, service in base["services"].items())


@pytest.mark.parametrize("target", [GRANT_PATH, TRACE_PATH])
def test_inference_bind_explicitly_disables_host_path_creation(target: str) -> None:
    overlay = yaml.safe_load((ROOT / "compose.inference.yaml").read_text(encoding="utf-8"))
    volumes = cast(list[dict[str, Any]], overlay["services"]["a05-inference"]["volumes"])
    (mount,) = [volume for volume in volumes if volume["target"] == target]
    assert mount["type"] == "bind"
    assert mount["bind"]["create_host_path"] is False


def _assert_rendered_bind_disables_host_path_creation(mount: dict[str, Any]) -> None:
    # Compose can omit false values, including the resulting empty bind object.
    assert mount.get("bind", {}).get("create_host_path", False) is False, mount


@pytest.mark.parametrize("mount", [{}, {"bind": {}}, {"bind": {"create_host_path": False}}])
def test_rendered_bind_allows_omitted_false(mount: dict[str, Any]) -> None:
    _assert_rendered_bind_disables_host_path_creation(mount)


def test_rendered_bind_rejects_host_path_creation() -> None:
    with pytest.raises(AssertionError, match="create_host_path"):
        _assert_rendered_bind_disables_host_path_creation({"bind": {"create_host_path": True}})


def test_inference_service_requires_explicit_job_and_scopes_configuration(
    inference_env: dict[str, str],
) -> None:
    services = _config(inference_env, profile=True)["services"]
    inference = services["a05-inference"]
    worker = services["worker"]
    assert inference["entrypoint"] == ["python", "-m", "money_machine.cli.inference"]
    assert inference["command"] == []
    assert inference["profiles"] == ["a05-inference"]
    assert inference["scale"] == 0
    assert inference["restart"] == "no"
    assert not inference.get("ports")
    for key in ("image", "build", "pull_policy", "depends_on", "networks", "expose"):
        assert inference.get(key) == worker.get(key), key

    scoped_names = (
        "MONEY_MACHINE_A05_OWNER_PUBLIC_KEY",
        "MONEY_MACHINE_A05_OPENAI_PROJECT",
        "MONEY_MACHINE_A05_OPENAI_MODEL",
        "MONEY_MACHINE_A05_OPENAI_API_KEY",
        "MONEY_MACHINE_A05_MLFLOW_EXPERIMENT_ID",
    )
    assert inference["environment"] == {
        **worker["environment"],
        **{name: inference_env[name] for name in scoped_names},
        "MONEY_MACHINE_A05_GRANT_DIRECTORY": GRANT_PATH,
        "MLFLOW_TRACKING_URI": f"sqlite:///{TRACE_PATH}/tracking.sqlite3",
        "MLFLOW_DISABLE_TELEMETRY": "true",
        "MLFLOW_ENABLE_OTLP_EXPORTER": "false",
        "MLFLOW_ENABLE_ASYNC_TRACE_LOGGING": "false",
    }

    mounts = {volume["target"]: volume for volume in inference["volumes"]}
    assert mounts.pop("/app/runtime/artifacts") == worker["volumes"][0]
    assert set(mounts) == {GRANT_PATH, TRACE_PATH}
    for target, setting in (
        (GRANT_PATH, "MONEY_MACHINE_A05_GRANT_DIRECTORY"),
        (TRACE_PATH, "MONEY_MACHINE_A05_MLFLOW_DIRECTORY"),
    ):
        mount = mounts[target]
        assert mount["type"] == "bind"
        assert Path(mount["source"]) == Path(inference_env[setting])
        _assert_rendered_bind_disables_host_path_creation(mount)
        assert mount.get("read_only", False) is (target == GRANT_PATH)
