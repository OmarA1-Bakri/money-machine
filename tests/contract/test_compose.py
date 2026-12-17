import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).parents[2]
DATABASE_SERVICES = ("postgres", "api", "worker", "scheduler")
COMPOSE_TEXT = (ROOT / "compose.yaml").read_text(encoding="utf-8")
PRODUCTION_COMPOSE_TEXT = (ROOT / "compose.prod.yaml").read_text(encoding="utf-8")


def _service_block(service_name: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(service_name)}:\n"
        r"(?P<body>.*?)(?=^  [a-z][a-z0-9_-]*:\n|^volumes:\n|\Z)",
        COMPOSE_TEXT,
    )
    assert match is not None, f"missing Compose service: {service_name}"
    return match.group("body")


def _production_service_block(service_name: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(service_name)}:\n"
        r"(?P<body>.*?)(?=^  [a-z][a-z0-9_-]*:\n|^volumes:\n|\Z)",
        PRODUCTION_COMPOSE_TEXT,
    )
    assert match is not None, f"missing production Compose service: {service_name}"
    return match.group("body")


def _compose_config(
    environment: dict[str, str],
    *,
    compose_file: str = "compose.yaml",
    profiles: tuple[str, ...] = (),
) -> dict[str, Any]:
    process_environment = {
        name: value for name, value in os.environ.items() if not name.startswith("COMPOSE_")
    }
    # The contract test must not inherit a developer DATABASE_URL or repo-local
    # .env file; both would mask the nested defaults this test is proving.
    overrides = {
        **environment,
        "COMPOSE_DISABLE_ENV_FILE": "1",
        "DATABASE_URL": "",
        "DATABASE_PASSWORD": "",
    }
    process_environment.update(overrides)
    if "WSL_DISTRO_NAME" in process_environment:
        process_environment["WSLENV"] = ":".join(overrides)
    try:
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                compose_file,
                *(arg for profile in profiles for arg in ("--profile", profile)),
                "config",
                "--no-path-resolution",
                "--format",
                "json",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            env=process_environment,
            text=True,
        )
    except OSError as error:
        pytest.skip(f"Docker Compose CLI unavailable: {error}")
    return cast(dict[str, Any], json.loads(result.stdout))


def test_compose_declares_truthful_foundation_services() -> None:
    services_section = COMPOSE_TEXT.split("services:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    services = set(re.findall(r"^  ([a-z][a-z0-9_-]*):$", services_section, re.MULTILINE))

    assert services == {"api", "postgres", "scheduler", "web", "worker"}
    assert "healthcheck:" in _service_block("postgres")
    assert 'restart: "no"' in _service_block("worker")
    assert 'restart: "no"' in _service_block("scheduler")


def test_production_compose_keeps_uncommissioned_processes_fail_closed() -> None:
    assert 'restart: "no"' in _production_service_block("worker")
    assert 'restart: "no"' in _production_service_block("scheduler")


def test_production_compose_cli_resolves_private_service_configuration() -> None:
    environment = {
        "POSTGRES_DB": "money_machine",
        "POSTGRES_USER": "money_machine",
        "POSTGRES_PASSWORD": "ci-validation-only",
        "CONSOLE_HOST": "console.example.test",
        "CONSOLE_PASSWORD_HASH": "$2a$14$" + "A" * 53,
    }
    default_config = _compose_config(environment, compose_file="compose.prod.yaml")
    assert set(default_config["services"]) == {
        "api",
        "migrate",
        "postgres",
        "scheduler",
        "web",
        "worker",
    }

    config = _compose_config(
        environment,
        compose_file="compose.prod.yaml",
        profiles=("ingress",),
    )
    services = cast(dict[str, dict[str, Any]], config["services"])
    assert set(services) == {"api", "caddy", "migrate", "postgres", "scheduler", "web", "worker"}

    dockerfiles = {
        "api": "infra/docker/api.Dockerfile",
        "migrate": "infra/docker/api.Dockerfile",
        "scheduler": "infra/docker/api.Dockerfile",
        "web": "infra/docker/web.Dockerfile",
        "worker": "infra/docker/api.Dockerfile",
    }
    for service_name, dockerfile in dockerfiles.items():
        build = services[service_name]["build"]
        assert build["context"] == ".", service_name
        assert build["dockerfile"] == dockerfile, service_name
        assert (ROOT / dockerfile).is_file(), dockerfile

    for service_name, service in services.items():
        assert service.get("network_mode") != "host", service_name
        if service_name != "caddy":
            assert not service.get("ports"), service_name

    caddy = services["caddy"]
    assert [port["target"] for port in caddy["ports"]] == [443]
    assert caddy["profiles"] == ["ingress"]
    assert caddy["entrypoint"] == ["/bin/sh", "/usr/local/bin/money-machine-update"]
    assert caddy["command"] == ["serve-console"]
    # Compose escapes dollar signs when rendering a reusable configuration.
    rendered_hash = caddy["environment"]["CONSOLE_PASSWORD_HASH"]
    assert rendered_hash.replace("$$", "$") == environment["CONSOLE_PASSWORD_HASH"]
    assert set(caddy["networks"]) & set(services["web"]["networks"])
    assert not set(caddy["networks"]) & set(services["api"]["networks"])
    assert not set(caddy["networks"]) & set(services["postgres"]["networks"])

    for service_name in ("worker", "scheduler"):
        assert services[service_name]["restart"] == "no", service_name
        assert services[service_name]["scale"] == 0, service_name

    migrate = services["migrate"]
    assert migrate["command"] == ["alembic", "upgrade", "head"]
    assert migrate["restart"] == "no"
    assert migrate["pull_policy"] == "never"
    assert migrate["depends_on"]["postgres"]["condition"] == "service_healthy"
    for service_name in ("api", "worker", "scheduler"):
        service = services[service_name]
        assert service["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
        assert service["image"] == migrate["image"]
        assert service["pull_policy"] == "never"
    assert services["web"]["depends_on"]["api"]["condition"] == "service_healthy"
    assert caddy["depends_on"]["web"]["condition"] == "service_healthy"
    assert "/readiness" in " ".join(services["web"]["healthcheck"]["test"])

    for service_name in ("api", "worker"):
        assert any(
            volume["type"] == "volume"
            and volume["source"] == "artifacts"
            and volume["target"] == "/app/runtime/artifacts"
            for volume in services[service_name]["volumes"]
        )


def test_compose_shares_one_interpolated_database_contract() -> None:
    assert "x-database-environment: &database-environment" in COMPOSE_TEXT
    assert "POSTGRES_DB: ${POSTGRES_DB:-money_machine}" in COMPOSE_TEXT
    assert "POSTGRES_USER: ${POSTGRES_USER:-money_machine}" in COMPOSE_TEXT
    assert "POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-local_development_only}" in COMPOSE_TEXT
    assert (
        "DATABASE_URL: ${DATABASE_URL:-postgresql+asyncpg://"
        "${POSTGRES_USER:-money_machine}"
        "@postgres:5432/${POSTGRES_DB:-money_machine}}"
    ) in COMPOSE_TEXT
    assert (
        "DATABASE_PASSWORD_FALLBACK: ${POSTGRES_PASSWORD:-local_development_only}" in COMPOSE_TEXT
    )
    for service_name in DATABASE_SERVICES:
        assert "<<: *database-environment" in _service_block(service_name)


def test_compose_cli_resolves_custom_credentials_without_developer_env() -> None:
    expected_environment = {
        "POSTGRES_DB": "contract_db",
        "POSTGRES_USER": "contract_user",
        "POSTGRES_PASSWORD": "contract_password",
        "DATABASE_URL": "postgresql+asyncpg://contract_user@postgres:5432/contract_db",
        "DATABASE_PASSWORD": "",
        "DATABASE_PASSWORD_FALLBACK": "contract_password",
    }
    config = _compose_config(
        {
            "POSTGRES_DB": expected_environment["POSTGRES_DB"],
            "POSTGRES_USER": expected_environment["POSTGRES_USER"],
            "POSTGRES_PASSWORD": expected_environment["POSTGRES_PASSWORD"],
            "DATABASE_URL": "postgresql+asyncpg://stale:stale@elsewhere:5432/stale",
        }
    )
    services = cast(dict[str, dict[str, Any]], config["services"])
    for service_name in DATABASE_SERVICES:
        assert services[service_name]["environment"] == expected_environment


def test_postgres_verifiers_require_authenticated_tcp_query() -> None:
    bash_verifier = (ROOT / "scripts" / "verify_postgres.sh").read_text(encoding="utf-8")
    powershell_verifier = (ROOT / "scripts" / "verify_postgres.ps1").read_text(encoding="utf-8")

    for verifier in (bash_verifier, powershell_verifier):
        query_invocations = [line for line in verifier.splitlines() if "SELECT 1;" in line]
        assert len(query_invocations) == 1
        invocation = query_invocations[0]
        assert "PGPASSWORD" in invocation
        assert "127.0.0.1" in invocation
        assert "SELECT 1;" in invocation
        assert "pg_isready" not in verifier
