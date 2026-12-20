"""Verify owner-issued grants for attaching exact buyer files to one Etsy draft."""

from __future__ import annotations

import os
import stat
from base64 import b64decode
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, Self
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, model_validator

from money_machine.application.etsy_attachments import (
    AttachmentScope,
    RecheckableAttachmentAuthorizer,
)
from money_machine.domain.models._base import Sha256Hex, UtcDatetime
from money_machine.integrations.etsy.api_adapter import DraftTarget, EtsyAccess
from money_machine.integrations.etsy.attachment_manifest import AttachmentManifest

_SIGNATURE_DOMAIN: Final = b"money-machine:etsy:attachment-grant:v1\x00"
_MAX_ENVELOPE_BYTES: Final = 64 * 1024
# D-0040. The standalone launcher has no authority to lift this recorded hold.
_HELD_RUN: Final = "20261021T184946Z"


class _Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    payload: str
    signature: str


class EtsyAttachmentGrant(BaseModel):
    """The active slot attests current owner consent and shop capability for both actions."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    job_id: UUID
    workflow_id: UUID
    run_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    package_sha256: Sha256Hex
    target: DraftTarget
    manifest: AttachmentManifest
    mode: Literal["draft"]
    operations: tuple[Literal["etsy.read_draft"], Literal["etsy.upload_file"]]
    budget_microusd: Literal[0]
    valid_from: UtcDatetime
    expires_at: UtcDatetime

    @model_validator(mode="after")
    def check_binding(self) -> Self:
        target, manifest = self.target, self.manifest
        if (
            self.run_id == _HELD_RUN
            or self.valid_from >= self.expires_at
            or target.shop.shop_name != "QuietlyBuiltStudio"
            or manifest.shop_id != target.shop.shop_id
            or manifest.listing_id != target.listing_id
            or manifest.listing_version_id != target.listing_version_id
            or manifest.product_id != target.spec.product_id
        ):
            raise ValueError("invalid or held Etsy attachment scope")
        return self

    @property
    def scope(self) -> AttachmentScope:
        return AttachmentScope(
            self.job_id, self.workflow_id, self.run_id, self.package_sha256, self.manifest.sha256
        )


def _now() -> datetime:
    return datetime.now(UTC)


def _read_active_envelope(directory: Path) -> bytes:
    if os.name != "posix" or directory.resolve(strict=True) != directory:
        raise PermissionError("unsupported Etsy grant directory")
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.fstatvfs(directory_fd).f_flag & os.ST_RDONLY:
            raise PermissionError("Etsy grant directory must be read-only")
        file_fd = os.open(
            "active-grant.json",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
        try:
            if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                raise PermissionError("unsupported Etsy grant file")
            with os.fdopen(file_fd, "rb", closefd=False) as source:
                return source.read(_MAX_ENVELOPE_BYTES + 1)
        finally:
            os.close(file_fd)
    finally:
        os.close(directory_fd)


@dataclass(frozen=True, slots=True)
class SignedEtsyAttachmentGrantReader:
    """Reread the owner-controlled slot before each provider request."""

    directory: Path
    owner_public_key: Ed25519PublicKey

    def current(self, job_id: UUID) -> EtsyAttachmentGrant:
        try:
            data = _read_active_envelope(self.directory)
            if len(data) > _MAX_ENVELOPE_BYTES:
                raise ValueError("Etsy grant envelope too large")
            envelope = _Envelope.model_validate_json(data)
            payload = b64decode(envelope.payload, validate=True)
            signature = b64decode(envelope.signature, validate=True)
            self.owner_public_key.verify(signature, _SIGNATURE_DOMAIN + payload)
            grant = EtsyAttachmentGrant.model_validate_json(payload)
        except (OSError, RuntimeError, ValueError, InvalidSignature):
            raise PermissionError("invalid or missing Etsy attachment grant") from None
        if grant.job_id != job_id or not grant.valid_from <= _now() < grant.expires_at:
            raise PermissionError("Etsy attachment grant is outside its job or validity window")
        return grant

    def authorizer(self, initial: EtsyAttachmentGrant) -> RecheckableAttachmentAuthorizer:
        approved_scope = initial.scope
        filenames = frozenset(file.filename for file in initial.manifest.files)

        def verify(scope: AttachmentScope, access: EtsyAccess) -> None:
            if (
                self.current(initial.job_id) != initial
                or scope != approved_scope
                or access.shop != initial.target.shop
                or access.draft != initial.target
                or access.operation not in initial.operations
                or (
                    access.operation == "etsy.upload_file"
                    and (
                        access.manifest_sha256 != approved_scope.manifest_sha256
                        or access.filename not in filenames
                    )
                )
            ):
                raise PermissionError("Etsy attachment request is outside the current grant")

        return RecheckableAttachmentAuthorizer(verify)
