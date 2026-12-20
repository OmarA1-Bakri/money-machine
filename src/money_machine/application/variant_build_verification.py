"""Read back a simulation A08 build from its exact original evidence."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid5

from money_machine.agents.implementations.notion_product_builder import (
    SPEC_ID_PROPERTY,
    ProductBuildError,
    require_datetime,
    require_spec,
)
from money_machine.agents.implementations.notion_progress import (
    PROGRESS_KEY,
    ProviderFailure,
    stamp_integrity_digest,
)
from money_machine.agents.implementations.notion_progress_record import progress_from_checkpoint
from money_machine.agents.implementations.notion_variants import verify_variants
from money_machine.agents.implementations.simulated_product_qa import (
    _parse_checkpoint as parse_primary_checkpoint,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.agents.implementations.simulated_product_qa import (
    _require_checkpoint_binding as require_primary_binding,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.agents.implementations.simulated_variant_builder import (
    VARIANT_CHECKPOINTS,
    SimulatedVariantBuild,
    SimulatedVariantRecord,
    _manifest_path,  # pyright: ignore[reportPrivateUsage]
    _run_manifest,  # pyright: ignore[reportPrivateUsage]
    _verify_prior_manifests,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.application.build_dispatch import strict_json_equal
from money_machine.application.build_settlement import (
    _parse_run_times,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.application.fixture_provider import COLLECTION_TYPES, encode, restore_probe
from money_machine.application.variant_build_evidence import (
    CHECKPOINT,
    MANIFEST_ROLE,
    SNAPSHOT,
    SPEC_BINDING,
    canonical_bytes,
    fingerprint,
    read_local,
    read_object,
    verify_primary_members,
)
from money_machine.domain.models.products import BuildResult

if TYPE_CHECKING:
    from pathlib import Path
    from uuid import UUID

    from money_machine.agents.implementations.notion_product_builder import ProductBuildCheckpoint
    from money_machine.application.variant_build_input import VariantBuildInput
    from money_machine.integrations.notion.fixture_adapter import FixtureNotionAdapter


def _primary_inputs(verified: VariantBuildInput, job_id: UUID, root: Path) -> dict[str, object]:
    spec, build = verified.spec, verified.build
    require_spec(spec)
    if len(build.artifacts) != 1:
        raise ProductBuildError("primary evidence requires one manifest artifact")
    (artifact,) = build.artifacts
    directory = root / str(verified.build_job_id)
    if (
        (artifact.producing_job_id, artifact.producing_agent_run_id)
        != (verified.build_job_id, verified.build_run_id)
        or directory.resolve() != directory
        or artifact.sensitivity != "INTERNAL"
        or artifact.parent_artifact_ids
        or (verified.workflow_id, verified.product_id, verified.spec_id)
        != (spec.workflow_id, spec.product_id, spec.spec_id)
    ):
        raise ProductBuildError("primary evidence does not match the verified claim")
    inputs = verify_primary_members(
        spec=spec,
        build=build,
        snapshot=verified.snapshot,
        checkpoint=verified.checkpoint,
        job_id=job_id,
        evidence_root=root,
    )
    manifest_name = f"primary-manifest-{verified.build_run_id}.json"
    manifest = read_local(directory / manifest_name)
    document = read_object(manifest)
    times_name = f"primary-run-times-{verified.build_run_id}.json"
    times = read_local(directory / times_name)
    members = {
        CHECKPOINT: read_local(directory / CHECKPOINT),
        SNAPSHOT: read_local(directory / SNAPSHOT),
        SPEC_BINDING: read_local(directory / SPEC_BINDING),
        times_name: times,
    }
    if (
        not strict_json_equal(
            fingerprint(manifest), {"sha256": artifact.sha256, "byte_size": artifact.byte_size}
        )
        or manifest != canonical_bytes(document)
        or not strict_json_equal(document.get("schema_version"), 1)
        or not strict_json_equal(document.get("spec_version"), spec.version)
        or document.get("inference_performed") is not False
        or not strict_json_equal(
            document.get("files"), {name: fingerprint(data) for name, data in members.items()}
        )
        or members[CHECKPOINT] != verified.checkpoint
        or members[SNAPSHOT] != verified.snapshot
        or members[SPEC_BINDING] != canonical_bytes(spec.model_dump(mode="json"))
        or _parse_run_times(times)[1] != build.completed_at
    ):
        raise ProductBuildError("primary members do not match the verified claim")
    return inputs


def _check_checkpoint(data: bytes, primary: bytes, stored: ProductBuildCheckpoint) -> None:
    original = read_object(primary)
    before = original[PROGRESS_KEY]
    references = original["provider_object_references"]
    if not isinstance(before, dict) or not isinstance(references, dict):
        raise ProductBuildError("primary checkpoint is invalid")
    progress = progress_from_checkpoint(stored)
    created = progress["created_notion_ids"]
    if not isinstance(created, dict):
        raise ProductBuildError("variant checkpoint is invalid")
    rows = created["variants"]
    progress["created_notion_ids"] = {**before["created_notion_ids"], "variants": rows}
    progress["repair_jobs"] = before["repair_jobs"]
    expected = stamp_integrity_digest(
        {
            **original,
            PROGRESS_KEY: progress,
            "recorded_at": stored.recorded_at.isoformat(),
            "provider_object_references": {**references, "variants": rows},
        }
    )
    if data != (json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n").encode():
        raise ProductBuildError("variant checkpoint does not extend the primary checkpoint")


def _check_snapshot(
    *,
    data: bytes,
    primary: FixtureNotionAdapter,
    probe: FixtureNotionAdapter,
    stored: ProductBuildCheckpoint,
) -> None:
    additions = {
        "pages": {row.page_id for row in stored.variants},
        "blocks": {
            block
            for row in stored.variants
            for block in (row.accent_block_id, row.vocabulary_block_id)
        },
    }
    if len(additions["blocks"]) != 2 * len(stored.variants):
        raise ProductBuildError("variant fixture blocks are not isolated")
    collections = {name: getattr(probe, name) for name in COLLECTION_TYPES}
    if data != canonical_bytes(encode(collections)):
        raise ProductBuildError("variant snapshot is not canonical")
    for name, after in collections.items():
        before = getattr(primary, name)
        added = additions.get(name, set())
        if (
            added.intersection(before)
            or set(after) != set(before) | added
            or not strict_json_equal(encode({key: after[key] for key in before}), encode(before))
        ):
            raise ProductBuildError("variant snapshot changed the primary fixture")
    properties = {
        name: value
        for name, value in primary.pages[stored.page_id].properties.items()
        if name != SPEC_ID_PROPERTY
    }
    for row in stored.variants:
        page = probe.pages[row.page_id]
        if (
            page.parent_id != stored.workspace_id
            or row.secret_link != f"https://fixture.notion.site/{row.page_id}"
            or not strict_json_equal(page.properties, properties)
            or page.created_at != stored.recorded_at
            or page.updated_at != stored.recorded_at
            or probe.blocks[row.accent_block_id].created_at != stored.recorded_at
            or probe.blocks[row.vocabulary_block_id].created_at != stored.recorded_at
        ):
            raise ProductBuildError("variant snapshot does not contain the recorded fixture copy")


async def verify_variant_build(
    *,
    verified: VariantBuildInput,
    build: BuildResult,
    job_id: UUID,
    run_id: UUID,
    started_at: datetime,
    evidence_root: Path,
) -> SimulatedVariantBuild:
    """Reconstruct records from one exact A08 result and its saved fixture members."""
    try:
        return await _verify(verified, build, job_id, run_id, started_at, evidence_root.resolve())
    except (
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        OSError,
        OverflowError,
        ProviderFailure,
        RuntimeError,
    ):
        # Parsing and fixture errors can contain private values from evidence.
        raise ProductBuildError("stored variant evidence could not be verified") from None


async def _verify(
    verified: VariantBuildInput,
    build: BuildResult,
    job_id: UUID,
    run_id: UUID,
    started_at: datetime,
    root: Path,
) -> SimulatedVariantBuild:
    started = require_datetime(started_at).astimezone(UTC)
    if (
        job_id != verified.variant_job_id
        or job_id in (verified.build_job_id, verified.qa_job_id)
        or run_id in (verified.build_run_id, verified.qa_run_id)
        or type(build) is not BuildResult
        or not strict_json_equal(build.schema_version, 1)
        or build.result_id != uuid5(run_id, "variant-build-result")
        or (build.workflow_id, build.product_id, build.spec_id)
        != (verified.workflow_id, verified.product_id, verified.spec_id)
        or build.build_kind != "VARIANT"
        or not strict_json_equal(build.build_version, verified.build.build_version)
        or build.checkpoint_names != VARIANT_CHECKPOINTS
        or len(build.artifacts) != 1
    ):
        raise ProductBuildError("variant build does not match the verified claim")
    completed = require_datetime(build.completed_at).astimezone(UTC)
    if not verified.build.completed_at <= started <= completed:
        raise ProductBuildError("invalid variant run chronology")
    inputs = _primary_inputs(verified, job_id, root)
    namespace = root / "a08-variants"
    directory = namespace / str(job_id)
    path = _manifest_path(directory, run_id)
    (artifact,) = build.artifacts
    if (
        directory.resolve() != directory
        or namespace.is_symlink()
        or directory.is_symlink()
        or artifact.storage_reference != str(path)
        or not strict_json_equal(artifact.schema_version, 1)
        or artifact.artifact_id != uuid5(run_id, "variant-build-manifest")
        or artifact.producing_job_id != job_id
        or artifact.producing_agent_run_id != run_id
        or artifact.logical_role != MANIFEST_ROLE
        or artifact.media_type != "application/json"
        or artifact.created_at != completed
        or artifact.sensitivity != "INTERNAL"
        or artifact.retention_class != "simulation"
        or artifact.parent_artifact_ids
    ):
        raise ProductBuildError("variant manifest does not match its producing run")
    manifest = read_local(path)
    if not strict_json_equal(
        fingerprint(manifest), {"sha256": artifact.sha256, "byte_size": artifact.byte_size}
    ):
        raise ProductBuildError("variant manifest does not match its artifact fingerprint")
    checkpoint_path = directory / CHECKPOINT
    checkpoint = read_local(checkpoint_path)
    snapshot = read_local(directory / SNAPSHOT)
    original = parse_primary_checkpoint(verified.checkpoint)
    require_primary_binding(original, verified.spec, verified.build)
    probe = restore_probe(snapshot)
    stored = await verify_variants(verified.spec, probe, checkpoint_path)
    if (
        checkpoint != read_local(checkpoint_path)
        or not verified.build.completed_at <= stored.recorded_at <= completed
        or (stored.recorded_at != completed and started < stored.recorded_at)
    ):
        raise ProductBuildError("variant checkpoint does not match the run chronology")
    _check_checkpoint(checkpoint, verified.checkpoint, stored)
    _check_snapshot(
        data=snapshot, primary=restore_probe(verified.snapshot), probe=probe, stored=stored
    )
    variants = tuple(
        SimulatedVariantRecord(
            name=row.name,
            colour=token.hex,
            token_name=row.token_name,
            page_id=row.page_id,
            accent_block_id=row.accent_block_id,
            vocabulary_block_id=row.vocabulary_block_id,
            secret_link=row.secret_link,
        )
        for row, token in zip(stored.variants, verified.spec.palette_tokens, strict=True)
    )
    document = {
        **inputs,
        "schema_version": 1,
        "execution_mode": "simulation",
        "inference_performed": False,
        "build_kind": "VARIANT",
        "producing_job_id": str(job_id),
        "checkpoint_names": list(VARIANT_CHECKPOINTS),
        "files": {CHECKPOINT: fingerprint(checkpoint), SNAPSHOT: fingerprint(snapshot)},
        "variants": [asdict(row) for row in variants],
    }
    references = {
        **verified.build.provider_object_references,
        **{f"variant_page_{index}": row.page_id for index, row in enumerate(variants, 1)},
    }
    if manifest != _run_manifest(document, run_id, started, completed) or not strict_json_equal(
        build.provider_object_references, references
    ):
        raise ProductBuildError("stored variant evidence disagrees with the build result")
    _verify_prior_manifests(directory, document, verified.build.completed_at, stored.recorded_at)
    return SimulatedVariantBuild(build=build, variants=variants)
