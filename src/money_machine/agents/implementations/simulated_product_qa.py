"""A09 primary-only QA over immutable A07 fixture evidence.

Canonical order is ProductBuildJob, ProductQAJob, then VariantBuildJob. This
module therefore judges the six completed primary build phases before a variant
exists. It restores the saved checkpoint and snapshot from bytes, never reads or
writes a path, and never persists adapter state, so PASS and FAIL both leave the
source evidence byte-identical.

Variant and public-link predicates stay with the later variant build. Invalid,
missing, forged, or mismatched evidence raises and can never yield PASS. A
parseable build that violates a QA predicate returns the existing typed
``ProductQAResult`` with a FAIL outcome and named defect codes.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID, uuid5

from money_machine.agents.implementations.notion_aesthetics import (
    AESTHETIC_ICON,
    accent_content,
    hub_cover,
    hub_icon,
    parse_aesthetics_checkpoint,
    require_completed_aesthetics,
    sample_content,
)
from money_machine.agents.implementations.notion_notifications import (
    _DATABASE_PARENT,  # pyright: ignore[reportPrivateUsage]
    _DATABASE_TITLE,  # pyright: ignore[reportPrivateUsage]
    _require_row,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.agents.implementations.notion_product_builder import (
    BUILD_KIND_PRIMARY,
    BUILD_PHASES,
    BUILD_PHASES_COMPLETE,
    BUILD_VERSION,
    DESIGN_SHELL_ICON,
    PRODUCT_ID_PROPERTY,
    SHELL_BLOCK_PROPERTY,
    SPEC_ID_PROPERTY,
    ProductBuildCheckpoint,
    ProductBuildError,
    design_shell_content,
    require_datetime,
    require_same_spec,
    require_spec,
)
from money_machine.agents.implementations.notion_progress import (
    PROGRESS_KEY,
    _validate_progress,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.agents.implementations.notion_qa import (
    _cross_catalogue,  # pyright: ignore[reportPrivateUsage]
    _formula_compiles,  # pyright: ignore[reportPrivateUsage]
    _generated,  # pyright: ignore[reportPrivateUsage]
    _hubs_present,  # pyright: ignore[reportPrivateUsage]
    _kind_database,  # pyright: ignore[reportPrivateUsage]
    _linked_views,  # pyright: ignore[reportPrivateUsage]
    _no_access,  # pyright: ignore[reportPrivateUsage]
    _page_count,  # pyright: ignore[reportPrivateUsage]
    _shared_databases,  # pyright: ignore[reportPrivateUsage]
    _teardown,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.application.fixture_provider import restore_probe
from money_machine.assets.fixture_bundle import sha
from money_machine.domain.enums import BranchOutcome
from money_machine.domain.models.common import (
    ArtifactReference,
    CheckResult,
    EvidenceReference,
)
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.models.products import BuildResult, ProductQAResult
from money_machine.integrations.notion.domain import (
    NotionCalloutBlock,
    NotionDatabase,
    NotionFormula,
    NotionPage,
    NotionTextBlock,
)
from money_machine.integrations.notion.fixture_adapter import FixtureNotionAdapter

MANIFEST_ROLE = "primary_build_manifest"
_REFERENCE_KEYS = ("page_id", "shell_block_id", "workspace_id")


@dataclass(frozen=True, slots=True)
class _Check:
    """One named predicate and the defect code a failure records."""

    name: str
    defect_code: str
    passed: bool


async def evaluate_primary_product_qa(
    spec: ProductSpec,
    build: BuildResult,
    snapshot: bytes,
    checkpoint: bytes,
    *,
    result_id: UUID,
    recorded_at: datetime,
) -> ProductQAResult:
    """Judge one completed primary build from immutable evidence bytes.

    ``spec`` is the pinned ProductSpec, ``build`` the A07 ``BuildResult`` whose
    manifest artifact the checks cite, and ``snapshot``/``checkpoint`` the exact
    saved ``fixture-notion.json`` and ``build-checkpoint.json`` bytes. The
    function only reads those bytes and their in-memory restoration; it writes
    nothing and calls no adapter mutation.
    """
    pinned = require_spec(spec)
    moment = require_datetime(recorded_at)
    _require_result_id(result_id)
    manifest = _require_primary_build(pinned, build)
    stored = _parse_checkpoint(checkpoint)
    _require_checkpoint_binding(stored, pinned, build)
    probe = _restore_snapshot(snapshot)
    _require_snapshot_binding(probe, stored, pinned)

    checks = _run_checks(probe, stored, pinned)
    evidence = (
        _evidence(
            result_id,
            "manifest",
            "primary_build_manifest",
            f"primary-qa/{pinned.spec_id}/manifest",
            manifest.sha256,
            manifest,
            moment,
        ),
        _evidence(
            result_id,
            "checkpoint",
            "primary_build_checkpoint",
            f"primary-qa/{pinned.spec_id}/checkpoint",
            sha(checkpoint),
            manifest,
            moment,
        ),
        _evidence(
            result_id,
            "snapshot",
            "primary_build_snapshot",
            f"primary-qa/{pinned.spec_id}/snapshot",
            sha(snapshot),
            manifest,
            moment,
        ),
    )
    failed = tuple(check for check in checks if not check.passed)
    results = tuple(
        CheckResult(
            name=check.name,
            passed=check.passed,
            defect_code=None if check.passed else check.defect_code,
            evidence=evidence,
        )
        for check in checks
    )
    return ProductQAResult(
        result_id=result_id,
        build_result_id=build.result_id,
        checked_artifact_ids=(manifest.artifact_id,),
        outcome=BranchOutcome.FAIL if failed else BranchOutcome.PASS,
        checks=results,
        defect_codes=tuple(dict.fromkeys(check.defect_code for check in failed)),
        evidence=evidence,
        completed_at=moment,
    )


def _require_result_id(result_id: object) -> None:
    if type(result_id) is not UUID:
        raise ProductBuildError("primary qa result identity must be a UUID")


def _require_primary_build(spec: ProductSpec, build: object) -> ArtifactReference:
    """The manifest artifact of a completed primary build bound to the spec."""
    if type(build) is not BuildResult:
        raise ProductBuildError("primary qa requires a validated BuildResult")
    if (build.workflow_id, build.product_id, build.spec_id) != (
        spec.workflow_id,
        spec.product_id,
        spec.spec_id,
    ):
        raise ProductBuildError("primary qa BuildResult does not match the ProductSpec")
    if (
        build.build_kind != BUILD_KIND_PRIMARY
        or build.build_version != BUILD_VERSION
        or build.checkpoint_names != BUILD_PHASES
    ):
        raise ProductBuildError("primary qa requires a completed primary build")
    references = build.provider_object_references
    if set(references) != set(_REFERENCE_KEYS) or any(
        type(value) is not str or value == "" for value in references.values()
    ):
        raise ProductBuildError("primary qa BuildResult has no verified provider references")
    manifests = tuple(
        artifact for artifact in build.artifacts if artifact.logical_role == MANIFEST_ROLE
    )
    if len(manifests) != 1:
        raise ProductBuildError("primary qa requires one primary build manifest artifact")
    manifest = manifests[0]
    if manifest.media_type != "application/json":
        raise ProductBuildError("primary qa manifest artifact is not JSON")
    return manifest


def _parse_checkpoint(data: object) -> ProductBuildCheckpoint:
    """Parse and integrity-check the saved checkpoint bytes without a path."""
    if type(data) is not bytes or not data:
        raise ProductBuildError("primary qa checkpoint evidence is missing")
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise ProductBuildError("primary qa checkpoint evidence is not text") from None
    if not text.endswith("\n"):
        raise ProductBuildError("primary qa checkpoint evidence is incomplete")
    try:
        decoded = cast(object, json.loads(text))
    except (ValueError, RecursionError):
        raise ProductBuildError("primary qa checkpoint evidence is not verified") from None
    if type(decoded) is not dict:
        raise ProductBuildError("primary qa checkpoint evidence is not verified")
    raw = cast(dict[object, object], decoded)
    if PROGRESS_KEY not in raw:
        raise ProductBuildError("primary qa checkpoint evidence is not verified")
    payload = {key: value for key, value in raw.items() if key != PROGRESS_KEY}
    try:
        _validate_progress(raw[PROGRESS_KEY], payload.get("checkpoint_names"), raw)
        stored = parse_aesthetics_checkpoint(payload)
    except (ValueError, RecursionError):
        raise ProductBuildError("primary qa checkpoint evidence is not verified") from None
    if stored.checkpoint_names != BUILD_PHASES or stored.next_phase != BUILD_PHASES_COMPLETE:
        raise ProductBuildError("primary qa requires all six primary phases")
    return stored


def _require_checkpoint_binding(
    stored: ProductBuildCheckpoint, spec: ProductSpec, build: BuildResult
) -> None:
    require_same_spec(stored, spec)
    references = build.provider_object_references
    recorded = (stored.page_id, stored.shell_block_id, stored.workspace_id)
    expected = (
        references["page_id"],
        references["shell_block_id"],
        references["workspace_id"],
    )
    if recorded != expected:
        raise ProductBuildError("primary qa checkpoint does not match the BuildResult")


def _restore_snapshot(data: object) -> FixtureNotionAdapter:
    if type(data) is not bytes or not data:
        raise ProductBuildError("primary qa snapshot evidence is missing")
    try:
        return restore_probe(data)
    except ProductBuildError:
        raise ProductBuildError("primary qa snapshot evidence is not verified") from None


def _require_snapshot_binding(
    probe: FixtureNotionAdapter, stored: ProductBuildCheckpoint, spec: ProductSpec
) -> None:
    """The snapshot must be the saved state the checkpoint and build describe."""
    workspaces = tuple(probe.workspaces.values())
    if len(workspaces) != 1 or workspaces[0].id != stored.workspace_id:
        raise ProductBuildError("primary qa snapshot workspace is not verified")
    home = probe.pages.get(stored.page_id)
    if type(home) is not NotionPage:
        raise ProductBuildError("primary qa snapshot home page is missing")
    if (
        home.title != spec.title
        or home.parent_type != "workspace"
        or home.parent_id != stored.workspace_id
        or home.is_published is not False
    ):
        raise ProductBuildError("primary qa snapshot home page is not verified")
    properties = home.properties
    if (
        type(properties) is not dict
        or properties.get(SPEC_ID_PROPERTY) != str(spec.spec_id)
        or properties.get(PRODUCT_ID_PROPERTY) != str(spec.product_id)
        or properties.get(SHELL_BLOCK_PROPERTY) != stored.shell_block_id
    ):
        raise ProductBuildError("primary qa snapshot home page is not verified")
    shell = probe.blocks.get(stored.shell_block_id)
    if type(shell) is not NotionCalloutBlock or shell.parent_id != home.id:
        raise ProductBuildError("primary qa snapshot design shell is missing")


def _run_checks(
    probe: FixtureNotionAdapter, stored: ProductBuildCheckpoint, spec: ProductSpec
) -> tuple[_Check, ...]:
    """Primary predicates only; no variant or public-link requirement."""
    predicates: tuple[tuple[str, str, Callable[[], bool]], ...] = (
        ("structure", "PRIMARY_STRUCTURE", lambda: _structure(probe, stored, spec)),
        ("spec_coverage", "SPEC_COVERAGE", lambda: _spec_coverage(probe, stored, spec)),
        ("design_shell", "DESIGN_SHELL", lambda: _design_shell(probe, stored, spec)),
        ("identity_content", "IDENTITY_CONTENT", lambda: _teardown(probe, stored, spec)),
        ("linked_views", "LINKED_VIEWS", lambda: _linked_views(probe, stored)),
        (
            "formulas_compile",
            "FORMULAS_COMPILE",
            lambda: _stored_formulas_compile(probe, stored, spec),
        ),
        (
            "notification_row",
            "NOTIFICATION_ROW",
            lambda: _notification_row(probe, stored, spec),
        ),
        ("palette", "PALETTE", lambda: _palette(probe, stored, spec)),
        ("page_count", "PAGE_COUNT", lambda: _page_count(probe, stored, "")),
        (
            "isolation",
            "ISOLATION",
            lambda: _no_access(probe) and _cross_catalogue(probe, stored),
        ),
    )
    checks: list[_Check] = []
    for name, defect_code, predicate in predicates:
        try:
            passed = bool(predicate())
        except ProductBuildError:
            passed = False
        checks.append(_Check(name=name, defect_code=defect_code, passed=passed))
    return tuple(checks)


def _stored_formulas_compile(
    probe: FixtureNotionAdapter, stored: ProductBuildCheckpoint, spec: ProductSpec
) -> bool:
    """Compile the recorded formulas against the saved schema and compare with the spec."""
    notice = stored.notification_dashboard
    if notice is None:
        return False
    generated = _generated(spec)
    recorded = {(kind, name): prop_id for kind, name, prop_id in notice.formulas}
    expected_keys = {(generated.databases[name], name) for name in generated.expressions}
    if (
        not expected_keys
        or recorded.keys() != expected_keys
        or len(recorded) != len(notice.formulas)
    ):
        return False
    for name, expected in generated.expressions.items():
        kind = generated.databases[name]
        database = _kind_database(probe, stored, kind)
        if database is None:
            return False
        matches = [prop for prop in database.properties if prop.name == name]
        if len(matches) != 1:
            return False
        prop = matches[0]
        formula = prop.config.get("formula")
        if (
            prop.id != recorded[kind, name]
            or prop.type != "formula"
            or type(formula) is not NotionFormula
            or formula.id != prop.id
            or formula.name != name
            or not _formula_compiles(
                probe, stored, kind, name, formula.expression, generated.result_types[name]
            )
            or formula.expression != expected
        ):
            return False
    return True


def _notification_row(
    probe: FixtureNotionAdapter, stored: ProductBuildCheckpoint, spec: ProductSpec
) -> bool:
    """Check the dashboard's saved row identity, placement, and sample references."""
    notice = stored.notification_dashboard
    if notice is None:
        return False
    database = probe.databases.get(notice.database_id)
    if (
        type(database) is not NotionDatabase
        or database.id != notice.database_id
        or database.title != _DATABASE_TITLE
        or database.parent_id != stored.page_id
        or database.parent_type != _DATABASE_PARENT
    ):
        return False
    _require_row(probe, spec, notice)
    return True


def _structure(
    probe: FixtureNotionAdapter, stored: ProductBuildCheckpoint, spec: ProductSpec
) -> bool:
    try:
        require_completed_aesthetics(probe, stored, spec)
    except ProductBuildError:
        return False
    return True


def _spec_coverage(
    probe: FixtureNotionAdapter, stored: ProductBuildCheckpoint, spec: ProductSpec
) -> bool:
    """Hubs and tier databases still match the pinned spec."""
    return _hubs_present(probe, stored, spec) and _shared_databases(probe, stored, spec)


def _design_shell(
    probe: FixtureNotionAdapter, stored: ProductBuildCheckpoint, spec: ProductSpec
) -> bool:
    home = probe.pages.get(stored.page_id)
    shell = probe.blocks.get(stored.shell_block_id)
    return (
        type(home) is NotionPage
        and type(shell) is NotionCalloutBlock
        and shell.parent_id == home.id
        and shell.content == design_shell_content(spec)
        and shell.icon == DESIGN_SHELL_ICON
    )


def _palette(
    probe: FixtureNotionAdapter, stored: ProductBuildCheckpoint, spec: ProductSpec
) -> bool:
    """Primary accents, sample blocks, and hub marks, without variant copies."""
    record = stored.aesthetics
    if record is None:
        return False
    tokens = spec.palette_tokens
    hubs = spec.hubs
    if not tokens or len(record.accents) != len(tokens) or len(record.samples) != len(hubs):
        return False
    if len(record.marks) != len(stored.identity_hubs):
        return False
    if tuple(name for name, _block_id in record.accents) != tuple(token.name for token in tokens):
        return False
    if tuple(name for name, _block_id in record.samples) != tuple(hub.name for hub in hubs):
        return False
    if tuple(page_id for page_id, _icon, _cover in record.marks) != tuple(
        hub.page_id for hub in stored.identity_hubs
    ):
        return False
    for (name, block_id), token in zip(record.accents, tokens, strict=True):
        block = probe.blocks.get(block_id)
        if (
            name != token.name
            or type(block) is not NotionCalloutBlock
            or block.parent_id != stored.page_id
            or block.icon != AESTHETIC_ICON
            or block.content != accent_content(token.name, token.hex)
        ):
            return False
    hub_pages = {hub.name: hub.page_id for hub in stored.identity_hubs}
    for (name, block_id), hub in zip(record.samples, hubs, strict=True):
        block = probe.blocks.get(block_id)
        if (
            name != hub.name
            or type(block) is not NotionTextBlock
            or block.parent_id != hub_pages.get(hub.name)
            or block.content != sample_content(spec, hub.name)
        ):
            return False
    for index, (page_id, icon, cover) in enumerate(record.marks):
        token = tokens[index % len(tokens)]
        page = probe.pages.get(page_id)
        if (
            type(page) is not NotionPage
            or icon != hub_icon(token)
            or cover != hub_cover(token)
            or page.icon != icon
            or page.cover != cover
        ):
            return False
    return True


def _evidence(
    result_id: UUID,
    name: str,
    evidence_type: str,
    source_reference: str,
    digest: str,
    manifest: ArtifactReference,
    observed_at: datetime,
) -> EvidenceReference:
    """Deterministic evidence that names the manifest artifact it links to."""
    return EvidenceReference(
        evidence_id=uuid5(result_id, f"primary-qa:{name}"),
        evidence_type=evidence_type,
        source_reference=source_reference,
        observed_at=observed_at,
        sha256=digest,
        artifact_id=manifest.artifact_id,
        producing_job_id=manifest.producing_job_id,
        safe_summary=f"Immutable A07 primary build {name} evidence",
    )
