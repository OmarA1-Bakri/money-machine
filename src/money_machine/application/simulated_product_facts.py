from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict
from uuid import uuid5

from sqlalchemy import select

from money_machine.application.build_dispatch import strict_json_equal
from money_machine.persistence import tables as t

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.agents.implementations.notion_fact_ledger import ObservedFixtureProduct
    from money_machine.application.variant_link_verification import (
        SimulationVariantLinkVerification,
    )


class SimulationFactProvenance(TypedDict):
    workflow_id: str
    spec_version: int
    primary_job_id: str
    primary_run_id: str
    primary_build_result_id: str
    primary_manifest_id: str
    primary_manifest_sha256: str
    primary_qa_job_id: str
    primary_qa_run_id: str
    primary_qa_result_id: str
    variant_job_id: str
    variant_run_id: str
    variant_build_result_id: str
    variant_manifest_id: str
    variant_manifest_sha256: str
    publication_job_id: str
    render_run_id: str


async def save_or_verify_simulated_product_facts(
    session: AsyncSession,
    *,
    source: SimulationVariantLinkVerification,
    observed: ObservedFixtureProduct,
    provenance: SimulationFactProvenance,
    render: t.AgentRun,
    insert: bool,
) -> None:
    variants = [
        {"variant_id": str(link.variant_id), "name": name, "colour": colour}
        for link, (name, colour) in zip(source.variants, observed.colours, strict=True)
    ]
    values: dict[str, object] = {
        "page_count": observed.page_count,
        "hubs": list(observed.hubs),
        "databases": list(observed.databases),
        "variants": variants,
        "colour_names": [name for name, _ in observed.colours],
        "dashboard_outputs": observed.dashboard_outputs,
        "supported_devices": "unverified",
        "secret_links": [
            {"variant_id": str(link.variant_id), "fingerprint": link.link_fingerprint}
            for link in source.variants
        ],
        "free_update_policy": "not_configured",
        "build_version": source.build_version,
    }
    rows = {
        name: t.ProductFact(
            id=uuid5(render.job_id, f"product-fact:{name}"),
            product_id=source.product_id,
            spec_id=source.spec_id,
            fact_key=name,
            fact_value={
                "schema_version": 1,
                "mode": "simulation",
                "provenance": dict(provenance),
                "value": value,
            },
            verified_at=render.started_at,
            verification_job_id=render.job_id,
        )
        for name, value in values.items()
    }
    saved = {
        row.fact_key: row
        for row in await session.scalars(
            select(t.ProductFact)
            .where(t.ProductFact.product_id == source.product_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    if insert and not saved:
        session.add_all(rows.values())
        await session.flush()
        return
    if (
        insert
        or saved.keys() != rows.keys()
        or any(
            (actual := saved[name]).id != expected.id
            or actual.spec_id != expected.spec_id
            or actual.verification_job_id != expected.verification_job_id
            or actual.verified_at != expected.verified_at
            or not strict_json_equal(actual.fact_value, expected.fact_value)
            for name, expected in rows.items()
        )
    ):
        raise ValueError("simulation product facts mismatch")
