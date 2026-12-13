"""Fixture library product path; no worker or live provider is commissioned."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import cast
from uuid import uuid5

from money_machine.agents.contracts.merchandising import (
    BuiltVariant,
    FactKey,
    FreeGiftConfig,
    MerchandisingInput,
    NotificationDashboardBehaviour,
    ProductFact,
    SupportConfig,
    encode_dashboard,
    encode_free_gift,
    encode_support,
    money_text,
)
from money_machine.agents.implementations.merchandising import configured_listing_rules
from money_machine.agents.implementations.notion_aesthetics import (
    build_aesthetics_and_content_completion,
)
from money_machine.agents.implementations.notion_dashboard import build_dashboard_and_navigation
from money_machine.agents.implementations.notion_fact_ledger import run_fact_ledger
from money_machine.agents.implementations.notion_hubs import build_identity_specific_hubs
from money_machine.agents.implementations.notion_notifications import build_notification_dashboard
from money_machine.agents.implementations.notion_product_builder import (
    BUILD_PHASES,
    BUILD_PHASES_COMPLETE,
    DESIGN_SHELL_ICON,
    PRODUCT_ID_PROPERTY,
    SHELL_BLOCK_PROPERTY,
    ProductBuildCheckpoint,
    ProductBuildError,
    build_top_level_page_and_design_shell,
    design_shell_content,
    find_spec_page,
    require_same_spec,
    require_spec,
    require_workspace_id,
)
from money_machine.agents.implementations.notion_progress import load_payload
from money_machine.agents.implementations.notion_qa import run_product_qa
from money_machine.agents.implementations.notion_shared_databases import build_shared_databases
from money_machine.agents.implementations.notion_variants import (
    _validate_earlier_phases,  # pyright: ignore[reportPrivateUsage]
    build_variants,
    load_variant_checkpoint,
)
from money_machine.application.fixture_provider import durable_probe
from money_machine.assets.fixture_bundle import write_json
from money_machine.config.loader import load_yaml_model
from money_machine.config.settings import ProductRulesConfig
from money_machine.domain.models.product_spec import ProductSpec as BuildSpec
from money_machine.domain.models.products import ProductSpec
from money_machine.integrations.notion.domain import NotionCalloutBlock, NotionPage
from money_machine.integrations.notion.fixture_adapter import FixtureNotionAdapter
from money_machine.persistence.tables import Job
from money_machine.persistence.unit_of_work import UnitOfWork

ROOT = Path(__file__).resolve().parents[3]
SPEC_BINDING = "product-spec.json"


def _canonical_spec(spec: BuildSpec) -> str:
    return json.dumps(spec.model_dump(mode="json"), sort_keys=True)


def _load_spec_binding(directory: Path) -> dict[str, object] | None:
    """Read the canonical full-spec binding without touching the build directory."""
    path = directory / SPEC_BINDING
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise ProductBuildError("fixture spec binding could not be read") from None
    try:
        payload: object = json.loads(raw)
    except (ValueError, RecursionError):
        raise ProductBuildError("fixture spec binding is invalid") from None
    if type(payload) is not dict:
        raise ProductBuildError("fixture spec binding is invalid")
    return cast(dict[str, object], payload)


def _require_bound_spec(binding: dict[str, object], spec: BuildSpec) -> None:
    """Refuse a replay whose complete spec, not only its ids and palette, differs."""
    if json.dumps(binding, sort_keys=True) != _canonical_spec(spec):
        raise ProductBuildError("fixture build is bound to a different ProductSpec")


def _write_spec_binding(directory: Path, spec: BuildSpec) -> None:
    write_json(directory / SPEC_BINDING, spec.model_dump(mode="json"))


def _snapshot_property(page: NotionPage, name: str) -> str | None:
    value = page.properties.get(name)
    if value is None:
        return None
    if type(value) is not str:
        raise ProductBuildError(f"fixture provider snapshot property {name} is invalid")
    return value


def _require_phase_one_snapshot(spec: BuildSpec, probe: FixtureNotionAdapter) -> None:
    """Refuse a checkpoint-less snapshot that is not this spec's phase-one state.

    Only in-memory reads happen here, so a refusal leaves the snapshot byte-identical.
    A crash before the phase-one checkpoint can leave the page, the shell, or both.
    """
    workspace_id = require_workspace_id(probe)
    if probe.databases or probe.views or probe.linked_views:
        raise ProductBuildError("fixture provider snapshot has later build state")
    page = find_spec_page(probe, str(spec.spec_id))
    if page is None:
        if probe.pages or probe.blocks:
            raise ProductBuildError("fixture provider snapshot belongs to a different ProductSpec")
        return
    if len(probe.pages) != 1:
        raise ProductBuildError("fixture provider snapshot has later build state")
    if page.parent_type != "workspace" or page.parent_id != workspace_id:
        raise ProductBuildError("fixture provider snapshot page is not top level")
    if page.title != spec.title:
        raise ProductBuildError("fixture provider snapshot page does not match the ProductSpec")
    if _snapshot_property(page, PRODUCT_ID_PROPERTY) != str(spec.product_id):
        raise ProductBuildError("fixture provider snapshot page does not match the ProductSpec")
    if page.is_published is not False:
        raise ProductBuildError("fixture provider snapshot page is published")
    children = [block for block in probe.blocks.values() if block.parent_id == page.id]
    if len(children) != len(probe.blocks):
        raise ProductBuildError("fixture provider snapshot has later build state")
    marked = _snapshot_property(page, SHELL_BLOCK_PROPERTY)
    if not children:
        if marked is not None:
            raise ProductBuildError("fixture provider snapshot design shell is missing")
        return
    expected = design_shell_content(spec)
    shells = [
        block
        for block in children
        if type(block) is NotionCalloutBlock
        and block.content == expected
        and block.icon == DESIGN_SHELL_ICON
    ]
    if len(children) != 1 or len(shells) != 1:
        raise ProductBuildError("fixture provider snapshot has later build state")
    if marked is not None and marked != shells[0].id:
        raise ProductBuildError("fixture provider snapshot design shell does not match the page")


def merchandising_spec(spec: BuildSpec) -> ProductSpec:
    """Explicit lossless concept bridge; build-only design fields stay in source spec."""
    if spec.lineage_kind != "ORIGINAL" or spec.research_run_id is None:
        raise ValueError("fixture bridge requires an original research-backed spec")
    rules = load_yaml_model(ROOT / "config/product_rules.yaml", ProductRulesConfig)
    return ProductSpec(
        spec_id=spec.spec_id,
        product_id=spec.product_id,
        workflow_id=spec.workflow_id,
        version=spec.version,
        lineage_kind=spec.lineage_kind,
        identity=spec.identity,
        base_category=spec.base_category,
        buyer_problem=spec.buyer_problem,
        title=spec.title,
        tier=spec.tier,
        real_price=spec.real_price,
        anchor_price=spec.anchor_price,
        currency=spec.currency,
        shape_rules=rules.product_shape_rules(),
        hubs=tuple(hub.name for hub in spec.hubs),
        colour_variants=spec.colour_variants,
        features=(spec.flagship_feature, "Shared databases"),
        experiment_plan=spec.experiment_hypothesis,
        concept_fingerprint=spec.concept_fingerprint,
        source_evidence=spec.evidence,
        created_at=spec.created_at,
    )


async def build_primary_fixture(
    spec: BuildSpec,
    directory: Path,
    when: datetime,
) -> tuple[FixtureNotionAdapter, ProductBuildCheckpoint]:
    """Run or resume the six primary phases against a durable simulation probe.

    A replay is checked against the complete canonical ``product-spec.json`` binding
    before any phase runs. A checkpoint-less snapshot is validated as phase-one state
    before it is touched, so a foreign or later-state orphan is refused unmodified.
    """
    require_spec(spec)
    checkpoint = directory / "build-checkpoint.json"
    snapshot = directory / "fixture-notion.json"
    saved = load_payload(checkpoint, allow_unrecoverable=True).payload
    completed = saved["checkpoint_names"] if saved is not None else []
    binding = _load_spec_binding(directory)
    if binding is not None:
        _require_bound_spec(binding, spec)
    elif saved is not None:
        raise ProductBuildError("fixture build has no canonical ProductSpec binding")
    probe = durable_probe(
        snapshot, require_existing=saved is not None, primary_spec=spec if saved is None else None
    )
    if saved is None:
        _require_phase_one_snapshot(spec, probe)
        if binding is None:
            _write_spec_binding(directory, spec)
    stages = (
        build_top_level_page_and_design_shell,
        build_shared_databases,
        build_dashboard_and_navigation,
        build_identity_specific_hubs,
        build_notification_dashboard,
        build_aesthetics_and_content_completion,
    )
    for name, stage in zip(BUILD_PHASES, stages, strict=True):
        if not isinstance(completed, list) or name not in completed:
            built = await stage(spec, probe, checkpoint, recorded_at=when)
            # Some phases update fixture objects directly after their last adapter call.
            # A read through the durable adapter snapshots those changes before the next phase.
            await probe.inspect_page(built.page_id)

    # Verify persisted state even when this call just wrote the last checkpoint.
    if completed != list(BUILD_PHASES):
        probe = durable_probe(snapshot, require_existing=True)
    built, created = load_variant_checkpoint(checkpoint)
    require_same_spec(built, spec)
    # Share the primary checks used by variant recovery, including the allowance
    # for durable variant and QA objects alongside the original product.
    _validate_earlier_phases(probe, built, spec, created)
    if len(built.database_ids) != 6 or len(built.identity_hubs) != len(spec.hubs):
        raise ValueError("base structure failed: shared databases or hubs")
    return probe, replace(built, next_phase=BUILD_PHASES_COMPLETE, variants=())


async def build_product(
    spec: BuildSpec,
    directory: Path,
    when: datetime,
    *,
    uow: UnitOfWork | None = None,
    build_job: Job | None = None,
) -> tuple[FixtureNotionAdapter, ProductBuildCheckpoint]:
    """Run all existing builder phases, structural gate, variants, QA and ledger."""
    probe, _ = await build_primary_fixture(spec, directory, when)
    checkpoint = directory / "build-checkpoint.json"
    built = await build_variants(spec, probe, checkpoint, recorded_at=when)
    if uow is not None and build_job is not None:
        from money_machine.application.fixture_qa_jobs import run_fixture_qa_jobs

        built = await run_fixture_qa_jobs(uow, build_job, spec, probe, checkpoint, recorded_at=when)
    else:
        built = await run_product_qa(spec, probe, checkpoint, recorded_at=when)
    if built.qa is None or built.qa.verdict != "PASS" or not all(ok for _, ok in built.qa.checks):
        raise ValueError("real product QA blocked")
    built = await run_fact_ledger(spec, probe, checkpoint, recorded_at=when)
    if built.fact_ledger is None or built.fact_ledger.verdict != "PASS":
        raise ValueError("fact ledger blocked")
    return probe, built


def merchandising_request(spec: BuildSpec, built) -> MerchandisingInput:
    """Project checked ledger facts and explicit fixture policies into typed claims."""
    built_links = tuple(row.secret_link for row in built.variants)
    if not built_links or any(not isinstance(link, str) or link == "" for link in built_links):
        raise ValueError("variant secret link is missing")
    if len(set(built_links)) != len(built_links):
        raise ValueError("variant secret links are not distinct")
    product = merchandising_spec(spec)
    ledger = dict(built.fact_ledger.facts)
    # Devices remain explicitly unverified, as the existing QA records. No compatibility
    # claim is invented. Support/gift are explicit fixture offers, never live services.
    dashboard = NotificationDashboardBehaviour(present=True, outputs=("Notification dashboard",))
    support = SupportConfig(offered=False)
    gift = FreeGiftConfig(offered=True, name="Starter checklist", community="Fixture circle")
    values: dict[FactKey, str] = {
        "page_count": ledger["page_count"],
        "hubs": "|".join(product.hubs),
        "colour_names": "|".join(product.colour_variants),
        "features": "|".join(product.features),
        "shop_name": "Fixture Shop",
        "price": money_text(product.real_price),
        "anchor_price": money_text(product.anchor_price),
        "currency": product.currency,
        "identity": product.identity,
        "base_category": product.base_category,
        "buyer_problem": product.buyer_problem,
        "support": encode_support(support),
        "free_gift": encode_free_gift(gift),
        "dashboard_outputs": encode_dashboard(dashboard),
        "supported_devices": ledger["supported_devices"],
        "secret_links": built.variants[0].secret_link,
    }
    facts = tuple(
        ProductFact(
            fact_id=uuid5(product.spec_id, key),
            product_id=product.product_id,
            spec_id=product.spec_id,
            fact_key=key,
            fact_value=value,
        )
        for key, value in values.items()
    )
    return MerchandisingInput(
        spec=product,
        facts=facts,
        hubs=product.hubs,
        page_count=int(ledger["page_count"]),
        variants=tuple(
            BuiltVariant(
                name=row.name,
                colour="#" + hashlib.sha256(row.name.encode()).hexdigest()[:6].upper(),
                secret_link=row.secret_link,
            )
            for row in built.variants
        ),
        notification_dashboard=dashboard,
        shop_name=values["shop_name"],
        price=product.real_price,
        anchor_price=product.anchor_price,
        support=support,
        free_gift=gift,
        rules=configured_listing_rules(),
    )
