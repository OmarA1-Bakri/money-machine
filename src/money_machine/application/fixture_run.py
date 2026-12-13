"""Explicit fixture application, persisting real library outputs in canonical tables."""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import yaml
from pydantic import TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from money_machine.agents.base import AgentContext
from money_machine.agents.contracts.product_strategy import (
    ProductStrategyInput,
    ProductStrategyResult,
)
from money_machine.agents.implementations.market_research import MarketResearchAgent
from money_machine.agents.implementations.merchandising import merchandise
from money_machine.agents.implementations.notion_dashboard import parse_dashboard_checkpoint
from money_machine.agents.implementations.notion_hubs import parse_identity_hubs_checkpoint
from money_machine.agents.implementations.notion_notifications import parse_notification_checkpoint
from money_machine.agents.implementations.notion_product_builder import (
    BUILD_PHASES,
    PRODUCT_ID_PROPERTY,
    find_spec_page,
    parse_checkpoint,
    require_same_spec,
    require_workspace_id,
)
from money_machine.agents.implementations.notion_progress import load_payload
from money_machine.agents.implementations.notion_shared_databases import (
    parse_shared_databases_checkpoint,
)
from money_machine.agents.implementations.notion_variants import (
    _validate_earlier_phases,  # pyright: ignore[reportPrivateUsage]
    load_variant_checkpoint,
)
from money_machine.agents.implementations.product_strategy import A05ProductStrategy
from money_machine.agents.registry import AgentRegistry
from money_machine.application.build_spec import (
    BuildSpecError,
    load_build_spec,
    product_spec_record,
    validate_build_spec_prices,
)
from money_machine.application.fixture_product import (
    ROOT,
    _require_phase_one_snapshot,  # pyright: ignore[reportPrivateUsage]
    build_product,
    merchandising_request,
)
from money_machine.application.fixture_provider import durable_probe
from money_machine.assets.draft_listing_successor import create_ready_draft_listing_job
from money_machine.assets.etsy_draft import DraftEvidence
from money_machine.assets.etsy_preflight import (
    EtsyPreflightDraft,
    PreflightBlocked,
    PreflightClaim,
    run_etsy_preflight,
)
from money_machine.assets.fixture_bundle import (
    load_verified_assets,
    persisted_readme_links,
    render_bundle,
    sha,
    validate_delivery_pdfs,
    verify_bundle,
    write_json,
)
from money_machine.domain.enums import AgentRunStatus, JobStatus, RetryClass, SideEffectClass
from money_machine.domain.models.common import SuccessContract
from money_machine.domain.models.jobs import JobEnvelope
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.models.research import ResearchReport
from money_machine.integrations.etsy.draft_client import DraftLedger, EtsyDraftClient
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from money_machine.persistence import tables as t
from money_machine.persistence.database import create_session_factory
from money_machine.persistence.seed import seed
from money_machine.persistence.unit_of_work import UnitOfWork

SIMULATION_EXECUTION_KIND = "deterministic_fixture_library"
RAW_PRODUCT_SPEC_IDENTITY = "raw_product_spec_identity"
STRATEGY_WRAPPER_KEYS = frozenset({"execution_kind", "prompt_used", RAW_PRODUCT_SPEC_IDENTITY})


def fixture_run_namespace(run_id: str) -> UUID:
    """Derive the shared namespace for a fixture journey and its QA handoff."""
    return uuid5(NAMESPACE_URL, "money-machine:fixture:" + run_id)


def _raw_spec_provenance(value: Any) -> dict[str, str]:
    """Validate the explicit record of the ids A05 generated before fixture remapping."""
    if not isinstance(value, dict) or set(value) != {"spec_id", "product_id"}:
        raise BuildSpecError("fixture strategy output raw identity is malformed")
    try:
        spec_id = UUID(str(value["spec_id"]))
        product_id = UUID(str(value["product_id"]))
    except (TypeError, ValueError):
        raise BuildSpecError("fixture strategy output raw identity is malformed") from None
    return {"spec_id": str(spec_id), "product_id": str(product_id)}


def bind_strategy_output(
    output: Any,
    *,
    spec: ProductSpec,
    job_id: UUID,
    run_id: UUID,
    workflow_id: UUID,
    research_run_id: UUID,
) -> dict[str, Any]:
    """Bind the persisted A05 result to the canonical generated spec and product.

    The fixture replaces only the two ids A05 generates locally. The original ids
    remain in an explicit provenance field, while any other disagreement with the
    pinned spec is refused instead of partially rewritten.
    """
    if not isinstance(output, dict):
        raise BuildSpecError("fixture strategy output is malformed")
    payload = {key: value for key, value in output.items() if key not in STRATEGY_WRAPPER_KEYS}
    try:
        result = ProductStrategyResult.model_validate_json(json.dumps(payload))
    except ValueError:
        raise BuildSpecError("fixture strategy output is malformed") from None
    if (result.agent_run_id, result.job_id, result.workflow_id, result.research_run_id) != (
        run_id,
        job_id,
        workflow_id,
        research_run_id,
    ):
        raise BuildSpecError("fixture strategy output disagrees with the canonical run identity")
    raw_spec = result.product_spec
    if raw_spec is None:
        raise BuildSpecError("fixture strategy output has no product spec")
    stored_provenance = output.get(RAW_PRODUCT_SPEC_IDENTITY)
    provenance: dict[str, str] | None
    if raw_spec == spec:
        provenance = (
            _raw_spec_provenance(stored_provenance) if stored_provenance is not None else None
        )
    else:
        remapped = raw_spec.model_copy(
            update={"spec_id": spec.spec_id, "product_id": spec.product_id}
        )
        if remapped != spec:
            raise BuildSpecError("fixture strategy output disagrees with the saved build spec")
        provenance = {
            "spec_id": str(raw_spec.spec_id),
            "product_id": str(raw_spec.product_id),
        }
        if stored_provenance is not None and _raw_spec_provenance(stored_provenance) != provenance:
            raise BuildSpecError("fixture strategy output raw identity is ambiguous")
    canonical = result.model_copy(update={"product_spec": spec}).model_dump(mode="json")
    canonical["execution_kind"] = SIMULATION_EXECUTION_KIND
    canonical["prompt_used"] = False
    if provenance is not None:
        canonical[RAW_PRODUCT_SPEC_IDENTITY] = provenance
    return canonical


class FixtureDraftTransport:
    """Run-scoped fixture marketplace; persistent rows reconcile a killed process."""

    def __init__(self, directory: Path, listing_id: int):
        self.path = directory / "fixture-marketplace.json"
        self.listing_id = listing_id
        self.posts = 0

    def exchange(self, call):
        rows = json.loads(self.path.read_text()) if self.path.exists() else []
        if call.method == "GET":
            offset = int(dict(call.query).get("offset", "0"))
            return {"count": len(rows), "results": rows[offset : offset + 100]}
        if call.method != "POST":
            raise ValueError("fixture transport refuses unsupported mutation")
        row = dict(call.body or ())
        row.update(state="draft", listing_id=self.listing_id)
        rows.append(row)
        write_json(self.path, rows)
        self.posts += 1
        return row


class FixtureRun:
    def __init__(self, run_id: str, root: Path):
        self.run_id = run_id
        self.directory = root.resolve() / run_id / "e2e"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.namespace = fixture_run_namespace(run_id)
        self.when = datetime(2026, 10, 20, 21, 14, 45, tzinfo=UTC)
        receipts_path = self.directory / "receipts.jsonl"
        self.receipts = (
            [json.loads(line) for line in receipts_path.read_text().splitlines()]
            if receipts_path.exists()
            else []
        )
        if any(row.get("run_id") != run_id for row in self.receipts):
            raise ValueError("fixture receipt run disagrees")

    def key(self, label: str):
        return uuid5(self.namespace, label)

    def receipt(self, stage, implementation, output, job=None):
        row = dict(
            run_id=self.run_id,
            stage=stage,
            implementation=implementation,
            mode="fixture",
            execution_kind="deterministic_fixture_library",
            prompt_used=False,
            outcome="RECORDED",
            input_id=str(self.key("workflow")),
            output_id=str(output),
            job_id=str(job.id) if job else None,
        )
        if row in self.receipts:
            return
        if any(item["stage"] == stage for item in self.receipts):
            raise ValueError("fixture receipt stage disagrees")
        self.receipts.append(row)
        (self.directory / "receipts.jsonl").write_text(
            "".join(json.dumps(item, sort_keys=True) + "\n" for item in self.receipts)
        )

    async def job(self, session, name, agent):
        row = await session.get(t.Job, self.key(name))
        if row is None:
            row = t.Job(
                id=self.key(name),
                workflow_id=self.key("workflow"),
                job_type=name,
                object_type="products",
                object_id=self.key("product"),
                owner_agent_id=agent,
                status="RUNNING",
                input={"mode": "fixture", "run_id": self.run_id},
                success_contract={"output_model": "FixtureLibraryOutput"},
                scheduled_at=self.when,
                idempotency_key=f"fixture:{self.run_id}:{name}",
                side_effect_class="NONE",
                retry_class="SAFE",
                allowed_mode="simulation",
                created_at=self.when,
                updated_at=self.when,
            )
            session.add(row)
            await session.flush()
        return row

    async def agent_run(self, session, job, output):
        definition = (
            await session.scalars(
                select(t.AgentDefinition).where(t.AgentDefinition.agent_id == job.owner_agent_id)
            )
        ).one()
        runtime = AgentRegistry.from_yaml(ROOT).get(job.owner_agent_id)
        prompt = (
            await session.scalars(
                select(t.PromptVersion).where(
                    t.PromptVersion.prompt_reference == runtime.system_prompt_reference
                )
            )
        ).one_or_none()
        if prompt is None:
            matches = tuple(
                (ROOT / "src/money_machine/agents/prompts").glob(job.owner_agent_id + "_*.md")
            )
            if len(matches) != 1:
                raise ValueError("fixture agent source prompt is ambiguous")
            source_path = matches[0].relative_to(ROOT)
            prompt = t.PromptVersion(
                id=self.key("prompt:" + job.owner_agent_id),
                prompt_reference=runtime.system_prompt_reference,
                version=1,
                sha256=sha(matches[0].read_bytes()),
                source_path=str(source_path),
            )
            session.add(prompt)
            await session.flush()
        source = ROOT / prompt.source_path
        if sha(source.read_bytes()) != prompt.sha256:
            raise ValueError("prompt source hash mismatch")
        row = await session.get(t.AgentRun, self.key(job.job_type + ":run"))
        if row is None:
            row = t.AgentRun(
                id=self.key(job.job_type + ":run"),
                job_id=job.id,
                agent_definition_id=definition.id,
                agent_id=definition.agent_id,
                agent_definition_version=definition.contract_version,
                prompt_version_id=prompt.id,
                prompt_reference=prompt.prompt_reference,
                prompt_sha256=prompt.sha256,
                status="SUCCESS",
                output={
                    "execution_kind": "deterministic_fixture_library",
                    "prompt_used": False,
                    **output,
                },
                started_at=self.when,
                completed_at=self.when,
                token_count=0,
                cost_usd=0,
            )
            session.add(row)
            await session.flush()
        return row, prompt, runtime

    async def research(self, session, workflow, job):
        from datetime import timedelta
        from decimal import Decimal

        from money_machine.domain.models.research import (
            CandidateProfile,
            ListingObservation,
            ShopObservation,
            ShortlistAnalysis,
        )

        existing = (
            await session.scalars(select(t.ResearchRun).where(t.ResearchRun.job_id == job.id))
        ).one_or_none()
        if existing is None:
            return await MarketResearchAgent().execute(workflow.id, job, UnitOfWork(session))
        if existing.completed_at is None:
            raise ValueError("incomplete research requires reconciliation; no duplicate collection")
        listings = list(
            (
                await session.scalars(
                    select(t.MarketListingObservation).where(
                        t.MarketListingObservation.research_run_id == existing.id
                    )
                )
            ).all()
        )
        shops = list(
            (
                await session.scalars(
                    select(t.MarketShopObservation).where(
                        t.MarketShopObservation.research_run_id == existing.id
                    )
                )
            ).all()
        )
        candidates = list(
            (
                await session.scalars(
                    select(t.ProductCandidate)
                    .where(t.ProductCandidate.research_run_id == existing.id)
                    .order_by(t.ProductCandidate.created_at, t.ProductCandidate.id)
                )
            ).all()
        )
        profiles: list[CandidateProfile] = []
        for candidate in candidates:
            matching = [
                row
                for row in listings
                if row.identity_niche == candidate.identity
                and row.base_category == candidate.base_category
            ]
            prices = [row.price for row in matching if row.price is not None]
            refs = {row.facts.get("shop_reference") for row in matching}
            related = [row for row in shops if row.shop_reference in refs]
            config = yaml.safe_load((ROOT / "config/research.yaml").read_text())["research"]
            cutoff = existing.completed_at - timedelta(days=config["young_shop_age_days"])
            young = sum(
                1
                for row in related
                if row.shop_opened_on
                and row.shop_opened_on >= cutoff
                and row.shop_sales
                and row.shop_sales >= config["fast_shop_sales_threshold"]
            )
            risks = []
            if not young:
                risks.append("No young-and-fast shops observed")
            if max(prices) > Decimal("15.00"):
                risks.append("High price point may reduce impulse purchases")
            if len(matching) < 5:
                risks.append("Limited market evidence (< 5 observations)")
            profiles.append(
                CandidateProfile(
                    candidate.identity,
                    candidate.base_category,
                    (min(prices), max(prices)),
                    len(matching),
                    len(related),
                    young,
                    "; ".join(risks) if risks else "No significant risks identified",
                )
            )
        profiles.sort(
            key=lambda row: row.observation_count + row.young_fast_shop_count * 2, reverse=True
        )
        return ResearchReport(
            existing.id,
            workflow.id,
            job.id,
            existing.source_policy_version,
            existing.query_terms,
            len(listings),
            len(listings),
            len(shops),
            [
                ListingObservation(
                    row.source_reference,
                    row.title,
                    row.price,
                    row.anchor_price,
                    row.currency,
                    row.identity_niche,
                    row.base_category,
                    row.facts,
                    row.observed_at,
                )
                for row in listings
            ],
            [
                ShopObservation(
                    row.source_reference,
                    row.shop_reference,
                    row.shop_sales,
                    row.shop_opened_on,
                    row.badges,
                    row.observed_at,
                )
                for row in shops
            ],
            ShortlistAnalysis(
                existing.id,
                workflow.id,
                profiles,
                len({row.identity_niche for row in listings}),
                len({row.base_category for row in listings}),
                existing.completed_at,
            ),
            existing.completed_at,
        )

    async def bind_listing_artifacts(self, session, rows):
        """Persist the media membership of the verified immutable package idempotently."""
        expected = {}
        ordinals = {}
        for row in rows:
            name = row["relative_path"]
            role = (
                "listing_image"
                if row["kind"] == "listing_image"
                else "listing_video"
                if row["kind"] == "walkthrough"
                else "delivery_pdf"
                if name == "readme.pdf"
                else "free_gift_pdf"
                if name == "free_gift.pdf"
                else None
            )
            if role is None:
                continue
            ordinal = ordinals.get(role, 0)
            ordinals[role] = ordinal + 1
            identity = self.key("listing-artifact:" + name)
            artifact_id = UUID(row["artifact_id"])
            expected[identity] = (artifact_id, role, ordinal)
            existing = await session.get(t.ListingVersionArtifact, identity)
            if existing is None:
                session.add(
                    t.ListingVersionArtifact(
                        id=identity,
                        listing_version_id=self.key("listing-version"),
                        artifact_id=artifact_id,
                        role=role,
                        ordinal=ordinal,
                    )
                )
            elif (existing.artifact_id, existing.role, existing.ordinal) != expected[identity]:
                raise ValueError("listing artifact membership disagrees")
        if ordinals != {
            "listing_image": 10,
            "listing_video": 1,
            "delivery_pdf": 1,
            "free_gift_pdf": 1,
        }:
            raise ValueError("verified listing media membership is incomplete")
        await session.flush()
        actual = (
            await session.scalars(
                select(t.ListingVersionArtifact).where(
                    t.ListingVersionArtifact.listing_version_id == self.key("listing-version")
                )
            )
        ).all()
        if {row.id: (row.artifact_id, row.role, row.ordinal) for row in actual} != expected:
            raise ValueError("listing has unexpected artifact membership")

    async def load_strategy_spec(self, session: AsyncSession) -> ProductSpec:
        spec = await load_build_spec(
            session,
            spec_id=self.key("spec"),
            product_id=self.key("product"),
            workflow_id=self.key("workflow"),
            version=1,
        )
        job_id = self.key("ProductStrategyJob")
        run_id = self.key("ProductStrategyJob:run")
        if (spec.producing_job_id, spec.producing_agent_run_id) != (job_id, run_id):
            raise BuildSpecError("stored build spec disagrees with fixture strategy identity")
        path = self.directory / "product-spec.json"
        if path.exists():
            try:
                snapshot = json.loads(path.read_bytes())
            except ValueError:
                raise BuildSpecError("fixture spec snapshot is malformed") from None
            if json.dumps(snapshot, sort_keys=True) != json.dumps(
                spec.model_dump(mode="json"), sort_keys=True
            ):
                raise BuildSpecError("fixture spec snapshot disagrees with the saved build spec")
        return spec

    async def _preflight_build(self, session: AsyncSession, *, bound: bool) -> None:
        """Check prior build ownership before creating a binding, seeding or replaying jobs."""
        spec_path = self.directory / "product-spec.json"
        checkpoint = self.directory / "build-checkpoint.json"
        snapshot = self.directory / "fixture-notion.json"
        if not any(path.exists() for path in (spec_path, checkpoint, snapshot)):
            return
        product = await session.get(t.Product, self.key("product"))
        if product is None:
            raise BuildSpecError("fixture build snapshot has no saved product")
        if not bound:
            raise BuildSpecError("fixture build has no database binding")
        spec = await self.load_strategy_spec(session)
        if (product.workflow_id, product.producing_job_id) != (
            spec.workflow_id,
            spec.producing_job_id,
        ):
            raise BuildSpecError("fixture product disagrees with the saved build spec")
        if not checkpoint.exists() and not snapshot.exists():
            return
        if not spec_path.exists():
            raise BuildSpecError("fixture build has no canonical ProductSpec binding")
        probe = durable_probe(snapshot, require_existing=True)
        payload = load_payload(checkpoint, allow_unrecoverable=True).payload
        if payload is None:
            _require_phase_one_snapshot(spec, probe)
            return
        names = payload.get("checkpoint_names")
        if names == list(BUILD_PHASES):
            built, created = load_variant_checkpoint(checkpoint)
            require_same_spec(built, spec)
            _validate_earlier_phases(probe, built, spec, created)
            return
        # A subsequent phase may already have written objects before its checkpoint.
        # Check the primary page without imposing phase one's empty workspace here.
        parsers = (
            parse_checkpoint,
            parse_shared_databases_checkpoint,
            parse_dashboard_checkpoint,
            parse_identity_hubs_checkpoint,
            parse_notification_checkpoint,
        )
        for count, parse in enumerate(parsers, start=1):
            if names == list(BUILD_PHASES[:count]):
                built = parse(payload)
                break
        else:
            raise BuildSpecError("fixture build has an unknown checkpoint phase")
        require_same_spec(built, spec)
        page = find_spec_page(probe, str(spec.spec_id))
        if (
            page is None
            or page.id != built.page_id
            or page.parent_type != "workspace"
            or page.parent_id != built.workspace_id
            or built.workspace_id != require_workspace_id(probe)
            or page.properties.get(PRODUCT_ID_PROPERTY) != str(spec.product_id)
            or page.title != spec.title
            or page.is_published is not False
        ):
            raise BuildSpecError("fixture snapshot disagrees with the saved checkpoint")

    async def execute(self, url):
        engine = create_async_engine(url)
        factory = create_session_factory(engine)
        try:
            async with factory() as session:
                database_name = (
                    await session.execute(text("SELECT current_database()"))
                ).scalar_one()
                binding_path = self.directory / "database-binding.json"
                bound = binding_path.exists()
                if bound:
                    binding = json.loads(binding_path.read_text())
                    if not isinstance(binding, dict) or binding.get("database_name") != (
                        database_name
                    ):
                        raise ValueError("fixture evidence belongs to another database")
                elif (self.directory / "research.json").exists():
                    raise ValueError("unbound prior evidence must be preserved and reconciled")
                await self._preflight_build(session, bound=bound)
                if not bound:
                    write_json(binding_path, {"database_name": database_name})
                existing = await session.get(t.ListingVersion, self.key("listing-version"))
                if existing is not None:
                    spec = await self.load_strategy_spec(session)
                    if (existing.spec_id, existing.product_id) != (spec.spec_id, spec.product_id):
                        raise BuildSpecError("fixture listing disagrees with the saved build spec")
                    rows = verify_bundle(self.directory)
                    for row in rows:
                        artifact = await session.get(t.Artifact, UUID(row["artifact_id"]))
                        if (
                            artifact is None
                            or artifact.sha256 != row["sha256"]
                            or artifact.byte_size != row["byte_size"]
                        ):
                            raise ValueError("artifact database lineage disagrees")
                    product = await session.get(t.Product, self.key("product"))
                    if product is None:
                        raise ValueError("persisted listing has no fixture product")
                    if (product.workflow_id, product.producing_job_id) != (
                        spec.workflow_id,
                        spec.producing_job_id,
                    ):
                        raise BuildSpecError("fixture product disagrees with the saved build spec")
                    workflow = await session.get(t.WorkflowRun, self.key("workflow"))
                    if workflow is None:
                        raise ValueError("persisted listing has no fixture workflow")
                    assets = load_verified_assets(self.directory, rows)
                    await self.validate_persisted_pdfs(session, existing)
                    strategy_run = await session.get(t.AgentRun, self.key("ProductStrategyJob:run"))
                    if (
                        strategy_run is None
                        or strategy_run.token_count != 0
                        or strategy_run.cost_usd != 0
                    ):
                        raise ValueError("fixture strategy provenance cannot be reconciled")
                    prompt = await session.get(t.PromptVersion, strategy_run.prompt_version_id)
                    if (
                        prompt is None
                        or sha((ROOT / prompt.source_path).read_bytes())
                        != strategy_run.prompt_sha256
                    ):
                        raise ValueError("fixture strategy source provenance disagrees")
                    if spec.research_run_id is None:
                        raise BuildSpecError("stored build spec has no fixture research identity")
                    # Every read-only check above runs before the first orphan mutation.
                    canonical_output = bind_strategy_output(
                        strategy_run.output,
                        spec=spec,
                        job_id=self.key("ProductStrategyJob"),
                        run_id=strategy_run.id,
                        workflow_id=workflow.id,
                        research_run_id=spec.research_run_id,
                    )
                    await self.bind_listing_artifacts(session, rows)
                    strategy_run.output = canonical_output
                    self.shop_id = product.shop_id
                    if workflow.completed_at is None:
                        await self.finish_delivery(session, workflow, existing, rows, assets)
                    else:
                        await session.commit()
                    ids = self.ids()
                    write_json(self.directory.parent / "ids.json", ids)
                    return ids
                await seed(session, repository_root=ROOT, shop_name="fixture:" + self.run_id)
                shop = (
                    await session.scalars(
                        select(t.Shop).where(t.Shop.name == "fixture:" + self.run_id)
                    )
                ).one()
                self.shop_id = shop.id
                workflow = await session.get(t.WorkflowRun, self.key("workflow"))
                if workflow is None:
                    workflow = t.WorkflowRun(
                        id=self.key("workflow"),
                        shop_id=shop.id,
                        workflow_type="fixture_recovery",
                        workflow_version=1,
                        product_state="DISCOVERED",
                        started_at=self.when,
                    )
                    session.add(workflow)
                    await session.flush()
                await session.commit()
                research_job = await self.job(session, "MarketResearchJob", "A03")
                await session.commit()
                report_path = self.directory / "research.json"
                if report_path.exists():
                    report = TypeAdapter(ResearchReport).validate_json(report_path.read_text())
                else:
                    report = await self.research(session, workflow, research_job)
                    write_json(
                        report_path, TypeAdapter(ResearchReport).dump_python(report, mode="json")
                    )
                research_job.status = "SUCCEEDED"
                await self.agent_run(
                    session,
                    research_job,
                    TypeAdapter(ResearchReport).dump_python(report, mode="json"),
                )
                self.receipt(
                    "research",
                    "money_machine.agents.implementations.market_research.MarketResearchAgent",
                    report.research_run_id,
                    research_job,
                )
                if (
                    report.observation_count < 25
                    or report.observation_count > 40
                    or len(report.shortlist.candidates) != 5
                ):
                    raise ValueError("research shape violated")
                await session.commit()
                if os.environ.get("MONEY_MACHINE_FIXTURE_INTERRUPT_AFTER") == "research":
                    raise RuntimeError("intentional fixture interruption after durable research")
                strategy_job = await self.job(session, "ProductStrategyJob", "A05")
                strategy_run, prompt, definition = await self.agent_run(session, strategy_job, {})
                strategy_input = ProductStrategyInput(
                    job_id=strategy_job.id,
                    workflow_id=workflow.id,
                    research_run_id=report.research_run_id,
                    candidates=tuple(report.shortlist.candidates),
                )
                strategy_job.input = strategy_input.model_dump(mode="json")
                envelope = JobEnvelope(
                    job_id=strategy_job.id,
                    workflow_id=workflow.id,
                    object_id=self.key("product"),
                    job_type=strategy_job.job_type,
                    object_type="products",
                    owner_agent_id="A05",
                    status=JobStatus.RUNNING,
                    input=strategy_job.input,
                    scheduled_at=self.when,
                    attempt=0,
                    max_attempts=3,
                    idempotency_key=strategy_job.idempotency_key,
                    side_effect_class=SideEffectClass.NONE,
                    retry_class=RetryClass.SAFE,
                    success_contract=SuccessContract(output_model="ProductStrategyResult"),
                )
                spec_path = self.directory / "product-spec.json"
                product = await session.get(t.Product, self.key("product"))
                generated: ProductSpec | None = None
                canonical_output: dict[str, Any] | None = None
                if product is None:
                    if spec_path.exists():
                        raise BuildSpecError("fixture spec snapshot has no saved product")
                    context = AgentContext(
                        envelope,
                        definition,
                        strategy_run.id,
                        (ROOT / prompt.source_path).read_text(),
                        prompt.prompt_reference,
                        prompt.sha256,
                        prompt.version,
                        FakeLLMProvider(),
                        self.when,
                    )
                    result = await A05ProductStrategy().execute(context)
                    if result.status is not AgentRunStatus.SUCCESS:
                        raise ValueError("strategy failed")
                    strategy = ProductStrategyResult.model_validate(result.output, strict=False)
                    if strategy.product_spec is None:
                        raise ValueError("strategy rejected research candidates")
                    # Preserve actual generated concept/prices/hubs/evidence; stable local identity
                    # names this run's first concept. No disconnected fixture ProductSpec.
                    generated_spec = strategy.product_spec.model_copy(
                        update={"spec_id": self.key("spec"), "product_id": self.key("product")}
                    )
                    generated = generated_spec
                    if (
                        generated_spec.version,
                        generated_spec.workflow_id,
                        generated_spec.producing_job_id,
                        generated_spec.producing_agent_run_id,
                        generated_spec.research_run_id,
                    ) != (
                        1,
                        workflow.id,
                        strategy_job.id,
                        strategy_run.id,
                        report.research_run_id,
                    ):
                        raise BuildSpecError(
                            "fixture strategy output disagrees with the canonical run identity"
                        )
                    validate_build_spec_prices(generated_spec)
                    canonical_output = bind_strategy_output(
                        result.output,
                        spec=generated_spec,
                        job_id=strategy_job.id,
                        run_id=strategy_run.id,
                        workflow_id=workflow.id,
                        research_run_id=report.research_run_id,
                    )
                    session.add(
                        t.Product(
                            id=generated_spec.product_id,
                            shop_id=shop.id,
                            workflow_id=workflow.id,
                            producing_job_id=strategy_job.id,
                            identity=generated_spec.identity,
                            base_category=generated_spec.base_category,
                            working_title=generated_spec.title,
                            created_at=self.when,
                        )
                    )
                    await session.flush()
                    session.add(product_spec_record(generated_spec))
                    await session.flush()
                spec = await self.load_strategy_spec(session)
                if generated is not None and spec != generated:
                    raise BuildSpecError("stored build spec disagrees with the generated spec")
                if spec.research_run_id != report.research_run_id:
                    raise BuildSpecError("stored build spec disagrees with fixture research")
                if workflow.completed_at is not None:
                    raise BuildSpecError(
                        "fixture workflow is past phase one but has no saved listing"
                    )
                if canonical_output is None:
                    if spec.research_run_id is None:
                        raise BuildSpecError("stored build spec has no fixture research identity")
                    canonical_output = bind_strategy_output(
                        strategy_run.output,
                        spec=spec,
                        job_id=strategy_job.id,
                        run_id=strategy_run.id,
                        workflow_id=workflow.id,
                        research_run_id=spec.research_run_id,
                    )
                strategy_run.output = canonical_output
                strategy_job.status = "SUCCEEDED"
                self.receipt(
                    "shortlist_score_spec",
                    "money_machine.agents.implementations.product_strategy.A05ProductStrategy",
                    spec.spec_id,
                    strategy_job,
                )
                await session.commit()
                if not spec_path.exists():
                    write_json(spec_path, spec.model_dump(mode="json"))
                build_job = await self.job(session, "ProductBuildJob", "A07")
                await session.commit()
                probe, built = await build_product(
                    spec,
                    self.directory,
                    self.when,
                    uow=UnitOfWork(session),
                    build_job=build_job,
                )
                request = merchandising_request(spec, built)
                copy = merchandise(request)
                # Synchronous Playwright must run outside this event loop.
                rows, assets = await asyncio.to_thread(
                    render_bundle, spec, probe, built, request, copy, self.directory
                )
                if os.environ.get("MONEY_MACHINE_FIXTURE_INTERRUPT_AFTER") == "render":
                    raise RuntimeError("intentional fixture interruption after durable render")
                await self.persist_delivery(
                    session, shop, workflow, spec, built, request, copy, rows, assets, build_job
                )
                return self.ids()
        finally:
            await engine.dispose()

    def ids(self):
        return dict(
            run_id=self.run_id,
            product_id=str(self.key("product")),
            listing_version_id=str(self.key("listing-version")),
            workflow_id=str(self.key("workflow")),
            shop_id=str(self.shop_id),
        )

    async def persist_delivery(
        self, session, shop, workflow, spec, built, request, copy, rows, assets, build_job
    ):
        await self.agent_run(
            session, build_job, {"qa": asdict(built.qa), "fact_ledger": asdict(built.fact_ledger)}
        )
        session.add(
            t.NotionBuild(
                id=self.key("build"),
                product_id=spec.product_id,
                spec_id=spec.spec_id,
                job_id=build_job.id,
                build_kind="PRIMARY",
                build_version=built.build_version,
                checkpoint_names=list(built.checkpoint_names),
                provider_object_references=json.loads(
                    (self.directory / "build-checkpoint.json").read_text()
                )["provider_object_references"],
                completed_at=self.when,
                created_at=self.when,
            )
        )
        await session.flush()
        session.add(
            t.QaResult(
                id=self.key("qa"),
                build_id=self.key("build"),
                job_id=build_job.id,
                outcome=built.qa.verdict,
                checks=[{"name": name, "passed": passed} for name, passed in built.qa.checks],
                defect_codes=[],
                completed_at=self.when,
            )
        )
        for variant in built.variants:
            session.add(
                t.ProductVariant(
                    id=self.key("variant:" + variant.name),
                    product_id=spec.product_id,
                    spec_id=spec.spec_id,
                    variant_name=variant.name,
                    build_version=built.build_version,
                    duplicate_as_template_enabled=True,
                    search_indexing_disabled=True,
                    links_verified_at=self.when,
                    created_at=self.when,
                )
            )
        for fact in request.facts:
            stored_value: dict[str, Any] = {
                "value": fact.fact_value,
                "source": "checked_fixture_ledger_or_explicit_fixture_policy",
            }
            if fact.fact_key == "secret_links":
                stored_value["variant_links"] = [
                    {"name": variant.name, "secret_link": variant.secret_link}
                    for variant in request.variants
                ]
            session.add(
                t.ProductFact(
                    id=fact.fact_id,
                    product_id=spec.product_id,
                    spec_id=spec.spec_id,
                    fact_key=fact.fact_key,
                    fact_value=stored_value,
                    verification_job_id=build_job.id,
                    verified_at=self.when,
                )
            )
        build_job.status = "SUCCEEDED"
        self.receipt(
            "notion_build_variants_qa_facts",
            "money_machine.integrations.notion.fixture_adapter.FixtureNotionAdapter",
            self.key("build"),
            build_job,
        )
        asset_job = await self.job(session, "AssetRenderJob", "A11")
        asset_run, _, _ = await self.agent_run(session, asset_job, {"artifacts": rows})
        for row in rows:
            session.add(
                t.Artifact(
                    id=UUID(row["artifact_id"]),
                    logical_role=f"fixture:{self.run_id}:{row['relative_path']}",
                    media_type="image/png"
                    if row["relative_path"].endswith(".png")
                    else "video/mp4"
                    if row["relative_path"].endswith(".mp4")
                    else "application/pdf"
                    if row["relative_path"].endswith(".pdf")
                    else "application/octet-stream",
                    sha256=row["sha256"],
                    byte_size=row["byte_size"],
                    storage_reference=str(self.directory / row["relative_path"]),
                    producing_job_id=asset_job.id,
                    producing_agent_run_id=asset_run.id,
                    retention_class="fixture_evidence",
                    created_at=self.when,
                )
            )
        await session.flush()
        for index, row in enumerate(rows):
            session.add(
                t.Asset(
                    id=self.key("asset:" + row["relative_path"]),
                    product_id=spec.product_id,
                    artifact_id=UUID(row["artifact_id"]),
                    asset_role=row["kind"],
                    ordinal=index,
                    created_at=self.when,
                )
            )
            for parent in row["parent_artifact_ids"]:
                session.add(
                    t.ArtifactLineage(
                        artifact_id=UUID(row["artifact_id"]), parent_artifact_id=UUID(parent)
                    )
                )
        asset_job.status = "SUCCEEDED"
        self.receipt(
            "merchandising_assets",
            "money_machine.agents.implementations.merchandising.merchandise",
            self.key("listing-version"),
            asset_job,
        )
        tags = tuple(tag.text for tag in copy.draft.tags)
        if len(tags) != 13 or any(len(tag) > 20 for tag in tags):
            raise ValueError("tag gate failed")
        preflight = run_etsy_preflight(
            EtsyPreflightDraft(
                quantity=request.rules.quantity,
                tags=tags,
                images=tuple(
                    row["relative_path"] for row in rows if row["kind"] == "listing_image"
                ),
                videos=len([row for row in rows if row["kind"] == "walkthrough"]),
                claims=tuple(
                    PreflightClaim(claim.stated_value, str(claim.fact_id))
                    for claim in copy.draft.claims
                ),
            )
        )
        if isinstance(preflight, PreflightBlocked) or preflight.outcome.value != "PASS":
            raise ValueError("preflight refused fixture package")
        verify_bundle(self.directory)
        preflight_job = await self.job(session, "EtsyPreflightJob", "A13")
        await self.agent_run(session, preflight_job, preflight.model_dump(mode="json"))
        preflight_job.status = "SUCCEEDED"
        listing = t.EtsyListing(
            id=self.key("listing"),
            shop_id=shop.id,
            product_id=spec.product_id,
            listing_state="DRAFT",
            created_at=self.when,
        )
        session.add(listing)
        await session.flush()
        package = sha(
            json.dumps(
                {
                    "run_id": self.run_id,
                    "draft": copy.draft.model_dump(mode="json"),
                    "artifacts": rows,
                },
                sort_keys=True,
            ).encode()
        )
        version = t.ListingVersion(
            id=self.key("listing-version"),
            listing_id=listing.id,
            product_id=spec.product_id,
            spec_id=spec.spec_id,
            producing_job_id=asset_job.id,
            qa_result_id=self.key("qa"),
            listing_version=1,
            title=copy.draft.title.text,
            description_sections=[
                section.model_dump(mode="json") for section in copy.draft.description_sections
            ],
            tags=list(tags),
            currency=spec.currency,
            price=spec.real_price,
            anchor_price=spec.anchor_price,
            quantity=request.rules.quantity,
            rule_version=request.rules.rule_version,
            package_sha256=package,
            created_at=self.when,
        )
        session.add(version)
        await session.flush()
        await self.bind_listing_artifacts(session, rows)
        session.add(
            t.PreflightResult(
                id=self.key("preflight"),
                listing_version_id=self.key("listing-version"),
                job_id=preflight_job.id,
                outcome="PASS",
                listing_package_sha256=package,
                checks=[check.model_dump(mode="json") for check in preflight.checks],
                repair_job_types=[],
                completed_at=self.when,
            )
        )
        self.receipt(
            "preflight",
            "money_machine.assets.etsy_preflight.run_etsy_preflight",
            self.key("preflight"),
            preflight_job,
        )
        await self.finish_delivery(session, workflow, version, rows, assets)

    async def validate_persisted_pdfs(self, session, version):
        facts = (
            await session.scalars(
                select(t.ProductFact).where(
                    t.ProductFact.spec_id == version.spec_id,
                    t.ProductFact.fact_key == "secret_links",
                )
            )
        ).all()
        variants = (
            await session.scalars(
                select(t.ProductVariant).where(t.ProductVariant.spec_id == version.spec_id)
            )
        ).all()
        if len(facts) != 1 or not variants:
            raise ValueError("fixture PDF checked facts missing")
        expected = persisted_readme_links(
            facts[0].fact_value,
            tuple(variant.variant_name for variant in variants),
        )
        validate_delivery_pdfs(self.directory, expected)

    async def finish_delivery(self, session, workflow, version, rows, assets):
        await session.flush()
        listing = await session.get(t.EtsyListing, version.listing_id)
        spec = await session.get(t.ProductSpec, version.spec_id)
        qa = await session.get(t.QaResult, version.qa_result_id)
        preflight = await session.get(t.PreflightResult, self.key("preflight"))
        if (
            listing is None
            or spec is None
            or qa is None
            or qa.outcome != "PASS"
            or preflight is None
            or preflight.outcome != "PASS"
            or preflight.listing_package_sha256 != version.package_sha256
        ):
            raise ValueError("fixture delivery persisted gates missing")
        await self.validate_persisted_pdfs(session, version)
        tags = tuple(version.tags)
        description = "\n\n".join(section["text"] for section in version.description_sections)
        numeric = int(self.namespace.hex[:13], 16) + 1
        (self.directory / "draft-ledger").mkdir(exist_ok=True)
        transport = FixtureDraftTransport(self.directory, numeric)
        evidence = DraftEvidence(
            product_id=version.product_id,
            spec_version=spec.version,
            shop_id=numeric,
            product_qa="passed",
            claims_passed=True,
            assets=assets,
            pdf_roles=("readme", "free_gift"),
            links_passed=True,
            title=version.title,
            description=description,
            price=str(version.price),
            quantity=version.quantity,
            who_made="i_did",
            when_made="2020_2026",
            taxonomy_id=2078,
        )
        receipt = await create_ready_draft_listing_job(
            evidence,
            EtsyDraftClient(transport, DraftLedger(self.directory / "draft-ledger")),
            UnitOfWork(session),
            workflow_id=workflow.id,
            occurred_at=self.when,
        )
        if os.environ.get("MONEY_MACHINE_FIXTURE_INTERRUPT_AFTER") == "draft":
            raise RuntimeError("intentional fixture interruption after durable draft")
        listing.provider_listing_id = str(receipt.listing_id)
        self.receipt(
            "fixture_etsy_draft",
            "money_machine.application.fixture_run.FixtureDraftTransport",
            receipt.listing_id,
        )
        negative = run_etsy_preflight(
            EtsyPreflightDraft(
                quantity=version.quantity,
                tags=tags,
                images=tuple(
                    row["relative_path"] for row in rows if row["kind"] == "listing_image"
                ),
                videos=len([row for row in rows if row["kind"] == "walkthrough"]),
                claims=(PreflightClaim("Unsupported fixture claim", None),),
            )
        )
        if not isinstance(negative, PreflightBlocked):
            raise ValueError("expected negative did not block")
        blocked = await self.job(session, "ExpectedFixtureNegativeJob", "A13")
        blocked.status = "BLOCKED"
        blocked.input = {
            "mode": "fixture",
            "reason": "Expected fixture negative: unsupported claim has no fact reference",
        }
        if await session.get(t.Incident, self.key("incident")) is None:
            session.add(
                t.Incident(
                    id=self.key("incident"),
                    shop_id=workflow.shop_id,
                    incident_type="LISTING_DEFECT",
                    affected_object_type="listing_versions",
                    affected_object_id=self.key("listing-version"),
                    workflow_id=workflow.id,
                    listing_version_id=self.key("listing-version"),
                    opened_by_job_id=blocked.id,
                    safe_detail={"reason": blocked.input["reason"]},
                    opened_at=self.when,
                )
            )
        if await session.get(t.Decision, self.key("decision")) is None:
            session.add(
                t.Decision(
                    id=self.key("decision"),
                    workflow_id=workflow.id,
                    job_id=blocked.id,
                    decision_type="EXPECTED_FIXTURE_NEGATIVE",
                    branch_outcome="FAIL",
                    product_id=version.product_id,
                    listing_id=listing.id,
                    rule_version=version.rule_version,
                    explanation=blocked.input["reason"],
                    decided_at=self.when,
                )
            )
        await session.flush()
        proof = next(row for row in rows if row["kind"] == "product_structure")
        prior_evidence = (
            await session.scalars(
                select(t.DecisionEvidence).where(
                    t.DecisionEvidence.decision_id == self.key("decision"),
                    t.DecisionEvidence.evidence_type == "fixture_negative",
                )
            )
        ).all()
        if len(prior_evidence) > 1 or (
            prior_evidence
            and (
                prior_evidence[0].artifact_id != UUID(proof["artifact_id"])
                or prior_evidence[0].source_reference != str(self.directory / "receipts.jsonl")
            )
        ):
            raise ValueError("fixture negative evidence disagrees")
        if not prior_evidence:
            session.add(
                t.DecisionEvidence(
                    id=self.key("decision-evidence"),
                    decision_id=self.key("decision"),
                    evidence_type="fixture_negative",
                    source_reference=str(self.directory / "receipts.jsonl"),
                    artifact_id=UUID(proof["artifact_id"]),
                    observed_at=self.when,
                )
            )
        if await session.get(t.IntegrationAccount, self.key("integration")) is None:
            session.add(
                t.IntegrationAccount(
                    id=self.key("integration"),
                    shop_id=workflow.shop_id,
                    provider="fixture",
                    capability_channel="INTERNAL_RENDERER",
                    connection_state="UNCONNECTED",
                    credential_present=False,
                    blocker_code="FIXTURE_ONLY",
                    safe_detail={"mode": "fixture", "reason": "No live provider connection"},
                    checked_at=self.when,
                    created_at=self.when,
                )
            )
        self.receipt(
            "expected_negative",
            "money_machine.assets.etsy_preflight.run_etsy_preflight",
            self.key("decision"),
            blocked,
        )
        workflow.completed_at = datetime.now(UTC)
        await session.commit()
        write_json(self.directory.parent / "ids.json", self.ids())


def run_fixture() -> int:
    if os.environ.get("APP_ENV") != "test":
        raise ValueError("fixture command requires APP_ENV=test")
    if os.environ.get("MONEY_MACHINE_EFFECT_MODE", "simulation") not in {"fixture", "simulation"}:
        raise ValueError("fixture command refuses live/provider mode")
    run_id = os.environ.get("MONEY_MACHINE_RUN_ID", "fixture-local")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", run_id) is None:
        raise ValueError("invalid fixture run id")
    url = os.environ.get("MONEY_MACHINE_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise ValueError("explicit fixture database URL required")
    run = FixtureRun(
        run_id, Path(os.environ.get("MONEY_MACHINE_EVIDENCE_ROOT", ".runtime/fixture-evidence"))
    )
    print(json.dumps(asyncio.run(run.execute(url)), sort_keys=True))
    return 0
