"""Persist cutoff receipts for an offline Etsy sale rehearsal."""

import json
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.application.etsy_sale_review import (
    ReviewRefusalReason,
    SimulatedSaleRefusal,
    SimulatedSaleReview,
    SyntheticBuyerAssessment,
    review_etsy_sale,
)
from money_machine.domain.models._base import ContractModel, Sha256Hex, UtcDatetime, normalize_utc
from money_machine.domain.services.sale_reconciliation import Money, RefusalReason
from money_machine.integrations.etsy.sales_reader import (
    EtsySalesReader,
    ReceiptObservation,
    SalesTransport,
)
from money_machine.persistence import tables as t

_EVIDENCE_TYPE = "simulated_etsy_sale_cutoff"


class ReplayRefusalReason(StrEnum):
    LISTING_MISMATCH = "LISTING_MISMATCH"
    CONFLICTING_EVIDENCE = "CONFLICTING_EVIDENCE"
    STALE_CUTOFF = "STALE_CUTOFF"
    EVIDENCE_TOO_LARGE = "EVIDENCE_TOO_LARGE"


@dataclass(frozen=True, slots=True)
class ReplayRefusal:
    reason: ReplayRefusalReason | ReviewRefusalReason | RefusalReason
    reader_code: str | None = None


class SaleReplayReceipt(ContractModel):
    evidence_id: UUID
    listing_version_id: UUID
    cutoff: UtcDatetime
    merchandise: Money
    observation_sha256: Sha256Hex
    purchase_sha256: Sha256Hex
    adjustment_sha256: tuple[Sha256Hex, ...]
    mode: Literal["simulation"] = "simulation"
    real_revenue_proven: Literal[False] = False


class _ObservedReader(EtsySalesReader):
    observation: ReceiptObservation | None = None

    async def read_receipt(self, shop_id: int, receipt_id: int) -> ReceiptObservation:
        self.observation = await super().read_receipt(shop_id, receipt_id)
        return self.observation


def _encode(value: object) -> object:
    if isinstance(value, datetime):
        return normalize_utc(value).isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(f"Unsupported evidence value: {type(value).__name__}")


def _digest(value: object) -> str:
    return sha256(json.dumps(value, default=_encode, sort_keys=True).encode()).hexdigest()


def _subject(assessment: SyntheticBuyerAssessment) -> str:
    return f"simulation://etsy/{assessment.shop_id}/{assessment.receipt_id}/{assessment.transaction_id}/"


async def read_simulated_sale_history(
    session: AsyncSession, assessment: SyntheticBuyerAssessment
) -> tuple[SaleReplayReceipt, ...]:
    """Read accepted cutoffs in order. Only the latest receipt represents the current line."""
    subject = _subject(assessment)
    rows = await session.scalars(
        select(t.EvidenceReference)
        .where(
            t.EvidenceReference.owner_type == "listing_versions",
            t.EvidenceReference.evidence_type == _EVIDENCE_TYPE,
            t.EvidenceReference.source_reference.startswith(subject),
        )
        .order_by(t.EvidenceReference.observed_at)
    )
    history: list[SaleReplayReceipt] = []
    for row in rows:
        receipt = SaleReplayReceipt.model_validate_json(row.safe_summary)
        reference = subject + receipt.cutoff.isoformat()
        if (
            row.id != receipt.evidence_id
            or row.id != uuid5(NAMESPACE_URL, reference)
            or row.owner_id != receipt.listing_version_id
            or row.observed_at != receipt.cutoff
            or row.source_reference != reference
            or row.sha256 != receipt.observation_sha256
        ):
            raise ValueError("Invalid durable synthetic sale evidence")
        history.append(receipt)
    return tuple(history)


async def import_simulated_sale(
    session: AsyncSession,
    transport: SalesTransport,
    listing_version_id: UUID,
    *,
    buyer_assessment: SyntheticBuyerAssessment,
    cutoff: datetime,
) -> SaleReplayReceipt | ReplayRefusal:
    """Reconcile a synthetic snapshot and cite it at its UTC cutoff. The caller commits."""
    cutoff = normalize_utc(cutoff)
    reader = _ObservedReader(transport, mode="simulation")
    review = await review_etsy_sale(
        reader,
        buyer_assessment.shop_id,
        buyer_assessment.receipt_id,
        buyer_assessment=buyer_assessment,
        cutoff=cutoff,
    )
    if (
        isinstance(review, SimulatedSaleRefusal)
        and review.reason is not RefusalReason.NO_QUALIFYING_SALE
    ):
        return ReplayRefusal(review.reason, review.reader_code)

    observation = reader.observation
    assert observation is not None
    (line,) = observation.lines
    listing = await session.scalar(
        select(t.ListingVersion.id)
        .join(t.EtsyListing, t.EtsyListing.id == t.ListingVersion.listing_id)
        .join(t.Shop, t.Shop.id == t.EtsyListing.shop_id)
        .where(
            t.ListingVersion.id == listing_version_id,
            t.Shop.provider_shop_id == str(observation.shop_id),
            t.EtsyListing.provider_listing_id == str(line.listing_id),
        )
    )
    if listing is None:
        return ReplayRefusal(ReplayRefusalReason.LISTING_MISMATCH)

    subject = _subject(buyer_assessment)
    reference = subject + cutoff.isoformat()
    payment = observation.payment
    merchandise = (
        review.line.merchandise
        if isinstance(review, SimulatedSaleReview)
        else payment.amount_gross.model_copy(update={"amount": 0})
    )
    candidate = SaleReplayReceipt(
        evidence_id=uuid5(NAMESPACE_URL, reference),
        listing_version_id=listing_version_id,
        cutoff=cutoff,
        merchandise=merchandise,
        observation_sha256=_digest(observation),
        purchase_sha256=_digest(
            (line, observation.totals, payment.payment_id, payment.amount_gross)
        ),
        adjustment_sha256=tuple(_digest(adjustment) for adjustment in payment.adjustments),
    )
    summary = candidate.model_dump_json()
    if len(summary) > 2000:
        return ReplayRefusal(ReplayRefusalReason.EVIDENCE_TOO_LARGE)

    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(subject, 0))))
    history = await read_simulated_sale_history(session, buyer_assessment)
    for saved in history:
        if saved.cutoff == cutoff:
            return (
                saved
                if saved == candidate
                else ReplayRefusal(ReplayRefusalReason.CONFLICTING_EVIDENCE)
            )
    if history:
        latest = history[-1]
        if cutoff < latest.cutoff:
            return ReplayRefusal(ReplayRefusalReason.STALE_CUTOFF)
        if (
            candidate.listing_version_id != latest.listing_version_id
            or candidate.purchase_sha256 != latest.purchase_sha256
            or candidate.merchandise.amount > latest.merchandise.amount
            or not set(latest.adjustment_sha256).issubset(candidate.adjustment_sha256)
        ):
            return ReplayRefusal(ReplayRefusalReason.CONFLICTING_EVIDENCE)

    session.add(
        t.EvidenceReference(
            id=candidate.evidence_id,
            owner_type="listing_versions",
            owner_id=listing_version_id,
            evidence_type=_EVIDENCE_TYPE,
            source_reference=reference,
            safe_summary=summary,
            sha256=candidate.observation_sha256,
            observed_at=cutoff,
        )
    )
    await session.flush()
    return candidate
