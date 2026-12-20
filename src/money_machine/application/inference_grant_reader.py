"""Read the current owner-issued A05 grant from a protected local source."""

from __future__ import annotations

import os
import stat
from base64 import b64decode
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict

from money_machine.application.inference_authorization import InferenceGrant

_SIGNATURE_DOMAIN: Final = b"money-machine:a05:inference-grant:v1\x00"
_MAX_ENVELOPE_BYTES: Final = 16 * 1024


class _Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    payload: str
    signature: str


def _is_read_only_mount(directory: Path) -> bool:
    if os.name != "posix":
        return False
    return bool(os.statvfs(directory).f_flag & os.ST_RDONLY)


@dataclass(frozen=True)
class SignedInferenceGrantReader:
    """Verify bytes from the active slot on every read, including after revocation."""

    directory: Path
    owner_public_key: Ed25519PublicKey

    def __call__(self, job_id: UUID) -> InferenceGrant | None:
        path = self.directory / "active-grant.json"
        try:
            if (
                self.directory.resolve(strict=True) != self.directory
                or not _is_read_only_mount(self.directory)
                or os.access(self.directory, os.W_OK)
                or not stat.S_ISREG(path.stat(follow_symlinks=False).st_mode)
                or os.access(path, os.W_OK)
            ):
                return None
            with path.open("rb") as source:
                data = source.read(_MAX_ENVELOPE_BYTES + 1)
            if len(data) > _MAX_ENVELOPE_BYTES:
                return None
            envelope = _Envelope.model_validate_json(data)
            payload = b64decode(envelope.payload, validate=True)
            signature = b64decode(envelope.signature, validate=True)
            self.owner_public_key.verify(signature, _SIGNATURE_DOMAIN + payload)
            grant = InferenceGrant.model_validate_json(payload)
        except (OSError, RuntimeError, ValueError, InvalidSignature):
            return None
        return grant if grant.job_id == job_id else None
