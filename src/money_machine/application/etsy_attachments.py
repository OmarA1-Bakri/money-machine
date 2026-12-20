"""Attach one approved package to its existing private Etsy draft."""

from __future__ import annotations

import os
import stat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal
from uuid import UUID

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.etsy_attachment_settlement import (
    require_attachment_job,
    settle_attachment_manifest,
)
from money_machine.application.real_draft_authority import DraftRunAuthority, DraftRunRefused
from money_machine.application.real_draft_effects import SqlDraftEffects
from money_machine.integrations.etsy.api_adapter import (
    AttachmentReceipt,
    DraftTarget,
    EtsyAccess,
    EtsyAPIAdapter,
    ListingFile,
)
from money_machine.integrations.etsy.attachment_manifest import Attachment, AttachmentManifest
from money_machine.integrations.etsy.draft_client import fixture_hash
from money_machine.orchestration.idempotency import (
    derive_idempotency_key,
    get_latest_effect_attempt,
)
from money_machine.persistence import tables as t

JOB_TYPE: Final = "EtsyDraftAttachmentsJob"
_UPLOAD: Final = "etsy.upload_file"
_BUYER_ROLES: Final = ("delivery_pdf", "free_gift_pdf")


@dataclass(frozen=True, slots=True)
class AttachmentScope:
    """Exact durable scope the authenticated owner service must authorize."""

    job_id: UUID
    workflow_id: UUID
    run_id: str
    package_sha256: str
    manifest_sha256: str


# The caller authenticates the owner and checks the current grant (including
# expiry, revocation, holds, provider capability and zero-spend scope) on every
# invocation. Job inputs pin what may run within that grant and cannot issue one.
Authorize = Callable[[AttachmentScope, EtsyAccess], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RecheckableAttachmentAuthorizer:
    """An authorizer whose grant can be verified synchronously at transport."""

    recheck: Callable[[AttachmentScope, EtsyAccess], None]

    async def __call__(self, scope: AttachmentScope, access: EtsyAccess) -> None:
        self.recheck(scope, access)


@dataclass(frozen=True, slots=True)
class _Binding:
    scope: AttachmentScope
    attempt: int
    job_status: str
    job_key: str
    references: tuple[Path, ...]
    manifest: AttachmentManifest


@dataclass(frozen=True, slots=True)
class EtsyAttachmentRuntime:
    factory: async_sessionmaker[AsyncSession]
    target: DraftTarget
    artifact_root: Path
    keystring: str = field(repr=False)
    shared_secret: str = field(repr=False)
    access_token: str = field(repr=False)
    authorize: Authorize | None = None
    mode: str = "simulation"
    transport: httpx.AsyncBaseTransport | None = None
    settle_on_attach: bool = False

    async def attach(self, job_id: UUID, lease_owner: str) -> tuple[AttachmentReceipt, ...]:
        """Validate all local bytes, then reconcile and upload under the current lease."""
        action = "settle" if self.settle_on_attach else "attach"
        return await self._execute(job_id, lease_owner, action=action)

    async def recover(self, job_id: UUID) -> tuple[AttachmentReceipt, ...]:
        """Settle a previously confirmed manifest through signed readback only."""
        return await self._execute(job_id, None, action="recover")

    async def _execute(
        self,
        job_id: UUID,
        lease_owner: str | None,
        *,
        action: Literal["attach", "settle", "recover"],
    ) -> tuple[AttachmentReceipt, ...]:
        recover = action == "recover"
        if not recover and not lease_owner:
            raise DraftRunRefused("attachment_job_or_listing_scope")
        authorizer = self.authorize
        if self.mode != "draft" or authorizer is None:
            raise DraftRunRefused("authenticated_etsy_draft_runtime_required")
        if recover and not isinstance(authorizer, RecheckableAttachmentAuthorizer):
            raise DraftRunRefused("signed_attachment_recovery_required")
        target = self.target
        # This transaction holds only a per-draft advisory lock. Ledger writes use
        # separate short transactions and survive interruption of this caller.
        async with self.factory() as lock, lock.begin():
            key = f"etsy.attachments:{target.shop.shop_id}:{target.listing_id}"
            acquired = await lock.scalar(
                select(func.pg_try_advisory_xact_lock(func.hashtextextended(key, 0)))
            )
            if not acquired:
                raise DraftRunRefused("draft_attachments_in_progress")

            async def read_binding() -> _Binding:
                async with self.factory() as session:
                    return await self._binding(session, job_id, lease_owner, recover=recover)

            binding = await read_binding()
            scope, manifest = binding.scope, binding.manifest
            authority = DraftRunAuthority(
                run_id=scope.run_id,
                product_id=target.spec.product_id,
                verified_shop_id=target.shop.shop_id,
            )

            async def authorize(access: EtsyAccess) -> None:
                if (
                    access.draft != target
                    or access.shop != target.shop
                    or (
                        access.operation == _UPLOAD
                        and (
                            access.manifest_sha256 != manifest.sha256
                            or access.filename not in {file.filename for file in manifest.files}
                        )
                    )
                ):
                    raise DraftRunRefused("attachment_request_scope")
                authority.authorize(
                    access.operation,
                    run_id=scope.run_id,
                    product_id=target.spec.product_id,
                    shop_name=access.shop.shop_name,
                    shop_id=access.shop.shop_id,
                )
                if await read_binding() != binding:
                    raise DraftRunRefused("attachment_binding_changed")
                try:
                    await authorizer(scope, access)
                except PermissionError:
                    raise DraftRunRefused("attachment_grant_refused") from None
                if await read_binding() != binding:
                    raise DraftRunRefused("attachment_binding_changed")
                if isinstance(authorizer, RecheckableAttachmentAuthorizer):
                    # The signed grant may have changed while the binding query ran.
                    try:
                        authorizer.recheck(scope, access)
                    except PermissionError:
                        raise DraftRunRefused("attachment_grant_refused") from None

            adapter = EtsyAPIAdapter(
                keystring=self.keystring,
                shared_secret=self.shared_secret,
                access_token=self.access_token,
                authorize=authorize,
                transport=self.transport,
                mode=self.mode,
            )
            if lease_owner is not None:
                data = tuple(
                    _load_bytes(self.artifact_root, path, file)
                    for file, path in zip(manifest.files, binding.references, strict=True)
                )
                effects = SqlDraftEffects(self.factory, authority, job_id, lease_owner=lease_owner)
                for file, content in zip(manifest.files, data, strict=True):
                    async with self.factory() as session:
                        known = await self._ledger(session, binding)
                    _require_inventory(manifest, await adapter.read_listing_files(target), known)
                    await adapter.upload_attachment(
                        target, manifest, file.filename, content, effects=effects
                    )
            files = await adapter.read_listing_files(target)
            async with self.factory() as session, session.begin():
                job = await session.get_one(t.Job, job_id, with_for_update=True)
                if await self._binding(session, job_id, lease_owner, recover=recover) != binding:
                    raise DraftRunRefused("attachment_binding_changed")
                known = await self._ledger(session, binding, confirmed=True)
                _require_inventory(manifest, files, known)
                if action != "attach":
                    await settle_attachment_manifest(
                        session, job, manifest, known, lease_owner=lease_owner, recover=recover
                    )
                    if isinstance(authorizer, RecheckableAttachmentAuthorizer):
                        try:
                            authorizer.recheck(
                                scope, EtsyAccess("etsy.read_draft", target.shop, target)
                            )
                        except PermissionError:
                            raise DraftRunRefused("attachment_grant_refused") from None
            return tuple(
                AttachmentReceipt(
                    target.shop,
                    target.listing_version_id,
                    manifest.sha256,
                    file,
                    manifest.files[file.rank - 1].sha256,
                )
                for file in sorted(files, key=lambda value: value.rank)
            )

    async def _binding(
        self, session: AsyncSession, job_id: UUID, lease_owner: str | None, *, recover: bool
    ) -> _Binding:
        target = self.target
        row = (
            await session.execute(
                select(t.Job, t.Shop, t.EtsyListing, t.ListingVersion, t.ProductSpec)
                .select_from(t.Job)
                .join(t.WorkflowRun, t.WorkflowRun.id == t.Job.workflow_id)
                .join(t.Shop, t.Shop.id == t.WorkflowRun.shop_id)
                .join(t.EtsyListing, t.EtsyListing.shop_id == t.Shop.id)
                .join(t.ListingVersion, t.ListingVersion.listing_id == t.EtsyListing.id)
                .join(t.ProductSpec, t.ProductSpec.id == t.ListingVersion.spec_id)
                .where(t.Job.id == job_id, t.ListingVersion.id == target.listing_version_id)
            )
        ).one_or_none()
        if row is None:
            raise DraftRunRefused("attachment_job_or_listing_scope")
        job, shop, listing, version, spec = row
        require_attachment_job(job, lease_owner=lease_owner, recover=recover)
        run_id = job.input.get("run_id")
        if (
            not isinstance(run_id, str)
            or job.job_type != JOB_TYPE
            or job.owner_agent_id != "A13"
            or job.object_type != "Product"
            or job.object_id != target.spec.product_id
            or job.side_effect_class != "EXTERNAL_WRITE"
            or job.retry_class != "RECONCILE_FIRST"
            or job.allowed_mode != "draft"
            or not shop.active
            or shop.name != target.shop.shop_name
            or shop.provider_shop_id != str(target.shop.shop_id)
            or listing.product_id != job.object_id
            or listing.provider_listing_id != str(target.listing_id)
            or listing.listing_state != "DRAFT"
            or version.product_id != job.object_id
            or spec.workflow_id != job.workflow_id
            or spec.version != target.spec.spec_version
            or not version.digital_product
            or version.title != target.spec.title
            or version.quantity != target.spec.quantity
            or version.price != _price(target.spec.price)
        ):
            raise DraftRunRefused("attachment_job_or_listing_scope")
        newer = await session.scalar(
            select(t.ListingVersion.id)
            .where(
                t.ListingVersion.listing_id == listing.id,
                t.ListingVersion.listing_version > version.listing_version,
            )
            .limit(1)
        )
        if newer is not None:
            raise DraftRunRefused("stale_listing_version")
        artifacts = (
            await session.scalars(
                select(t.Artifact)
                .join(t.ListingVersionArtifact)
                .where(
                    t.ListingVersionArtifact.listing_version_id == version.id,
                    t.ListingVersionArtifact.role.in_(_BUYER_ROLES),
                )
                .order_by(t.ListingVersionArtifact.role, t.ListingVersionArtifact.ordinal)
            )
        ).all()
        if any(artifact.sensitivity == "DENIED" for artifact in artifacts):
            raise DraftRunRefused("attachment_artifact_denied")
        references = tuple(Path(artifact.storage_reference) for artifact in artifacts)
        manifest = AttachmentManifest(
            job.object_id,
            version.id,
            target.shop.shop_id,
            target.listing_id,
            tuple(
                Attachment(path.name, artifact.byte_size, artifact.sha256)
                for path, artifact in zip(references, artifacts, strict=True)
            ),
        )
        pins = {
            "listing_version_id": str(version.id),
            "provider_shop_id": str(target.shop.shop_id),
            "provider_listing_id": str(target.listing_id),
            "package_sha256": version.package_sha256,
            "draft_sha256": fixture_hash(target.spec),
            "attachment_manifest_sha256": manifest.sha256,
        }
        if any(job.input.get(name) != value for name, value in pins.items()):
            raise DraftRunRefused("stale_attachment_approval")
        return _Binding(
            AttachmentScope(
                job.id, job.workflow_id, run_id, version.package_sha256, manifest.sha256
            ),
            job.attempt,
            job.status,
            job.idempotency_key,
            references,
            manifest,
        )

    async def _ledger(
        self, session: AsyncSession, binding: _Binding, *, confirmed: bool = False
    ) -> dict[int, str]:
        scope, manifest = binding.scope, binding.manifest
        keys = {
            derive_idempotency_key(
                job_type=JOB_TYPE,
                workflow_id=scope.workflow_id,
                object_id=manifest.product_id,
                operation=f"{_UPLOAD}:{manifest.sha256}:{position}",
            ): position
            for position in range(1, len(manifest.files) + 1)
        }
        known: dict[int, str] = {}
        records = (
            await session.scalars(
                select(t.IdempotencyRecord)
                .join(t.Job, t.Job.id == t.IdempotencyRecord.job_id)
                .where(
                    t.IdempotencyRecord.operation == _UPLOAD,
                    or_(
                        t.Job.id == scope.job_id,
                        (t.Job.input["provider_listing_id"].astext == str(manifest.listing_id))
                        & (t.Job.input["provider_shop_id"].astext == str(manifest.shop_id)),
                    ),
                )
            )
        ).all()
        for record in records:
            position = keys.get(record.idempotency_key)
            if (
                position is None
                or record.job_id != scope.job_id
                or record.side_effect_class != "EXTERNAL_WRITE"
            ):
                raise DraftRunRefused("foreign_attachment_reservation")
            latest = await get_latest_effect_attempt(
                session, idempotency_key=record.idempotency_key
            )
            if (
                latest is None
                or latest.job_id != scope.job_id
                or latest.provider != "etsy"
                or latest.operation != _UPLOAD
            ):
                raise DraftRunRefused("attachment_attempt_scope")
            if record.completed_at is None:
                if latest.effect_state == "ABSENT" and latest.provider_object_id is None:
                    continue
                if latest.effect_state != "UNKNOWN" or latest.provider_object_id is None:
                    raise DraftRunRefused("unresolved_attachment_attempt")
                if confirmed:
                    raise DraftRunRefused("attachment_sql_confirmation")
            else:
                receipt = await session.scalar(
                    select(t.Receipt).where(
                        t.Receipt.idempotency_key == record.idempotency_key,
                        t.Receipt.job_id == scope.job_id,
                        t.Receipt.provider == "etsy",
                        t.Receipt.operation == _UPLOAD,
                        t.Receipt.autonomy_mode == "draft",
                        t.Receipt.side_effect_class == "EXTERNAL_WRITE",
                        t.Receipt.effect_state == "CONFIRMED",
                    )
                )
                if (
                    receipt is None
                    or latest.effect_state != "CONFIRMED"
                    or latest.provider_object_id is None
                    or receipt.provider_object_id != latest.provider_object_id
                    or receipt.safe_detail.get("run_id") != scope.run_id
                    or receipt.safe_detail.get("product_id") != str(manifest.product_id)
                ):
                    raise DraftRunRefused("attachment_sql_confirmation")
            known[position] = latest.provider_object_id
        if len(set(known.values())) != len(known):
            raise DraftRunRefused("duplicate_attachment_id")
        if confirmed and len(known) != len(keys):
            raise DraftRunRefused("attachment_sql_confirmation")
        return known


def _price(value: str) -> Decimal:
    try:
        price = Decimal(value)
    except InvalidOperation:
        raise DraftRunRefused("attachment_draft_price") from None
    if not price.is_finite() or price <= 0:
        raise DraftRunRefused("attachment_draft_price")
    return price


def _load_bytes(root: Path, reference: Path, expected: Attachment) -> bytes:
    """Read a bounded regular file through no-follow descriptors."""
    try:
        root = root.absolute()
        relative = reference.relative_to(root) if reference.is_absolute() else reference
        if not relative.parts or ".." in relative.parts:
            raise ValueError("attachment_path")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(root, flags | os.O_DIRECTORY)
        try:
            for index, part in enumerate(relative.parts):
                is_directory = index < len(relative.parts) - 1
                child = os.open(part, flags | (os.O_DIRECTORY if is_directory else 0), dir_fd=fd)
                os.close(fd)
                fd = child
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("attachment_path")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(expected.size_bytes + 1)
        finally:
            os.close(fd)
    except (OSError, ValueError, AttributeError):
        raise DraftRunRefused("attachment_local_file") from None
    if len(data) != expected.size_bytes or sha256(data).hexdigest() != expected.sha256:
        raise DraftRunRefused("attachment_bytes")
    return data


def _require_inventory(
    manifest: AttachmentManifest, files: tuple[ListingFile, ...], known: dict[int, str]
) -> None:
    if {file.rank: str(file.listing_file_id) for file in files} != known or len(files) != len(
        known
    ):
        raise DraftRunRefused("unbound_attachment_inventory")
    for file in files:
        expected = manifest.files[file.rank - 1]
        if file.filename != expected.filename or file.size_bytes != expected.size_bytes:
            raise DraftRunRefused("attachment_metadata")
