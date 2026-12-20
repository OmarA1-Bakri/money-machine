import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from scripts.render_staging_preview import ROOT, render


def evidence(identity: str = "fixture") -> tuple[bytes, dict[str, object]]:
    product = {
        "title": "</script><script>alert(1)</script>",
        "facts": {"databases": ["Tasks"]},
        "home_dashboard": {"hubs": []},
        "variants": [],
    }
    workflow: dict[str, object] = {
        "product": product,
        "workflow_id": identity,
        "private": "omit-me",
    }
    return json.dumps({"workflow_id": identity, **product}).encode(), workflow


def test_embeds_only_preview_fields():
    raw, workflow = evidence()
    page = render(raw, workflow, sha256(raw).hexdigest())
    assert "fixture" in page and "omit-me" not in page
    assert "</script><script>" not in page
    assert "default-src 'none'" in page


def test_rejects_changed_bytes():
    raw, workflow = evidence()
    with pytest.raises(ValueError, match="digest"):
        render(raw + b" ", workflow, sha256(raw).hexdigest())


@pytest.mark.parametrize("key", ["workflow_id", "product"])
def test_rejects_unrelated_workflow(key):
    raw, workflow = evidence()
    workflow[key] = "other"
    with pytest.raises(ValueError, match="workflow"):
        render(raw, workflow, sha256(raw).hexdigest())


def preview_command(tmp_path: Path, product: bytes, workflow: bytes, output: Path) -> list[str]:
    product_path = tmp_path / "product.json"
    workflow_path = tmp_path / "workflow.json"
    product_path.write_bytes(product)
    workflow_path.write_bytes(workflow)
    return [
        sys.executable,
        str(ROOT / "scripts/render_staging_preview.py"),
        "--product",
        str(product_path),
        "--workflow",
        str(workflow_path),
        "--product-sha256",
        sha256(product).hexdigest(),
        "--workflow-sha256",
        sha256(workflow).hexdigest(),
        "--output",
        str(output),
    ]


@pytest.mark.parametrize("identity", ["first-workflow", "second-workflow"])
def test_cli_renders_paired_exports(tmp_path: Path, identity: str) -> None:
    product, workflow = evidence(identity)
    output = tmp_path / "preview" / "index.html"
    command = preview_command(tmp_path, product, json.dumps(workflow).encode(), output)
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    rendered = output.read_bytes()
    assert identity.encode() in rendered
    assert result.stdout.strip() == sha256(rendered).hexdigest()


@pytest.mark.parametrize("name", ["product", "workflow"])
def test_cli_checks_each_digest_before_rendering(tmp_path: Path, name: str) -> None:
    product, workflow = evidence()
    output = tmp_path / "index.html"
    command = preview_command(tmp_path, product, json.dumps(workflow).encode(), output)
    changed = tmp_path / f"{name}.json"
    changed.write_bytes(changed.read_bytes() + b" ")
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert f"{name.title()} digest mismatch" in result.stderr
    assert not output.exists()


def test_cli_rejects_mismatched_workflow_with_valid_digests(tmp_path: Path) -> None:
    product, _ = evidence("first-workflow")
    _, workflow = evidence("second-workflow")
    output = tmp_path / "index.html"
    command = preview_command(tmp_path, product, json.dumps(workflow).encode(), output)
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "Unrelated workflow evidence" in result.stderr
    assert not output.exists()


@pytest.mark.parametrize("name", ["product", "workflow"])
def test_cli_requires_both_expected_digests(tmp_path: Path, name: str) -> None:
    product, workflow = evidence()
    output = tmp_path / "index.html"
    command = preview_command(tmp_path, product, json.dumps(workflow).encode(), output)
    option = command.index(f"--{name}-sha256")
    del command[option : option + 2]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert f"--{name}-sha256" in result.stderr
    assert not output.exists()


@pytest.mark.parametrize("name", ["product", "workflow"])
def test_cli_preserves_input_at_output_path(tmp_path: Path, name: str) -> None:
    product, workflow = evidence()
    workflow_raw = json.dumps(workflow).encode()
    output = tmp_path / f"{name}.json"
    command = preview_command(tmp_path, product, workflow_raw, output)
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "Output already exists" in result.stderr
    assert (tmp_path / "product.json").read_bytes() == product
    assert (tmp_path / "workflow.json").read_bytes() == workflow_raw
