"""Exercise the deploy script with a private command recorder."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
UPDATE_SCRIPT = ROOT / "infra/deploy/update.sh"
CADDYFILE = ROOT / "infra/caddy/Caddyfile"
COMPOSE = "compose --project-directory " + str(ROOT) + " -f " + str(ROOT / "compose.prod.yaml")
DEPLOY = COMPOSE + " --profile ingress"
RunUpdate = Callable[..., tuple[subprocess.CompletedProcess[str], list[str]]]

pytestmark = pytest.mark.skipif(os.name == "nt", reason="deployment targets a POSIX shell")


@pytest.fixture
def run_update(tmp_path: Path) -> RunUpdate:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.txt"
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n'
        'case "$*" in *"$FAIL_COMMAND"*) test -z "$FAIL_COMMAND" || exit 41;; esac\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)

    def run(
        *args: str, fail: str = "", **overrides: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        environment = {
            "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
            "CALLS": str(calls),
            "FAIL_COMMAND": fail,
            "POSTGRES_PASSWORD": "synthetic-db-password",
            "CONSOLE_HOST": "console.example.test",
            "CONSOLE_PASSWORD_HASH": "$2a$14$" + "A" * 53,
            **overrides,
        }
        result = subprocess.run(
            ["sh", str(UPDATE_SCRIPT), *args],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        return result, calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []

    return run


@pytest.mark.parametrize("args", [(), ("deploy",), ("deploy", "--unexpected")])
def test_update_refuses_default_or_unconfirmed_deploy(
    run_update: RunUpdate, args: tuple[str, ...]
) -> None:
    result, calls = run_update(*args)
    assert result.returncode == 78
    assert calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("POSTGRES_PASSWORD", ""),
        ("CONSOLE_HOST", ""),
        ("CONSOLE_HOST", "http://console.example.test"),
        ("CONSOLE_HOST", "console.example.test\n:80"),
        ("CONSOLE_PASSWORD_HASH", ""),
        ("CONSOLE_PASSWORD_HASH", "plaintext"),
        ("CONSOLE_PASSWORD_HASH", "$2a$14$" + "A" * 53 + "\n"),
    ],
)
def test_bad_configuration_refuses_before_docker(
    run_update: RunUpdate, field: str, value: str
) -> None:
    result, calls = run_update("preflight", **{field: value})
    assert result.returncode == 78
    assert field in result.stderr
    assert calls == []


def test_preflight_only_validates_configuration(run_update: RunUpdate) -> None:
    result, calls = run_update("preflight")
    assert result.returncode == 0, result.stderr
    assert calls == [f"{DEPLOY} config --quiet"]


@pytest.mark.parametrize("command", ["serve-console", "validate-console"])
def test_proxy_entrypoint_refuses_missing_credentials(run_update: RunUpdate, command: str) -> None:
    result, calls = run_update(command, CONSOLE_PASSWORD_HASH="")
    assert result.returncode == 78
    assert "CONSOLE_PASSWORD_HASH" in result.stderr
    assert calls == []


def test_deploy_checks_candidate_before_stopping_the_previous_services(
    run_update: RunUpdate,
) -> None:
    result, calls = run_update("deploy", "--recovery-verified")
    assert result.returncode == 0, result.stderr
    assert calls == [
        f"{DEPLOY} config --quiet",
        f"{DEPLOY} run --rm --no-deps caddy validate-console",
        f"{DEPLOY} build api web",
        f"{DEPLOY} stop caddy web api scheduler worker",
        f"{DEPLOY} up --no-build --wait --wait-timeout 180 caddy",
    ]


@pytest.mark.parametrize(
    ("fail", "count"),
    [
        ("config --quiet", 1),
        ("validate-console", 2),
        ("build api web", 3),
        (" stop ", 4),
        (" up ", 5),
    ],
)
def test_deploy_halts_on_first_failure(run_update: RunUpdate, fail: str, count: int) -> None:
    result, calls = run_update("deploy", "--recovery-verified", fail=fail)
    assert result.returncode == 41
    assert len(calls) == count
    assert fail in calls[-1]


def test_caddy_requires_authentication_for_the_entire_https_console() -> None:
    config = CADDYFILE.read_text(encoding="utf-8")
    assert "https://{$CONSOLE_HOST}" in config
    assert "basic_auth {" in config
    assert "operator {$CONSOLE_PASSWORD_HASH}" in config
    assert "reverse_proxy web:3000" in config
    assert "header_up -Authorization" in config
    assert "reverse_proxy api:" not in config
    assert "auto_https disable_redirects" in config
