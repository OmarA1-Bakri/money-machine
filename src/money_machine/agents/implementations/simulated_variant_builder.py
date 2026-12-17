"""Build repeatable A08 variants from settled A07 evidence in a local fixture."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from itertools import count
from os import link
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid5

from money_machine.agents.implementations.notion_product_builder import (
    ProductBuildCheckpoint,
    ProductBuildError,
    require_datetime,
    require_spec,
)
from money_machine.agents.implementations.notion_progress import load_payload
from money_machine.agents.implementations.notion_progress_record import write_checkpoint
from money_machine.agents.implementations.notion_variants import (
    build_variants,
    variant_provider_references,
    verify_variants,
)
from money_machine.agents.implementations.simulated_product_qa import (
    _parse_checkpoint as parse_primary_checkpoint,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.agents.implementations.simulated_product_qa import (
    _require_checkpoint_binding as require_primary_binding,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.application.fixture_provider import COLLECTION_TYPES, encode, restore_probe
from money_machine.application.variant_build_evidence import (
    CHECKPOINT,
    MANIFEST_PREFIX,
    MANIFEST_ROLE,
    SNAPSHOT,
    canonical_bytes,
    fingerprint,
    read_local,
    read_object,
    verify_primary_members,
)
from money_machine.assets.fixture_bundle import sha
from money_machine.domain.models.common import ArtifactReference
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.models.products import BuildResult
from money_machine.integrations.notion.fixture_adapter import FixtureNotionAdapter

VARIANT_CHECKPOINTS = ("variants",)


def _observed_now() -> datetime:
    """The actual agent path samples this after generation and verification."""
    return datetime.now(UTC)


def _require_completed_after_start(started_at: datetime, completed_at: datetime) -> None:
    if completed_at < started_at:
        raise ProductBuildError("variant completion predates its observed start")


def _finalize_candidate(
    directory: Path, checkpoint: ProductBuildCheckpoint, recorded_at: datetime
) -> None:
    """Align the verified A08 additions and checkpoint before sealing staging."""
    if checkpoint.recorded_at == recorded_at:
        return
    path = directory / CHECKPOINT
    envelope = load_payload(path)
    if envelope.created_notion_ids is None:
        raise ProductBuildError("variant checkpoint is missing its created ids")
    snapshot = directory / SNAPSHOT
    _write_variant_snapshot(snapshot, _restore(read_local(snapshot)), checkpoint, recorded_at)
    write_checkpoint(
        path,
        replace(checkpoint, recorded_at=recorded_at),
        variant_provider_references(checkpoint),
        retained_created_ids=envelope.created_notion_ids,
    )


@dataclass(frozen=True, slots=True)
class SimulatedVariantRecord:
    name: str
    colour: str
    token_name: str
    page_id: str
    accent_block_id: str
    vocabulary_block_id: str
    secret_link: str


@dataclass(frozen=True, slots=True)
class SimulatedVariantBuild:
    build: BuildResult
    variants: tuple[SimulatedVariantRecord, ...]


def _restore(data: bytes) -> FixtureNotionAdapter:
    try:
        return restore_probe(data)
    except (KeyError, ValueError):
        raise ProductBuildError("variant fixture snapshot is invalid") from None


def _snapshot(probe: FixtureNotionAdapter) -> bytes:
    return canonical_bytes(encode({name: getattr(probe, name) for name in COLLECTION_TYPES}))


def _seed_fixture(probe: FixtureNotionAdapter, job_id: UUID) -> None:
    serial = count()
    occupied = {key for name in COLLECTION_TYPES for key in getattr(probe, name)}

    def next_id(prefix: str = "obj") -> str:
        while True:
            candidate = f"{prefix}_{uuid5(job_id, f'variant-fixture-{next(serial)}').hex[:12]}"
            if candidate not in occupied:
                occupied.add(candidate)
                return candidate

    # The fixture-only ID generator is per instance. Other builds keep their own generator.
    probe._generate_id = next_id  # pyright: ignore[reportPrivateUsage]


async def _build_candidate(
    *,
    spec: ProductSpec,
    snapshot: bytes,
    checkpoint: bytes,
    job_id: UUID,
    completed_at: datetime,
    directory: Path,
) -> None:
    directory.mkdir()
    checkpoint_path = directory / CHECKPOINT
    checkpoint_path.write_bytes(checkpoint)
    probe = _restore(snapshot)
    _seed_fixture(probe, job_id)
    stored = await build_variants(spec, probe, checkpoint_path, recorded_at=completed_at)
    _write_variant_snapshot(directory / SNAPSHOT, probe, stored, completed_at)


def _write_variant_snapshot(
    path: Path,
    probe: FixtureNotionAdapter,
    stored: ProductBuildCheckpoint,
    completed_at: datetime,
) -> None:
    for row in stored.variants:
        page = probe.pages[row.page_id]
        page.created_at = page.updated_at = completed_at
        probe.blocks[row.accent_block_id].created_at = completed_at
        probe.blocks[row.vocabulary_block_id].created_at = completed_at
    path.write_bytes(_snapshot(probe))


async def _verified_outputs(
    spec: ProductSpec,
    directory: Path,
    primary: FixtureNotionAdapter,
    original: ProductBuildCheckpoint,
) -> tuple[ProductBuildCheckpoint, tuple[SimulatedVariantRecord, ...], dict[str, object]]:
    snapshot = read_local(directory / SNAPSHOT)
    checkpoint_path = directory / CHECKPOINT
    checkpoint = read_local(checkpoint_path)
    probe = _restore(snapshot)
    stored = await verify_variants(spec, probe, checkpoint_path)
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
        for row, token in zip(stored.variants, spec.palette_tokens, strict=True)
    )
    earlier = replace(
        stored, variants=(), next_phase=original.next_phase, recorded_at=original.recorded_at
    )
    if earlier != original or stored.recorded_at < original.recorded_at:
        raise ProductBuildError("variant checkpoint does not extend the primary build")
    extra = {
        "pages": {row.page_id for row in variants},
        "blocks": {
            block for row in variants for block in (row.accent_block_id, row.vocabulary_block_id)
        },
    }
    for name in COLLECTION_TYPES:
        before = getattr(primary, name)
        after = getattr(probe, name)
        added = extra.get(name, set())
        if (
            added.intersection(before)
            or set(after) != set(before) | added
            or any(after[key] != entry for key, entry in before.items())
        ):
            raise ProductBuildError("variant snapshot changed original fixture state")
    for row in variants:
        if (
            probe.pages[row.page_id].parent_id != original.workspace_id
            or row.secret_link != f"https://fixture.notion.site/{row.page_id}"
        ):
            raise ProductBuildError("variant link does not identify an isolated fixture page")
    return stored, variants, {CHECKPOINT: fingerprint(checkpoint), SNAPSHOT: fingerprint(snapshot)}


def _recorded_time(value: object) -> datetime:
    if type(value) is not str:
        raise ProductBuildError("variant manifest has an invalid run time")
    try:
        return require_datetime(datetime.fromisoformat(value)).astimezone(UTC)
    except ValueError:
        raise ProductBuildError("variant manifest has an invalid run time") from None


def _run_manifest(
    document: dict[str, object], run_id: UUID, started_at: datetime, completed_at: datetime
) -> bytes:
    return canonical_bytes(
        {
            **document,
            "build_result_id": str(uuid5(run_id, "variant-build-result")),
            "producing_agent_run_id": str(run_id),
            "started_at": started_at.isoformat(),
            "completed_at": completed_at.isoformat(),
        }
    )


def _manifest_path(directory: Path, run_id: UUID) -> Path:
    return directory / f"{MANIFEST_PREFIX}{run_id}.json"


def _verify_prior_manifests(
    directory: Path,
    document: dict[str, object],
    earliest: datetime,
    built_at: datetime,
) -> None:
    recorded = tuple(directory.glob(f"{MANIFEST_PREFIX}*.json"))
    origin = False
    for path in recorded:
        try:
            run_id = UUID(path.stem.removeprefix(MANIFEST_PREFIX))
        except ValueError:
            raise ProductBuildError("variant manifest has an invalid run identity") from None
        data = read_local(path)
        saved = read_object(data)
        started = _recorded_time(saved.get("started_at"))
        completed = _recorded_time(saved.get("completed_at"))
        if (
            path != _manifest_path(directory, run_id)
            or not earliest <= started <= completed
            or completed < built_at
            or (completed != built_at and started < built_at)
            or data != _run_manifest(document, run_id, started, completed)
        ):
            raise ProductBuildError("variant manifest disagrees with verified evidence")
        origin |= completed == built_at
    if not origin:
        raise ProductBuildError("variant output has no originating run manifest")


async def build_simulated_variants(
    *,
    spec: ProductSpec,
    build: BuildResult,
    snapshot: bytes,
    checkpoint: bytes,
    job_id: UUID,
    run_id: UUID,
    started_at: datetime,
    completed_at: datetime | None = None,
    evidence_root: Path,
) -> SimulatedVariantBuild:
    """Build from exact A07 members after the caller validates its A09 PASS.

    The trusted evidence root also contains A07's manifest. This uses a separate
    A08 job directory and stages each new candidate before installing it.

    ``completed_at`` is the explicit, deterministic time used by direct callers.
    The agent path omits it, so completion is sampled after the candidate has been
    generated and semantically verified, immediately before the manifest is sealed.
    """
    require_spec(spec)
    started = require_datetime(started_at).astimezone(UTC)
    declared = None if completed_at is None else require_datetime(completed_at).astimezone(UTC)
    if type(job_id) is not UUID or type(run_id) is not UUID:
        raise ProductBuildError("variant job and run ids must be UUIDs")
    if declared is not None and declared < started:
        raise ProductBuildError("variant run times must follow primary build completion")
    root = evidence_root.resolve()
    inputs = verify_primary_members(
        spec=spec,
        build=build,
        snapshot=snapshot,
        checkpoint=checkpoint,
        job_id=job_id,
        evidence_root=root,
    )
    if not build.completed_at <= started:
        raise ProductBuildError("variant run times must follow primary build completion")
    original = parse_primary_checkpoint(checkpoint)
    require_primary_binding(original, spec, build)
    primary = _restore(snapshot)
    namespace = root / "a08-variants"
    directory = namespace / str(job_id)
    if namespace.is_symlink() or directory.is_symlink():
        raise ProductBuildError("variant evidence must use a local job directory")
    namespace.mkdir(exist_ok=True)

    async def evidence(
        candidate: Path,
    ) -> tuple[ProductBuildCheckpoint, tuple[SimulatedVariantRecord, ...], dict[str, object]]:
        stored, variants, files = await _verified_outputs(spec, candidate, primary, original)
        document: dict[str, object] = {
            **inputs,
            "schema_version": 1,
            "execution_mode": "simulation",
            "inference_performed": False,
            "build_kind": "VARIANT",
            "producing_job_id": str(job_id),
            "checkpoint_names": list(VARIANT_CHECKPOINTS),
            "files": files,
            "variants": [asdict(row) for row in variants],
        }
        return stored, variants, document

    completion = declared
    manifest_path = _manifest_path(directory, run_id)
    with TemporaryDirectory(prefix=".candidate-", dir=namespace) as staging:
        temporary = Path(staging)
        if not directory.exists():
            candidate = temporary / "build"
            await _build_candidate(
                spec=spec,
                snapshot=snapshot,
                checkpoint=checkpoint,
                job_id=job_id,
                completed_at=started if completion is None else completion,
                directory=candidate,
            )
            stored, _, document = await evidence(candidate)
            if completion is None:
                completion = require_datetime(_observed_now()).astimezone(UTC)
                _require_completed_after_start(started, completion)
                _finalize_candidate(candidate, stored, completion)
                stored, _, document = await evidence(candidate)
            _manifest_path(candidate, run_id).write_bytes(
                _run_manifest(document, run_id, started, completion)
            )
            try:
                candidate.rename(directory)
            except OSError:
                if not directory.is_dir() or directory.is_symlink():
                    raise
        stored, variants, document = await evidence(directory)
        _verify_prior_manifests(directory, document, build.completed_at, stored.recorded_at)
        if completion is None:
            completion = require_datetime(_observed_now()).astimezone(UTC)
            _require_completed_after_start(started, completion)
            if completion < stored.recorded_at:
                raise ProductBuildError("variant replay predates the originating run completion")
        data = _run_manifest(document, run_id, started, completion)
        if not manifest_path.exists():
            if started < stored.recorded_at or completion < stored.recorded_at:
                raise ProductBuildError("variant replay predates the originating run completion")
            pending = temporary / "manifest.json"
            pending.write_bytes(data)
            with suppress(FileExistsError):
                link(pending, manifest_path)
        if read_local(manifest_path) != data:
            raise ProductBuildError("variant run identity is already bound to different evidence")

    artifact = ArtifactReference(
        artifact_id=uuid5(run_id, "variant-build-manifest"),
        logical_role=MANIFEST_ROLE,
        media_type="application/json",
        sha256=sha(data),
        byte_size=len(data),
        storage_reference=str(manifest_path),
        producing_job_id=job_id,
        producing_agent_run_id=run_id,
        created_at=completion,
        sensitivity="INTERNAL",
        retention_class="simulation",
    )
    result = BuildResult(
        result_id=uuid5(run_id, "variant-build-result"),
        workflow_id=spec.workflow_id,
        product_id=spec.product_id,
        spec_id=spec.spec_id,
        build_version=build.build_version,
        build_kind="VARIANT",
        artifacts=(artifact,),
        checkpoint_names=VARIANT_CHECKPOINTS,
        provider_object_references={
            **build.provider_object_references,
            **{f"variant_page_{index}": row.page_id for index, row in enumerate(variants, 1)},
        },
        completed_at=completion,
    )
    return SimulatedVariantBuild(build=result, variants=variants)
