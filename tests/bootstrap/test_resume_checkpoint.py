"""Resume wakes must match their retained checkpoint and current bindings."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import write_resume_checkpoint


@pytest.fixture
def invocation(tmp_path: Path) -> tuple[Path, list[str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "staging", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Resume Test",
            "-c",
            "user.email=resume@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "Fixture",
        ],
        check=True,
        capture_output=True,
    )
    candidate = tmp_path / "candidate.json"
    candidate.write_bytes(b"synthetic candidate")
    output = tmp_path / "checkpoint.json"
    return output, [
        "--repo",
        str(repo),
        "--output",
        str(output),
        "--session",
        "07",
        "--gate",
        "staging",
        "--candidate-manifest",
        str(candidate),
        "--running-command",
        "synthetic running",
        "--next-command",
        "synthetic next",
        "--worker-owner",
        "synthetic owner",
    ]


def run(monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["write_resume_checkpoint.py", *arguments])
    return write_resume_checkpoint.main()


def file_digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def test_matching_bindings_are_read_only_and_metadata_only(
    invocation: tuple[Path, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output, arguments = invocation
    assert run(monkeypatch, arguments[:-2]) == 0  # Existing intentional write invocation.
    assert run(monkeypatch, arguments) == 0
    before = output.read_bytes()
    assert len(before) <= 8192
    document = json.loads(before)
    assert document["worker_owner_sha256"] == file_digest(b"synthetic owner")
    assert document["running_command_sha256"] == file_digest(b"synthetic running")
    assert document["next_command_sha256"] == file_digest(b"synthetic next")
    assert document["candidate_manifest_sha256"] == file_digest(b"synthetic candidate")
    assert b"synthetic" not in before

    def forbid_write(path: Path, payload: bytes) -> None:
        pytest.fail("Verify mode called the checkpoint writer")

    monkeypatch.setattr(write_resume_checkpoint, "write_atomic", forbid_write)
    assert run(monkeypatch, [*arguments, "--verify-resume", file_digest(before)]) == 0
    assert output.read_bytes() == before
    assert "authority and holds still apply" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("binding", "changed"),
    [
        ("branch", "earlier-branch"),
        ("head", "a" * 40),
        ("active_worktree", "another-worktree"),
        ("dirty_path_count", 1),
        ("dirty_paths_sha256", "b" * 64),
        ("active_session", "06"),
        ("active_gate", "earlier gate"),
        ("candidate_manifest_sha256", "c" * 64),
        ("running_command_sha256", None),
        ("next_command_sha256", "d" * 64),
        ("worker_owner_sha256", "e" * 64),
    ],
)
def test_stale_binding_is_refused_independently(
    invocation: tuple[Path, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    binding: str,
    changed: str | int | None,
) -> None:
    output, arguments = invocation
    assert run(monkeypatch, arguments) == 0
    retained = json.loads(output.read_bytes())
    retained[binding] = changed
    before = json.dumps(retained).encode()
    output.write_bytes(before)

    assert run(monkeypatch, [*arguments, "--verify-resume", file_digest(before)]) != 0
    assert capsys.readouterr().err.rstrip().endswith(binding)
    assert output.read_bytes() == before


def test_same_dirty_count_with_other_path_is_refused(
    invocation: tuple[Path, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output, arguments = invocation
    repo = output.parent / "repo"
    first_path = repo / "first.txt"
    first_path.touch()
    assert run(monkeypatch, arguments) == 0
    before = output.read_bytes()
    assert json.loads(before)["dirty_path_count"] == 1
    first_path.rename(repo / "other.txt")

    assert run(monkeypatch, [*arguments, "--verify-resume", file_digest(before)]) != 0
    assert capsys.readouterr().err.rstrip().endswith("dirty_paths_sha256")
    assert output.read_bytes() == before


def test_wake_cannot_adopt_a_replaced_checkpoint(
    invocation: tuple[Path, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output, arguments = invocation
    assert run(monkeypatch, arguments) == 0
    before = output.read_bytes()
    replacement = before + b" "
    output.write_bytes(replacement)

    assert run(monkeypatch, [*arguments, "--verify-resume", file_digest(before)]) != 0
    assert "checkpoint digest" in capsys.readouterr().err
    assert output.read_bytes() == replacement


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("session", None),
        ("gate", None),
        ("candidate-manifest", None),
        ("next-command", None),
        ("worker-owner", None),
        ("session", " \t"),
        ("gate", " \t"),
        ("next-command", " \t"),
        ("worker-owner", " \t"),
    ],
)
def test_missing_or_blank_required_input_cannot_match(
    invocation: tuple[Path, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
    value: str | None,
) -> None:
    output, arguments = invocation
    index = arguments.index(f"--{flag}")
    if value is None:
        del arguments[index : index + 2]
    else:
        arguments[index + 1] = value
    assert run(monkeypatch, arguments) == 0
    before = output.read_bytes()

    assert run(monkeypatch, [*arguments, "--verify-resume", file_digest(before)]) != 0
    assert f"--{flag}" in capsys.readouterr().err
    assert output.read_bytes() == before


def test_idle_running_command_is_a_valid_binding(
    invocation: tuple[Path, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    output, arguments = invocation
    index = arguments.index("--running-command")
    del arguments[index : index + 2]
    assert run(monkeypatch, arguments) == 0
    before = output.read_bytes()
    assert json.loads(before)["running_command_sha256"] is None
    assert run(monkeypatch, [*arguments, "--verify-resume", file_digest(before)]) == 0
    assert output.read_bytes() == before


@pytest.mark.parametrize("invalid", ["missing", "oversize", "malformed", "legacy"])
def test_unverifiable_checkpoint_is_preserved(
    invocation: tuple[Path, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    output, arguments = invocation
    if invalid == "missing":
        assert run(monkeypatch, [*arguments, "--verify-resume", "0" * 64]) != 0
        assert not output.exists()
        return

    if invalid == "legacy":
        assert run(monkeypatch, arguments) == 0
        legacy = json.loads(output.read_bytes())
        legacy.pop("worker_owner_sha256", None)
        before = json.dumps(legacy).encode()
    else:
        before = b" " * 8193 if invalid == "oversize" else b"{"
    output.write_bytes(before)

    assert run(monkeypatch, [*arguments, "--verify-resume", file_digest(before)]) != 0
    assert output.read_bytes() == before
