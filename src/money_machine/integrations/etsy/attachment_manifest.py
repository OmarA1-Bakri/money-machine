"""Immutable buyer-file identities for one Etsy draft and listing version."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

MAX_FILES = 5
_MAX_FILE_BYTES = 20_000_000
_EXTENSIONS = frozenset(
    {
        "bmp",
        "doc",
        "gif",
        "jpeg",
        "jpg",
        "mobi",
        "mov",
        "mp3",
        "mpeg",
        "pdf",
        "png",
        "psp",
        "rtf",
        "stl",
        "txt",
        "zip",
        "epub",
        "ibook",
    }
)
_FILENAME = re.compile(r"[A-Za-z0-9_.-]{1,70}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class Attachment:
    filename: str
    size_bytes: int
    sha256: str

    def __post_init__(self) -> None:
        stem, separator, extension = self.filename.rpartition(".")
        if (
            not _FILENAME.fullmatch(self.filename)
            or not separator
            or not stem.strip(".")
            or extension.lower() not in _EXTENSIONS
        ):
            raise ValueError("attachment_filename")
        if type(self.size_bytes) is not int or not 0 < self.size_bytes <= _MAX_FILE_BYTES:
            raise ValueError("attachment_size")
        if not _SHA256.fullmatch(self.sha256):
            raise ValueError("attachment_sha256")


@dataclass(frozen=True, slots=True)
class AttachmentManifest:
    product_id: UUID
    listing_version_id: UUID
    shop_id: int
    listing_id: int
    files: tuple[Attachment, ...]

    def __post_init__(self) -> None:
        if any(type(value) is not int or value <= 0 for value in (self.shop_id, self.listing_id)):
            raise ValueError("attachment_target")
        if type(self.files) is not tuple or not 1 <= len(self.files) <= MAX_FILES:
            raise ValueError("attachment_count")
        if len({file.filename.casefold() for file in self.files}) != len(self.files):
            raise ValueError("attachment_names")

    @property
    def sha256(self) -> str:
        payload = [
            "etsy-attachment-manifest-v1",
            str(self.product_id),
            str(self.listing_version_id),
            self.shop_id,
            self.listing_id,
            [(file.filename, file.size_bytes, file.sha256) for file in self.files],
        ]
        return sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()

    def validated_file(self, filename: str, data: bytes) -> tuple[int, Attachment]:
        """Give the multipart rank and expected metadata for the exact bytes supplied."""
        for rank, file in enumerate(self.files, 1):
            if file.filename != filename:
                continue
            if (
                type(data) is not bytes
                or len(data) != file.size_bytes
                or sha256(data).hexdigest() != file.sha256
            ):
                raise ValueError("attachment_bytes")
            return rank, file
        raise ValueError("attachment_not_in_manifest")
