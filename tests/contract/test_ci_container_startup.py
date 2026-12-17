"""Check the entry point for the hosted container startup rehearsal."""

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
