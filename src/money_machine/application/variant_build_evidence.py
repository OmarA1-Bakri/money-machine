"""Local evidence checks and encoding for the isolated simulation variant build."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast
from uuid import UUID, uuid5

from money_machine.agents.implementations.notion_product_builder import (
    BUILD_PHASES,
    BUILD_VERSION,
    ProductBuildError,
)
from money_machine.assets.fixture_bundle import sha
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.models.products import BuildResult

CHECKPOINT = "build-checkpoint.json"
SNAPSHOT = "fixture-notion.json"
SPEC_BINDING = "product-spec.json"
MANIFEST_PREFIX = "variant-manifest-"
MANIFEST_ROLE = "variant_build_manifest"


def canonical_bytes(document: object) -> bytes:
    return (json.dumps(document, sort_keys=True, indent=2) + "\n").encode()


def fingerprint(data: bytes) -> dict[str, int | str]:
    return {"byte_size": len(data), "sha256": sha(data)}


def read_local(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ProductBuildError("variant build evidence requires a local file")
    try:
        return path.read_bytes()
    except OSError:
        raise ProductBuildError("variant build evidence could not be read") from None


def read_object(data: bytes) -> dict[str, object]:
    try:
        document: object = json.loads(data)
    except (ValueError, RecursionError):
        raise ProductBuildError("variant build evidence is not valid JSON") from None
    if type(document) is not dict:
        raise ProductBuildError("variant build evidence is not a JSON object")
    return cast(dict[str, object], document)


def verify_primary_members(
    *,
    spec: ProductSpec,
    build: BuildResult,
    snapshot: bytes,
    checkpoint: bytes,
    job_id: UUID,
    evidence_root: Path,
) -> dict[str, object]:
    """Bind the passed bytes and the full spec to A07's trusted local manifest."""
    if (
        type(build) is not BuildResult
        or (build.workflow_id, build.product_id, build.spec_id)
        != (spec.workflow_id, spec.product_id, spec.spec_id)
        or build.build_kind != "PRIMARY"
        or build.build_version != BUILD_VERSION
        or build.checkpoint_names != BUILD_PHASES
        or len(build.artifacts) != 1
        or set(build.provider_object_references) != {"workspace_id", "page_id", "shell_block_id"}
        or any(type(ref) is not str or not ref for ref in build.provider_object_references.values())
    ):
        raise ProductBuildError("variants require a completed primary BuildResult for the spec")
    (artifact,) = build.artifacts
    primary_job = artifact.producing_job_id
    primary_run = artifact.producing_agent_run_id
    directory = evidence_root / str(primary_job)
    path = directory / f"primary-manifest-{primary_run}.json"
    if (
        job_id == primary_job
        or directory.is_symlink()
        or artifact.storage_reference != str(path)
        or artifact.logical_role != "primary_build_manifest"
        or artifact.media_type != "application/json"
        or artifact.retention_class != "simulation"
        or artifact.created_at != build.completed_at
        or artifact.artifact_id != uuid5(primary_run, "primary-build-manifest")
        or build.result_id != uuid5(primary_run, "primary-build-result")
    ):
        raise ProductBuildError("variants require the original simulation manifest identity")
    raw = read_local(path)
    digest = fingerprint(raw)
    if digest != {"byte_size": artifact.byte_size, "sha256": artifact.sha256}:
        raise ProductBuildError("primary manifest disagrees with its artifact")
    document = read_object(raw)
    expected = {
        "schema_version": 1,
        "producing_job_id": str(primary_job),
        "producing_agent_run_id": str(primary_run),
        "workflow_id": str(spec.workflow_id),
        "product_id": str(spec.product_id),
        "spec_id": str(spec.spec_id),
        "spec_version": spec.version,
        "build_kind": "PRIMARY",
        "checkpoint_names": list(BUILD_PHASES),
        "execution_mode": "simulation",
        "inference_performed": False,
    }
    if any(document.get(key) != value for key, value in expected.items()):
        raise ProductBuildError("primary manifest disagrees with the supplied build")
    if type(snapshot) is not bytes or type(checkpoint) is not bytes:
        raise ProductBuildError("variants require original primary member bytes")
    inputs = {
        CHECKPOINT: fingerprint(checkpoint),
        SNAPSHOT: fingerprint(snapshot),
        SPEC_BINDING: fingerprint(canonical_bytes(spec.model_dump(mode="json"))),
    }
    members = document.get("files")
    if type(members) is not dict or any(members.get(name) != fp for name, fp in inputs.items()):
        raise ProductBuildError("primary members disagree with the original manifest")
    return {
        "workflow_id": str(spec.workflow_id),
        "product_id": str(spec.product_id),
        "spec_id": str(spec.spec_id),
        "spec_version": spec.version,
        "build_version": build.build_version,
        "primary_build_result_id": str(build.result_id),
        "primary_job_id": str(primary_job),
        "primary_run_id": str(primary_run),
        "primary_artifact_id": str(artifact.artifact_id),
        "primary_completed_at": build.completed_at.isoformat(),
        "inputs": {**inputs, path.name: digest},
    }
