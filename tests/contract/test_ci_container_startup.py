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
        ("inference-started", 1, "started automatically"),
        ("inference-help-failed", 124, "A05 inference help probe failed"),
        ("inference-mount-failed", 1, "A05 inference mount probe failed"),
        ("inference-no-persistence", 1, "did not persist"),
        ("leaked-network", 1, "Rehearsal networks remain"),
        ("leaked-volume", 1, "Rehearsal volumes remain"),
    ],
)
def test_startup_probes_and_teardown(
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
  *' ps --all --quiet worker scheduler a05-inference')
    if [ "$SCENARIO" = inference-started ]; then echo unexpected-inference; fi ;;
  *' run '*-inference-help*' a05-inference --help')
    case "$*" in *'-f compose.inference.yaml'*'--no-deps'*) ;; *) exit 2 ;; esac
    if [ "$SCENARIO" = inference-help-failed ]; then exit 124; fi
    echo 'usage: inference.py [-h] job_id' ;;
  *' run '*-inference-mounts*' a05-inference -')
    case "$*" in
      *'-f compose.inference.yaml'*'--no-deps'*'--entrypoint python'*) ;;
      *) exit 2 ;;
    esac
    test "$(cat "$MONEY_MACHINE_A05_GRANT_DIRECTORY/rehearsal-marker")" = ci-grant-mount
    test "$MONEY_MACHINE_A05_OPENAI_API_KEY" = ci-validation-only
    probe=$(cat)
    printf '%s' "$probe" | grep -Fq ST_RDONLY
    if [ "$SCENARIO" = inference-mount-failed ]; then exit 1; fi
    if [ "$SCENARIO" != inference-no-persistence ]; then
      echo ci-mlflow-mount > "$MONEY_MACHINE_A05_MLFLOW_DIRECTORY/rehearsal-marker"
    fi ;;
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
  *' ps '*com.docker.compose.service=a05-inference*)
    if [ "$SCENARIO" = inference-help-failed ]; then echo leftover-inference; fi ;;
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
            "MONEY_MACHINE_A05_OPENAI_API_KEY": "inherited-value-must-be-overridden",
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
    assert not list(tmp_path.glob("mm-startup.*"))
    if scenario in {"success", "inference-mount-failed", "inference-no-persistence"}:
        assert calls.index("a05-inference --help") < calls.index("a05-inference -\n")
        assert calls.index("a05-inference -\n") < calls.index("down --volumes")
    if scenario == "inference-help-failed":
        assert "a05-inference -\n" not in calls
        assert calls.index("rm --force leftover-inference") < calls.index("down --volumes")
    if scenario == "inference-started":
        assert "a05-inference --help" not in calls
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
        assert "read-only grant mount, and persistent MLflow mount passed" in output
