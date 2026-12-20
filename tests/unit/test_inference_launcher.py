"""Exercise launcher authority with a disposable signing key and no provider access."""

from __future__ import annotations

import json
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from money_machine.application import inference_grant_reader
from money_machine.application.inference_authorization import InferenceGrant
from money_machine.application.inference_grant_reader import SignedInferenceGrantReader
from money_machine.cli import inference
from money_machine.config.inference import load_inference_settings
from money_machine.config.runtime import load_runtime_settings


def grant_fixture() -> InferenceGrant:
    now = datetime.now(UTC)
    return InferenceGrant(
        grant_id=uuid4(),
        job_id=uuid4(),
        workflow_id=uuid4(),
        shop_id=uuid4(),
        project="proj_test",
        model="synthetic-model",
        mode="live",
        input_sha256="1" * 64,
        prompt_sha256="2" * 64,
        valid_from=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=1),
        budget_microusd=200,
        context_tokens=100,
        max_completion_tokens=50,
        input_microusd_per_token=1,
        output_microusd_per_token=2,
    )


def write_grant(directory: Path, key: Ed25519PrivateKey, grant: InferenceGrant) -> Path:
    payload = grant.model_dump_json().encode()
    signature = key.sign(b"money-machine:a05:inference-grant:v1\x00" + payload)
    directory.mkdir(exist_ok=True)
    directory.chmod(0o700)
    path = directory / "active-grant.json"
    if path.exists():
        path.chmod(0o600)
    path.write_text(
        json.dumps(
            {"payload": b64encode(payload).decode(), "signature": b64encode(signature).decode()}
        ),
        encoding="utf-8",
    )
    path.chmod(0o400)
    directory.chmod(0o500)
    return path


def revoke_grant(path: Path) -> None:
    path.parent.chmod(0o700)
    path.unlink()
    path.parent.chmod(0o500)


def mock_read_only_mount(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    def fixture_mount(path: Path) -> bool:
        return path == directory

    monkeypatch.setattr(inference_grant_reader, "_is_read_only_mount", fixture_mount)


def launcher_env(directory: Path, key: Ed25519PrivateKey, trace_root: Path) -> dict[str, str]:
    trace_root.mkdir(mode=0o700)
    return {
        "APP_ENV": "production",
        "MONEY_MACHINE_DATABASE_URL": "postgresql+asyncpg://synthetic@127.0.0.1/synthetic",
        "MONEY_MACHINE_A05_GRANT_DIRECTORY": str(directory),
        "MONEY_MACHINE_A05_OWNER_PUBLIC_KEY": key.public_key().public_bytes_raw().hex(),
        "MONEY_MACHINE_A05_OPENAI_PROJECT": "proj_test",
        "MONEY_MACHINE_A05_OPENAI_MODEL": "synthetic-model",
        "MONEY_MACHINE_A05_OPENAI_API_KEY": "synthetic",
        "MONEY_MACHINE_A05_MLFLOW_EXPERIMENT_ID": "1",
        "MLFLOW_TRACKING_URI": f"sqlite:///{trace_root / 'tracking.sqlite3'}",
        "MLFLOW_DISABLE_TELEMETRY": "true",
        "MLFLOW_ENABLE_OTLP_EXPORTER": "false",
        "MLFLOW_ENABLE_ASYNC_TRACE_LOGGING": "false",
    }


@pytest.mark.parametrize(
    "reason",
    [
        "missing",
        "expired",
        "future",
        "tampered",
        "malformed",
        "wrong_key",
        "wrong_job",
        "wrong_project",
        "wrong_model",
        "wrong_mode",
        "unprotected_mount",
        "writable",
    ],
)
def test_untrusted_authority_refuses_dispatch(tmp_path, monkeypatch, capsys, reason):
    directory = tmp_path / "authority"
    if reason != "unprotected_mount":
        mock_read_only_mount(monkeypatch, directory)
    key = Ed25519PrivateKey.generate()
    grant = grant_fixture()
    job_id = grant.job_id
    if reason == "expired":
        grant = grant.model_copy(update={"expires_at": grant.valid_from + timedelta(seconds=1)})
    if reason == "future":
        grant = grant.model_copy(update={"valid_from": grant.expires_at - timedelta(seconds=1)})
    if reason == "wrong_job":
        job_id = uuid4()
    mismatch = {
        "wrong_project": {"project": "proj_other"},
        "wrong_model": {"model": "other-model"},
        "wrong_mode": {"mode": "simulation"},
    }
    if reason in mismatch:
        grant = grant.model_copy(update=mismatch[reason])
    if reason != "missing":
        path = write_grant(directory, key, grant)
        if reason == "tampered":
            tampered = json.loads(path.read_text(encoding="utf-8"))
            tampered["payload"] = b64encode(
                grant.model_copy(update={"budget_microusd": 500}).model_dump_json().encode()
            ).decode()
            path.chmod(0o600)
            path.write_text(json.dumps(tampered), encoding="utf-8")
            path.chmod(0o400)
        if reason == "malformed":
            path.chmod(0o600)
            path.write_text("invalid grant", encoding="utf-8")
            path.chmod(0o400)
        if reason == "writable":
            directory.chmod(0o700)
    env = launcher_env(
        directory,
        Ed25519PrivateKey.generate() if reason == "wrong_key" else key,
        tmp_path / "mlflow",
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    def unexpected(**kwargs):
        pytest.fail("worker must not start")

    monkeypatch.setattr(inference.worker, "main", unexpected)
    assert inference.main([str(job_id)]) == 78
    assert "A05 inference preflight refused" in capsys.readouterr().err


def test_grant_and_revocation_are_read_from_disk_every_time(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    grant = grant_fixture()
    directory = tmp_path / "authority"
    mock_read_only_mount(monkeypatch, directory)
    path = write_grant(directory, key, grant)
    reader = SignedInferenceGrantReader(directory, key.public_key())
    assert reader(grant.job_id) == grant
    assert reader(UUID(int=0)) is None
    revoke_grant(path)
    assert reader(grant.job_id) is None


@pytest.mark.parametrize(
    "name,value",
    [
        ("APP_ENV", "test"),
        ("APP_ENV", "development"),
        ("MONEY_MACHINE_A05_OPENAI_API_KEY", ""),
        ("MLFLOW_TRACKING_URI", "https://example.test"),
    ],
)
def test_inference_settings_reject_nonproduction_or_incomplete_config(tmp_path, name, value):
    env = launcher_env(tmp_path / "authority", Ed25519PrivateKey.generate(), tmp_path / "mlflow")
    env[name] = value
    env["MONEY_MACHINE_LLM_API_KEY"] = "ordinary-credential"
    with pytest.raises(ValueError):
        load_inference_settings(env)


def test_only_explicit_a05_settings_enable_llm_mode(tmp_path):
    env = launcher_env(tmp_path / "authority", Ed25519PrivateKey.generate(), tmp_path / "mlflow")
    default = load_runtime_settings(env)
    scoped = load_inference_settings(env).runtime
    default_llm = default.provider("llm")
    scoped_llm = scoped.provider("llm")
    assert default_llm and default_llm.effect_mode == "simulation"
    assert scoped_llm and scoped_llm.effect_mode == "live"
    assert all(
        provider.effect_mode == "simulation"
        for provider in scoped.providers
        if provider.name != "llm"
    )
