from dataclasses import replace
from hashlib import sha256
from uuid import UUID

import pytest

from money_machine.integrations.etsy.attachment_manifest import (
    Attachment,
    AttachmentManifest,
)

PACKAGE = b"approved pdf"
FILE = Attachment("guide.pdf", len(PACKAGE), sha256(PACKAGE).hexdigest())


def test_manifest_binds_listing_version_and_file_order() -> None:
    second = replace(FILE, filename="extras.zip")
    manifest = AttachmentManifest(UUID(int=1), UUID(int=2), 10, 20, (FILE, second))
    assert manifest.sha256 != replace(manifest, listing_version_id=UUID(int=3)).sha256
    assert manifest.sha256 != replace(manifest, listing_id=21).sha256
    assert manifest.sha256 != replace(manifest, files=(second, FILE)).sha256
    assert manifest.validated_file("guide.pdf", PACKAGE) == (1, FILE)


@pytest.mark.parametrize("body", [b"unproved pdf", b"short", bytearray(PACKAGE)])
def test_manifest_requires_exact_immutable_bytes(body: bytes) -> None:
    manifest = AttachmentManifest(UUID(int=1), UUID(int=2), 10, 20, (FILE,))
    with pytest.raises(ValueError, match="attachment_bytes"):
        manifest.validated_file(FILE.filename, body)


@pytest.mark.parametrize("name", ["../guide.pdf", "guide\r.pdf", "guide.html", "a" * 71 + ".pdf"])
def test_invalid_etsy_filenames_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match="attachment_filename"):
        replace(FILE, filename=name)


def test_manifest_rejects_ambiguous_names() -> None:
    with pytest.raises(ValueError, match="attachment_names"):
        AttachmentManifest(
            UUID(int=1), UUID(int=2), 10, 20, (FILE, replace(FILE, filename="GUIDE.pdf"))
        )
