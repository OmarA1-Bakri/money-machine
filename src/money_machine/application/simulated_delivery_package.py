"""Deterministic delivery rehearsal. No publishing, provider calls or live verdicts."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid5

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.agents.base import parse_system_prompt_reference
from money_machine.agents.prompt_store import PromptStore
from money_machine.application.build_dispatch import strict_json_equal
from money_machine.application.simulated_product_facts import save_or_verify_simulated_product_facts
from money_machine.application.variant_link_verification import verify_simulation_delivery_source
from money_machine.assets.pdf_objects import delivery_link_uris
from money_machine.config.loader import load_yaml_model
from money_machine.config.settings import AgentsConfig
from money_machine.domain.services.publication_attribution import ListingVersionIdentity
from money_machine.persistence import tables as t

RULE = "simulation-delivery-v1"


@dataclass(frozen=True, slots=True)
class SimulatedDeliveryPackage:
    job_id: UUID
    primary_qa_result_id: UUID
    delivery_id: UUID
    delivered_at: datetime
    qa_at: datetime
    identity: ListingVersionIdentity

    @property
    def package_sha256(self) -> str:
        return self.identity.package_sha256


def _pdf(urls: tuple[str, ...]) -> bytes:
    """One fixture page with an individually clickable row per ordered variant."""
    annotations = []
    text = "BT /F1 14 Tf 40 745 Td (Simulation - template access) Tj ET\n"
    for index, url in enumerate(urls, 1):
        y = 736 - index * 30
        if y < 30:
            raise ValueError("too many variants for fixture page")
        text += f"BT /F1 12 Tf 40 {y} Td (Open variant {index}) Tj ET\n"
        annotations.append(
            f"<< /Type /Annot /Subtype /Link /Rect [40 {y - 2} 180 {y + 14}] "
            f"/Border [0 0 0] /F 4 /A << /S /URI /URI <{url.encode().hex()}> >> >>"
        )
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Tabs /S "
        "/Resources << /ProcSet [/PDF /Text] /ExtGState << >> /Font << /F1 "
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> "
        f"/Contents 4 0 R /Annots [{' '.join(annotations)}] >>",
        f"<< /Length {len(text)} >>\nstream\n{text}endstream",
    ]
    data = bytearray(b"%PDF-1.7\n")
    offsets = "0000000000 65535 f \n"
    for i, body in enumerate(objects, 1):
        offsets += f"{len(data):010d} 00000 n \n"
        data.extend(f"{i} 0 obj\n{body}\nendobj\n".encode())
    data.extend(
        f"xref\n0 5\n{offsets}trailer\n<< /Size 5 /Root 1 0 R >>\n"
        f"startxref\n{len(data)}\n%%EOF\n".encode()
    )
    return bytes(data)


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("simulation delivery evidence mismatch")


def _check_file(path: Path, expected: bytes, urls: tuple[str, ...]) -> bytes:
    _require(not path.parent.is_symlink() and not path.is_symlink() and path.is_file())
    _require(list(path.parent.iterdir()) == [path] and path.stat().st_size == len(expected))
    data = path.read_bytes()
    _require(data == expected and delivery_link_uris(data, accepted=frozenset(urls)) == urls)
    return data


async def _canonical_run(
    session: AsyncSession,
    source: t.AgentRun,
    owner: str,
    run_id: UUID,
    job_id: UUID,
    when: datetime,
    package_hash: str,
) -> t.AgentRun:
    root = Path(__file__).resolve().parents[3]
    roster = load_yaml_model(root / "config/agents.yaml", AgentsConfig)
    (definition,) = (entry for entry in roster.agents if entry.agent_id == owner)
    reference = definition.system_prompt_reference
    agent, version = parse_system_prompt_reference(reference)
    saved = await session.scalar(
        select(t.AgentDefinition)
        .where(t.AgentDefinition.agent_id == owner)
        .order_by(t.AgentDefinition.contract_version.desc())
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    prompt = await session.scalar(
        select(t.PromptVersion)
        .where(t.PromptVersion.prompt_reference == reference)
        .order_by(t.PromptVersion.version.desc())
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if saved is None or prompt is None:
        raise ValueError("missing simulation agent pins")
    _require(
        agent == owner == source.agent_id
        and saved.id == source.agent_definition_id
        and saved.contract_version == definition.contract_version == source.agent_definition_version
        and saved.implementation_version == definition.implementation_version
        and saved.name == definition.name
        and saved.timeout_seconds == definition.timeout_seconds
        and saved.default_retry_class == definition.default_retry_class.value
        and saved.default_side_effect_class == definition.default_side_effect_class.value
        and saved.commissioning_state == definition.commissioning_state.value
        and strict_json_equal(saved.commissioning_evidence, list(definition.commissioning_evidence))
        and prompt.version == int(version.removeprefix("v"))
        and prompt.source_path == f"prompts/agents/{owner}/{version}.md"
        and prompt.id == source.prompt_version_id
        and prompt.sha256 == source.prompt_sha256
        and reference == source.prompt_reference
    )
    PromptStore(root).load(owner, version, expected_hash=prompt.sha256)
    return t.AgentRun(
        id=run_id,
        job_id=job_id,
        agent_id=owner,
        agent_definition_id=saved.id,
        agent_definition_version=saved.contract_version,
        prompt_version_id=prompt.id,
        prompt_reference=reference,
        prompt_sha256=prompt.sha256,
        status="SUCCESS",
        run_number=1,
        job_attempt=1,
        started_at=when,
        completed_at=when,
        error=None,
        model=None,
        execution_context=None,
        validation_errors=None,
        lease_owner=None,
        token_count=None,
        cost_usd=None,
        input_hash=package_hash,
    )


async def execute_delivery_qa(
    session: AsyncSession, package: SimulatedDeliveryPackage, root: Path
) -> None:
    """Execute A09 from the saved, still unapproved version and its on-disk members."""
    async with session.begin_nested():
        await _package(
            session,
            package.job_id,
            root,
            package.delivered_at,
            package.qa_at,
            create=False,
            approval_request=package,
        )


async def _package(
    session: AsyncSession,
    job_id: UUID,
    evidence_root: Path,
    delivered_at: datetime,
    qa_at: datetime,
    *,
    create: bool,
    approval_request: SimulatedDeliveryPackage | None = None,
) -> SimulatedDeliveryPackage:
    _require(delivered_at.utcoffset() is not None and qa_at.utcoffset() is not None)
    delivered_at, qa_at = delivered_at.astimezone(UTC), qa_at.astimezone(UTC)
    _require(delivered_at < qa_at)
    root = evidence_root.resolve(strict=True)
    source, observed = await verify_simulation_delivery_source(
        session, job_id=job_id, evidence_root=root
    )
    parent = await session.get_one(t.Job, source.parent_job_id)
    primary = await session.get_one(t.QaResult, UUID(parent.input["qa_result_id"]))
    build = await session.get_one(t.NotionBuild, primary.build_id)
    variants = await session.get_one(t.NotionBuild, source.build_result_id)
    producer = await session.get_one(t.AgentRun, source.agent_run_id)
    reviewer = await session.get_one(t.AgentRun, UUID(parent.input["agent_run_id"]))
    primary_manifest = await session.get_one(
        t.Artifact, UUID(parent.input["artifact_id"]), populate_existing=True
    )
    _require(reviewer.job_id == primary.job_id and producer.job_id == parent.id)
    product = await session.get_one(t.Product, source.product_id)
    _require(primary.completed_at <= parent.updated_at < delivered_at)
    urls = tuple(
        f"https://fixture.notion.site/{variants.provider_object_references[f'variant_page_{i}']}"
        for i in range(1, len(source.variants) + 1)
    )
    _require(
        tuple("sha256:" + sha256(url.encode()).hexdigest() for url in urls)
        == tuple(row.link_fingerprint for row in source.variants)
    )
    pdf = _pdf(urls)
    digest = sha256(pdf).hexdigest()
    relative = f"simulation-delivery-{job_id}/readme.pdf"
    path = root / relative

    def key(name: str) -> UUID:
        return uuid5(job_id, RULE + ":" + name)

    insert = create and await session.get(t.Job, key("render")) is None
    if insert and not path.parent.exists():
        path.parent.mkdir(mode=0o700)
        with path.open("xb") as stream:
            stream.write(pdf)
    _check_file(path, pdf, urls)

    fields = dict(
        title="Simulation template access",
        description_sections=[],
        tags=[],
        currency="USD",
        price=Decimal("1.00"),
        anchor_price=Decimal("1.00"),
        quantity=1,
        digital_product=True,
        rule_version=RULE,
    )
    pins = {
        "source": asdict(source),
        "agent_pins": [
            (
                r.id,
                r.agent_definition_id,
                r.agent_definition_version,
                r.prompt_version_id,
                r.prompt_reference,
                r.prompt_sha256,
                r.run_number,
                r.job_attempt,
            )
            for r in (producer, reviewer)
        ],
        "primary": parent.input,
        "build": build.id,
        "build_version": build.build_version,
        "build_run": build.agent_run_id,
        "primary_completed": primary.completed_at,
        "listing": key("listing"),
        "version": key("version"),
        "number": 1,
        "fields": fields,
        "qa": key("qa"),
        "qa_at": qa_at,
        "delivered_at": delivered_at,
        "members": [
            (key("pdf"), "delivery_pdf", 0, digest, len(pdf), relative, key("render"), key("run"))
        ],
    }
    package_hash = sha256(json.dumps(pins, sort_keys=True, default=str).encode()).hexdigest()
    identity = ListingVersionIdentity(
        listing_id=key("listing"),
        listing_version_id=key("version"),
        listing_version=1,
        product_id=product.id,
        spec_id=source.spec_id,
        qa_result_id=key("qa"),
        build_id=build.id,
        build_version=build.build_version,
        package_sha256=package_hash,
    )
    package = SimulatedDeliveryPackage(
        job_id, primary.id, key("pdf"), delivered_at, qa_at, identity
    )
    approve = approval_request is not None
    if approve:
        _require(package == approval_request)
    jobs: dict[str, t.Job] = {}
    for name, owner, when in (("render", "A08", delivered_at), ("check", "A09", qa_at)):
        jobs[name] = t.Job(
            id=key(name),
            workflow_id=source.workflow_id,
            job_type=f"SimulationDelivery_{name}",
            object_type="products",
            object_id=product.id,
            owner_agent_id=owner,
            status="SUCCEEDED",
            allowed_mode="simulation",
            attempt=1,
            input={"publication_job_id": str(job_id), "package_sha256": package_hash},
            scheduled_at=when,
            created_at=when,
            updated_at=when,
            idempotency_key=str(key(name)),
            side_effect_class="NONE",
            retry_class="NEVER",
            max_attempts=1,
            success_contract={},
            lease_owner=None,
            lease_expires_at=None,
            heartbeat_at=None,
        )
    render = await _canonical_run(
        session, producer, "A08", key("run"), key("render"), delivered_at, package_hash
    )
    render.output = {"execution_kind": "deterministic_fixture_library", "sha256": digest}
    pending = insert or approve
    if create and not insert:
        version = await session.get(
            t.ListingVersion, key("version"), populate_existing=True, with_for_update=True
        )
        if version is None:
            raise ValueError("missing simulation evidence")
        pending = version.qa_result_id is None
    rows: list[t.Identified] = [
        jobs["render"],
        render,
        t.Artifact(
            id=key("pdf"),
            logical_role="delivery_pdf",
            media_type="application/pdf",
            sha256=digest,
            byte_size=len(pdf),
            storage_reference=relative,
            producing_job_id=key("render"),
            producing_agent_run_id=key("run"),
            created_at=delivered_at,
            retention_class="simulation",
        ),
        t.ArtifactLineage(
            id=key("edge"), artifact_id=key("pdf"), parent_artifact_id=source.artifact_id
        ),
        t.EtsyListing(
            id=key("listing"), shop_id=product.shop_id, product_id=product.id, created_at=qa_at
        ),
        t.ListingVersion(
            id=key("version"),
            listing_id=key("listing"),
            product_id=product.id,
            spec_id=source.spec_id,
            producing_job_id=key("render"),
            qa_result_id=None if pending else key("qa"),
            listing_version=1,
            package_sha256=package_hash,
            created_at=qa_at,
            **fields,
        ),
        t.ListingVersionArtifact(
            id=key("member"),
            listing_version_id=key("version"),
            artifact_id=key("pdf"),
            role="delivery_pdf",
            ordinal=0,
        ),
    ]
    for row in rows:
        if insert:
            session.add(row)
            await session.flush()
        else:
            await _verify_row(session, row)
    for model, predicate, expected in (
        (
            t.ListingVersionArtifact,
            t.ListingVersionArtifact.listing_version_id == key("version"),
            key("member"),
        ),
        (t.AgentRun, t.AgentRun.job_id == key("render"), key("run")),
        (t.ArtifactLineage, t.ArtifactLineage.artifact_id == key("pdf"), key("edge")),
        (t.Artifact, t.Artifact.producing_job_id == key("render"), key("pdf")),
    ):
        _require(list(await session.scalars(select(model.id).where(predicate))) == [expected])
    await save_or_verify_simulated_product_facts(
        session,
        source=source,
        observed=observed,
        provenance={
            "workflow_id": str(source.workflow_id),
            "spec_version": source.spec_version,
            "primary_job_id": str(build.job_id),
            "primary_run_id": str(build.agent_run_id),
            "primary_build_result_id": str(build.id),
            "primary_manifest_id": str(primary_manifest.id),
            "primary_manifest_sha256": primary_manifest.sha256,
            "primary_qa_job_id": str(primary.job_id),
            "primary_qa_run_id": str(reviewer.id),
            "primary_qa_result_id": str(primary.id),
            "variant_job_id": str(source.parent_job_id),
            "variant_run_id": str(source.agent_run_id),
            "variant_build_result_id": str(source.build_result_id),
            "variant_manifest_id": str(source.artifact_id),
            "variant_manifest_sha256": source.manifest_sha256,
            "publication_job_id": str(job_id),
            "render_run_id": str(render.id),
        },
        render=render,
        insert=insert,
    )
    await _delivery_verdict(
        session,
        package,
        root,
        reviewer,
        jobs["check"],
        pdf,
        urls,
        pending=pending,
        approve=approve,
    )
    return package


async def _delivery_verdict(
    session: AsyncSession,
    package: SimulatedDeliveryPackage,
    root: Path,
    reviewer: t.AgentRun,
    check_job: t.Job,
    pdf: bytes,
    urls: tuple[str, ...],
    *,
    pending: bool,
    approve: bool,
) -> None:
    """Derive a deterministic A09 verdict from readback, or compare the saved verdict."""
    job_id, qa_at, package_hash = package.job_id, package.qa_at, package.package_sha256

    def key(name: str) -> UUID:
        return uuid5(job_id, RULE + ":" + name)

    review = await _canonical_run(
        session, reviewer, "A09", key("review"), key("check"), qa_at, package_hash
    )
    artifact = await session.get_one(t.Artifact, key("pdf"), populate_existing=True)
    path = root / artifact.storage_reference
    data = _check_file(path, pdf, urls)
    digest = sha256(data).hexdigest()
    _require(digest == artifact.sha256)
    if pending:
        preflight_job_id = uuid5(key("version"), "simulation-preflight")
        for model, predicate in (
            (
                t.Job,
                or_(
                    t.Job.id.in_((check_job.id, preflight_job_id)),
                    t.Job.idempotency_key.in_((check_job.idempotency_key, str(preflight_job_id))),
                    and_(
                        t.Job.job_type == check_job.job_type,
                        t.Job.input["publication_job_id"].as_string() == str(job_id),
                    ),
                    and_(
                        t.Job.job_type == "SimulationPreflight",
                        t.Job.object_id == key("version"),
                    ),
                ),
            ),
            (t.AgentRun, or_(t.AgentRun.id == review.id, t.AgentRun.job_id == check_job.id)),
            (t.QaResult, or_(t.QaResult.id == key("qa"), t.QaResult.job_id == check_job.id)),
            (
                t.QaResultArtifact,
                or_(
                    t.QaResultArtifact.id == key("coverage"),
                    t.QaResultArtifact.qa_result_id == key("qa"),
                    t.QaResultArtifact.artifact_id == artifact.id,
                ),
            ),
            (t.PreflightResult, t.PreflightResult.listing_version_id == key("version")),
        ):
            _require(await session.scalar(select(model.id).where(predicate).limit(1)) is None)
        if not approve:
            return

    checks = [
        {
            "mode": "simulation",
            "primary_qa_result_id": str(package.primary_qa_result_id),
            "publication_job_id": str(job_id),
            "package_sha256": package_hash,
            "artifact_id": str(key("pdf")),
            "sha256": digest,
            "role": "delivery_pdf",
            "ordinal": 0,
        }
    ]

    review.output = {
        "execution_kind": "deterministic_fixture_library",
        "checks": checks,
        "qa_result_id": str(key("qa")),
        "outcome": "PASS",
    }
    evidence: list[t.Identified] = [
        check_job,
        review,
        t.QaResult(
            id=key("qa"),
            build_id=package.identity.build_id,
            job_id=key("check"),
            outcome="PASS",
            checks=checks,
            defect_codes=[],
            completed_at=qa_at,
        ),
        t.QaResultArtifact(id=key("coverage"), qa_result_id=key("qa"), artifact_id=key("pdf")),
    ]
    for row in evidence:
        if approve:
            session.add(row)
            await session.flush()
        else:
            await _verify_row(session, row)
    for model, predicate, expected in (
        (t.AgentRun, t.AgentRun.job_id == key("check"), key("review")),
        (t.QaResult, t.QaResult.job_id == key("check"), key("qa")),
        (t.QaResultArtifact, t.QaResultArtifact.qa_result_id == key("qa"), key("coverage")),
    ):
        _require(list(await session.scalars(select(model.id).where(predicate))) == [expected])
    if approve:
        version = await session.get_one(t.ListingVersion, key("version"))
        version.qa_result_id = key("qa")
        await session.flush()
    _check_file(path, pdf, urls)


async def _verify_row(session: AsyncSession, expected: t.Identified) -> None:
    actual = await session.get(
        type(expected), expected.id, populate_existing=True, with_for_update=True
    )
    if actual is None:
        raise ValueError("missing simulation evidence")
    for key, value in vars(expected).items():
        if not key.startswith("_"):
            saved = getattr(actual, key)
            _require(
                strict_json_equal(saved, value)
                if isinstance(value, (dict, list))
                else saved == value
            )


async def render_simulated_delivery_package(
    session: AsyncSession,
    *,
    job_id: UUID,
    evidence_root: Path,
    delivered_at: datetime,
    qa_at: datetime,
) -> SimulatedDeliveryPackage:
    async with session.begin_nested():
        return await _package(session, job_id, evidence_root, delivered_at, qa_at, create=True)


async def stage_simulated_delivery_package(
    session: AsyncSession,
    *,
    job_id: UUID,
    evidence_root: Path,
    delivered_at: datetime,
    qa_at: datetime,
) -> SimulatedDeliveryPackage:
    async with session.begin_nested():
        package = await render_simulated_delivery_package(
            session,
            job_id=job_id,
            evidence_root=evidence_root,
            delivered_at=delivered_at,
            qa_at=qa_at,
        )
        version = await session.get_one(
            t.ListingVersion, package.identity.listing_version_id, populate_existing=True
        )
        if version.qa_result_id is None:
            await execute_delivery_qa(session, package, evidence_root)
            await session.refresh(version)
        _require(version.qa_result_id == package.identity.qa_result_id)
        return package


async def admit_simulated_preflight(
    session: AsyncSession,
    *,
    package: SimulatedDeliveryPackage,
    evidence_root: Path,
    completed_at: datetime,
    verify_only: bool = False,
) -> t.PreflightResult:
    """Recompute from stored sources before recording or reading an exact simulation PASS."""
    _require(completed_at.utcoffset() is not None and package.qa_at.utcoffset() is not None)
    completed_at = completed_at.astimezone(UTC)
    _require(completed_at > package.qa_at.astimezone(UTC))
    if not verify_only:
        await session.flush()
    actual = await _package(
        session, package.job_id, evidence_root, package.delivered_at, package.qa_at, create=False
    )
    _require(actual == package)
    version = package.identity
    job_id = uuid5(version.listing_version_id, "simulation-preflight")
    producer = await session.get_one(t.Job, package.job_id)
    job = t.Job(
        id=job_id,
        workflow_id=producer.workflow_id,
        job_type="SimulationPreflight",
        object_type="listing_versions",
        object_id=version.listing_version_id,
        owner_agent_id="A09",
        status="SUCCEEDED",
        allowed_mode="simulation",
        attempt=1,
        max_attempts=1,
        success_contract={},
        lease_owner=None,
        lease_expires_at=None,
        heartbeat_at=None,
        scheduled_at=completed_at,
        created_at=completed_at,
        updated_at=completed_at,
        idempotency_key=str(job_id),
        side_effect_class="NONE",
        retry_class="NEVER",
        input={"package_sha256": version.package_sha256},
    )
    verdict = t.PreflightResult(
        id=uuid5(job_id, "pass"),
        listing_version_id=version.listing_version_id,
        job_id=job_id,
        outcome="PASS",
        listing_package_sha256=version.package_sha256,
        checks=[{"mode": "simulation", "qa_result_id": str(version.qa_result_id)}],
        repair_job_types=[],
        completed_at=completed_at,
    )
    if verify_only or await session.get(t.Job, job_id) is not None:
        await _verify_row(session, job)
        await _verify_row(session, verdict)
    else:
        session.add(job)
        await session.flush()
        session.add(verdict)
        await session.flush()
    return verdict
