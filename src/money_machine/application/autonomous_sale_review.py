"""Trace a synthetic receipt to its publication interval and saved build."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal
from uuid import uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.application.build_provenance import (
    BuildProvenanceInspection,
    BuildProvenanceReason,
    inspect_build_provenance,
)
from money_machine.application.etsy_sale_review import (
    ReviewRefusalReason,
    SimulatedSaleRefusal,
    SimulatedSaleReview,
    SyntheticBuyerAssessment,
    review_etsy_sale,
)
from money_machine.application.simulated_delivery_package import (
    RULE,
    SimulatedDeliveryPackage,
    admit_simulated_preflight,
)
from money_machine.domain.services.publication_attribution import (
    AttributedPublication,
    PublicationInterval,
    PublicationQuery,
    PublicationRefusal,
    PublicationRefusalCode,
    resolve_publication_attribution,
)
from money_machine.domain.services.sale_reconciliation import RefusalReason
from money_machine.integrations.etsy.sales_reader import EtsySalesReader
from money_machine.persistence import tables as t


class SaleJoinRefusalReason(StrEnum):
    LISTING_MAPPING_MISSING = "LISTING_MAPPING_MISSING"
    LISTING_MAPPING_AMBIGUOUS = "LISTING_MAPPING_AMBIGUOUS"
    PUBLICATION_EVIDENCE_MISSING = "PUBLICATION_EVIDENCE_MISSING"
    QA_NOT_READY_AT_PUBLICATION = "QA_NOT_READY_AT_PUBLICATION"
    VERSION_NOT_READY_AT_PUBLICATION = "VERSION_NOT_READY_AT_PUBLICATION"
    DELIVERY_PACKAGE_MISMATCH = "DELIVERY_PACKAGE_MISMATCH"


@dataclass(frozen=True, slots=True)
class SimulatedAutonomousSaleReview:
    """Structural attribution of synthetic inputs, with the persisted build's evidence gap."""

    sale: SimulatedSaleReview
    publication: AttributedPublication
    build: BuildProvenanceInspection
    delivery_package: SimulatedDeliveryPackage | None = None
    mode: Literal["simulation"] = field(default="simulation", init=False)
    real_revenue_proven: Literal[False] = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class SimulatedAutonomousSaleRefusal:
    reason: (
        SaleJoinRefusalReason
        | ReviewRefusalReason
        | RefusalReason
        | PublicationRefusalCode
        | BuildProvenanceReason
    )
    reader_code: str | None = None
    delivery_package: SimulatedDeliveryPackage | None = None
    mode: Literal["simulation"] = field(default="simulation", init=False)
    real_revenue_proven: Literal[False] = field(default=False, init=False)


async def review_autonomous_sale(
    session: AsyncSession,
    reader: EtsySalesReader,
    shop_id: int,
    receipt_id: int,
    *,
    cutoff: datetime,
    synthetic_intervals: Sequence[PublicationInterval],
    buyer_assessment: SyntheticBuyerAssessment | None = None,
    delivery_package: SimulatedDeliveryPackage | None = None,
    evidence_root: Path | None = None,
) -> SimulatedAutonomousSaleReview | SimulatedAutonomousSaleRefusal:
    """Review one synthetic snapshot against persisted listing and build identities.

    Synthetic intervals can exercise the resolver's live evidence shape. The
    returned review always represents simulation, including when that shape
    resolves to a saved build with a provenance gap. The persisted QA verdict must
    match the bound interval's QA instant exactly, and the immutable version must
    exist by the interval's preflight, effect and opening instants.
    """
    sale = await review_etsy_sale(
        reader, shop_id, receipt_id, cutoff=cutoff, buyer_assessment=buyer_assessment
    )
    if isinstance(sale, SimulatedSaleRefusal):
        return SimulatedAutonomousSaleRefusal(sale.reason, sale.reader_code)

    provider_shop_id = str(sale.line.shop_id)
    provider_listing_id = str(sale.line.listing_id)
    mappings = (
        await session.execute(
            select(t.Shop.id, t.EtsyListing.id)
            .join(t.EtsyListing, t.EtsyListing.shop_id == t.Shop.id)
            .where(
                t.Shop.provider_shop_id == provider_shop_id,
                t.EtsyListing.provider_listing_id == provider_listing_id,
            )
            .limit(2)
            .execution_options(autoflush=False)
        )
    ).all()
    if not mappings:
        return SimulatedAutonomousSaleRefusal(SaleJoinRefusalReason.LISTING_MAPPING_MISSING)
    if len(mappings) != 1:
        return SimulatedAutonomousSaleRefusal(SaleJoinRefusalReason.LISTING_MAPPING_AMBIGUOUS)
    local_shop_id, local_listing_id = mappings[0]

    publication = resolve_publication_attribution(
        query=PublicationQuery(
            shop_id=local_shop_id,
            provider_shop_id=provider_shop_id,
            listing_id=local_listing_id,
            provider_listing_id=provider_listing_id,
            transaction_created_at=sale.purchase_at,
        ),
        intervals=synthetic_intervals,
    )
    if isinstance(publication, PublicationRefusal):
        return SimulatedAutonomousSaleRefusal(publication.code)

    bound = [
        interval
        for interval in synthetic_intervals
        if interval.interval_id == publication.interval_id
    ]
    if len(bound) != 1:
        return SimulatedAutonomousSaleRefusal(SaleJoinRefusalReason.PUBLICATION_EVIDENCE_MISSING)
    interval = bound[0]
    qa = interval.qa
    preflight = interval.preflight
    effect = interval.effect
    if qa is None or preflight is None or effect is None:
        return SimulatedAutonomousSaleRefusal(SaleJoinRefusalReason.PUBLICATION_EVIDENCE_MISSING)
    staged = await session.scalar(
        select(t.ListingVersion.id)
        .join(t.Job, t.Job.id == t.ListingVersion.producing_job_id)
        .where(
            (t.ListingVersion.rule_version == RULE)
            | (t.Job.job_type == "SimulationDelivery_render")
            | t.Job.input["publication_job_id"].astext.is_not(None)
            | select(t.PreflightResult.id)
            .where(
                t.PreflightResult.id
                == uuid5(
                    uuid5(publication.version.listing_version_id, "simulation-preflight"), "pass"
                ),
                t.PreflightResult.listing_version_id == t.ListingVersion.id,
            )
            .exists()
        )
        .where(t.ListingVersion.id == publication.version.listing_version_id)
        .execution_options(autoflush=False)
    )
    if staged is not None or delivery_package is not None or evidence_root is not None:
        refusal = SimulatedAutonomousSaleRefusal(SaleJoinRefusalReason.DELIVERY_PACKAGE_MISMATCH)
        if (
            delivery_package is None
            or evidence_root is None
            or delivery_package.identity != publication.version
            or delivery_package.qa_at != qa.completed_at
        ):
            return refusal
        try:
            with session.no_autoflush:
                saved = await admit_simulated_preflight(
                    session,
                    package=delivery_package,
                    evidence_root=evidence_root,
                    completed_at=preflight.completed_at,
                    verify_only=True,
                )
        except (ValueError, OSError):
            return refusal
        if saved.id != preflight.preflight_result_id:
            return refusal

    build = await inspect_build_provenance(session, publication.version)
    if build.lineage is None:
        return SimulatedAutonomousSaleRefusal(build.reason, delivery_package=delivery_package)

    if build.lineage.qa_completed_at != qa.completed_at:
        return SimulatedAutonomousSaleRefusal(SaleJoinRefusalReason.QA_NOT_READY_AT_PUBLICATION)
    if (
        build.lineage.version_created_at > preflight.completed_at
        or build.lineage.version_created_at > effect.reference.observed_at
        or build.lineage.version_created_at > publication.active_from
    ):
        return SimulatedAutonomousSaleRefusal(
            SaleJoinRefusalReason.VERSION_NOT_READY_AT_PUBLICATION
        )
    return SimulatedAutonomousSaleReview(sale, publication, build, delivery_package)
