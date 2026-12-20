"""Workflow startup must reach template validation without rendering tools."""

import os
import subprocess
import sys
from pathlib import Path


def test_workflow_start_without_browser_modules() -> None:
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, runpy; sys.modules['playwright'] = None; "
            "sys.modules['imageio_ffmpeg'] = None; "
            "runpy.run_module('money_machine.cli.main', run_name='__main__')",
            "workflow",
            "start",
            "--workflow-type",
            "UnknownRuntimeTemplate",
            "--product-state",
            "DISCOVERED",
            "--shop-id",
            "00000000-0000-4000-8000-000000000001",
        ],
        cwd=root,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("MONEY_MACHINE_")},
            "PYTHONPATH": str(root / "src"),
            "APP_ENV": "test",
            "MONEY_MACHINE_DATABASE_URL": "postgresql+asyncpg://synthetic@127.0.0.1:1/unused",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 78, result.stderr
    assert "Workflow type 'UnknownRuntimeTemplate' not found in configuration" in result.stderr
