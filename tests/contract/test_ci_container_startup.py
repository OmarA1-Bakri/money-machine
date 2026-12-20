"""Check the entry point for the hosted container startup rehearsal."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "scripts/ci_container_startup.sh"


def test_startup_job_runs_independently_on_a_github_hosted_runner() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["container-startup"]
    assert job["runs-on"] == "ubuntu-24.04"
    assert 0 < job["timeout-minutes"] <= 25
    assert "needs" not in job
    rehearsal = next(
        step for step in job["steps"] if step.get("run") == "sh scripts/ci_container_startup.sh"
    )
    assert rehearsal["env"]["MM_CI_RUNNER_ENVIRONMENT"] == "${{ runner.environment }}"


def test_startup_refuses_outside_github_actions(tmp_path: Path) -> None:
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("POSIX shell unavailable")
    result = subprocess.run(
        [shell, str(SCRIPT)],
        cwd=tmp_path,
        env={"GITHUB_ACTIONS": "false"},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 78, result.stderr
    assert "GitHub-hosted Linux" in result.stderr


@pytest.mark.parametrize(
    ("scenario", "expected_status", "diagnostic"),
    [
        ("success", 0, "Verified rehearsal cleanup"),
        ("no-connectivity", 1, "database connectivity marker"),
        ("crashed-after-marker", 1, "commissioned worker exited"),
        ("wrong-refusal", 1, "exit 78"),
        ("refusal-reached-database", 1, "Refusing worker reached the database"),
        ("launch-timeout", 124, "Terminated"),
        ("leaked-network", 1, "Rehearsal networks remain"),
        ("leaked-volume", 1, "Rehearsal volumes remain"),
    ],
)
def test_worker_probes_and_teardown(
    tmp_path: Path, scenario: str, expected_status: int, diagnostic: str
) -> None:
    shell = shutil.which("sh")
    if shell is None or shutil.which("timeout") is None or os.name != "posix":
        pytest.skip("POSIX shell and GNU timeout required")
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/bin/sh
set -eu
printf '%s\\n' "$*" >> "$CALLS"
case "$*" in
  *failure.yaml*' up '*) exit 1 ;;
  *' ps --all --quiet migrate') echo migration ;;
  *'ps --quiet api') echo api ;;
  *'ps --quiet web') echo web ;;
  *'inspect '*migration)
    if [ -f "$RUNNER_TEMP/repaired" ]; then echo 'exited 0'; else echo 'exited 1'; fi ;;
  *'logs --no-color migrate')
    echo 'InvalidCatalogNameError: database "ci_missing_database" does not exist' ;;
  *'rm --force migrate') touch "$RUNNER_TEMP/repaired" ;;
  *'inspect '*api|*'inspect '*web) echo healthy ;;
  *' run '*-missing-evidence*)
    case "$*" in *'--volume '*':/app/prompts/agents:ro'*) ;; *) exit 2 ;; esac ;;
  *' run '*-commissioned*)
    if [ "$SCENARIO" = launch-timeout ]; then echo Terminated >&2; exit 124; fi ;;
  *'inspect '*-commissioned)
    if [ "$SCENARIO" = crashed-after-marker ]; then echo exited; else echo running; fi ;;
  *'logs '*-commissioned)
    if [ "$SCENARIO" != no-connectivity ]; then
      echo 'Database connectivity verified; starting worker loop'
    fi ;;
  *'wait '*-missing-evidence)
    if [ "$SCENARIO" = wrong-refusal ]; then echo 1; else echo 78; fi ;;
  *'logs '*-missing-evidence)
    echo 'Gate 7/7 FAILED: Prompt integrity failures for TESTED/COMMISSIONED agents:'
    echo 'A01: file not found at prompts/agents/A01/v1.md'
    echo 'Commissioning evidence gates FAILED'
    if [ "$SCENARIO" = refusal-reached-database ]; then
      echo 'Database connectivity verified; starting worker loop'
    fi ;;
  *' ps '*com.docker.compose.service=worker*) echo leftover ;;
  *' network ls '*)
    if [ "$SCENARIO" = leaked-network ]; then echo rehearsal_backend; fi ;;
  *' volume ls '*)
    if [ "$SCENARIO" = leaked-volume ]; then echo rehearsal_artifacts; fi ;;
esac
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep.chmod(0o755)
    calls_file = tmp_path / "calls"
    result = subprocess.run(
        [shell, str(SCRIPT)],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_ACTIONS": "true",
            "MM_CI_RUNNER_ENVIRONMENT": "github-hosted",
            "RUNNER_TEMP": str(tmp_path),
            "CALLS": str(calls_file),
            "SCENARIO": scenario,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    output = result.stdout + result.stderr
    assert result.returncode == expected_status, output
    assert diagnostic in output
    calls = calls_file.read_text(encoding="utf-8")
    assert calls.index("rm --force leftover") < calls.index("down --volumes")
    assert "network ls --filter label=com.docker.compose.project=" in calls
    assert "volume ls --filter label=com.docker.compose.project=" in calls
    if scenario == "no-connectivity":
        inspections = [
            call
            for call in calls.splitlines()
            if " inspect " in call and call.endswith("-commissioned")
        ]
        assert len(inspections) == 30
    if scenario == "success":
        assert "Database connectivity verified; starting worker loop" in output
        assert "Commissioning evidence gates FAILED" in output
