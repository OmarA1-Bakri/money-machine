import json
import os
from base64 import b64encode
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from money_machine.application import etsy_attachment_authorization as auth
from money_machine.application.etsy_attachments import AttachmentScope, EtsyAttachmentRuntime
from money_machine.cli import etsy_attachments as cli
from money_machine.integrations.etsy.api_adapter import (
    AttachmentReceipt,
    DraftTarget,
    EtsyAccess,
    EtsyAPIAdapter,
    ListingFile,
    ShopIdentity,
)
from money_machine.integrations.etsy.attachment_manifest import Attachment, AttachmentManifest
from money_machine.integrations.etsy.draft_client import DraftSpec

_JOB = UUID(int=1)
_WORKFLOW = UUID(int=2)
_VERSION = UUID(int=3)
_PRODUCT = UUID(int=4)
_SHOP = ShopIdentity(10, 5, "QuietlyBuiltStudio")
_TARGET = DraftTarget(
    _SHOP,
    DraftSpec(_PRODUCT, 1, 10, "Guide", "Copy", "4", 999, "i_did", "2020_2026", 9),
    20,
    _VERSION,
)
_FILE = Attachment("guide.pdf", 7, "a" * 64)
_MANIFEST = AttachmentManifest(_PRODUCT, _VERSION, 10, 20, (_FILE,))
_SCOPE = AttachmentScope(_JOB, _WORKFLOW, "test-run", "b" * 64, _MANIFEST.sha256)
_UPLOAD = EtsyAccess("etsy.upload_file", _SHOP, _TARGET, _MANIFEST.sha256, _FILE.filename)
_ARGS = ["--mode", "draft", "--job-id", str(_JOB), "--lease-owner", "fixture"]
_PRIVATE_KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
_NOW = datetime(2026, 1, 2, tzinfo=UTC)


def _payload() -> dict[str, object]:
    return {
        "job_id": _JOB,
        "workflow_id": _WORKFLOW,
        "run_id": _SCOPE.run_id,
        "package_sha256": _SCOPE.package_sha256,
        "target": asdict(_TARGET),
        "manifest": asdict(_MANIFEST),
        "mode": "draft",
        "operations": ["etsy.read_draft", "etsy.upload_file"],
        "budget_microusd": 0,
        "valid_from": _NOW - timedelta(minutes=1),
        "expires_at": _NOW + timedelta(minutes=1),
    }


def _envelope(**changes: object) -> bytes:
    payload = json.dumps(_payload() | changes, default=str).encode()
    signature = _PRIVATE_KEY.sign(b"money-machine:etsy:attachment-grant:v1\x00" + payload)
    return json.dumps(
        {"payload": b64encode(payload).decode(), "signature": b64encode(signature).decode()}
    ).encode()


@pytest.fixture
def slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "active-grant.json"
    path.write_bytes(_envelope())

    def read(directory: Path) -> bytes:
        assert directory == tmp_path
        return path.read_bytes()

    monkeypatch.setattr(auth, "_read_active_envelope", read)
    monkeypatch.setattr(auth, "_now", lambda: _NOW)
    return path


@pytest.mark.parametrize(
    "changes",
    [
        {"job_id": UUID(int=90)},
        {"expires_at": _NOW},
        {"valid_from": _NOW + timedelta(seconds=1)},
        {"mode": "live"},
        {"budget_microusd": 1},
        {"operations": ["etsy.upload_file"]},
        {"run_id": "20261021T184946Z"},
    ],
)
def test_signed_unsupported_authority_is_refused(slot: Path, changes: dict[str, object]) -> None:
    slot.write_bytes(_envelope(**changes))
    reader = auth.SignedEtsyAttachmentGrantReader(slot.parent, _PRIVATE_KEY.public_key())
    with pytest.raises(PermissionError):
        reader.current(_JOB)


def test_tampered_payload_and_untrusted_signer_are_refused(slot: Path) -> None:
    trusted = auth.SignedEtsyAttachmentGrantReader(slot.parent, _PRIVATE_KEY.public_key())
    another_key = Ed25519PrivateKey.from_private_bytes(bytes(reversed(range(32))))
    with pytest.raises(PermissionError):
        auth.SignedEtsyAttachmentGrantReader(slot.parent, another_key.public_key()).current(_JOB)
    envelope = json.loads(slot.read_bytes())
    envelope["payload"] = json.loads(_envelope(package_sha256="c" * 64))["payload"]
    slot.write_text(json.dumps(envelope))
    with pytest.raises(PermissionError):
        trusted.current(_JOB)


async def test_requests_require_the_current_exact_scope(slot: Path) -> None:
    reader = auth.SignedEtsyAttachmentGrantReader(slot.parent, _PRIVATE_KEY.public_key())
    authorize = reader.authorizer(reader.current(_JOB))
    await authorize(_SCOPE, EtsyAccess("etsy.read_draft", _SHOP, _TARGET))
    await authorize(_SCOPE, _UPLOAD)
    for scope, access in (
        (replace(_SCOPE, workflow_id=UUID(int=90)), _UPLOAD),
        (replace(_SCOPE, run_id="other-run"), _UPLOAD),
        (replace(_SCOPE, package_sha256="c" * 64), _UPLOAD),
        (replace(_SCOPE, manifest_sha256="c" * 64), _UPLOAD),
        (_SCOPE, replace(_UPLOAD, shop=replace(_SHOP, owner_user_id=8))),
        (_SCOPE, replace(_UPLOAD, draft=replace(_TARGET, listing_id=30))),
        (_SCOPE, replace(_UPLOAD, draft=replace(_TARGET, listing_version_id=UUID(int=90)))),
        (_SCOPE, replace(_UPLOAD, manifest_sha256="c" * 64)),
        (_SCOPE, replace(_UPLOAD, filename="other.pdf")),
    ):
        with pytest.raises(PermissionError):
            await authorize(scope, access)
    slot.write_bytes(_envelope(expires_at=_NOW + timedelta(minutes=2)))
    with pytest.raises(PermissionError):
        await authorize(_SCOPE, _UPLOAD)
    slot.unlink()
    with pytest.raises(PermissionError):
        await authorize(_SCOPE, _UPLOAD)


async def test_wrong_draft_and_tampered_slot_never_reach_provider(slot: Path) -> None:
    reader = auth.SignedEtsyAttachmentGrantReader(slot.parent, _PRIVATE_KEY.public_key())
    authorize = reader.authorizer(reader.current(_JOB))

    async def authorize_access(access: EtsyAccess) -> None:
        await authorize(_SCOPE, access)

    def request(_request: httpx.Request) -> httpx.Response:
        pytest.fail("refused draft reached the provider transport")

    adapter = EtsyAPIAdapter(
        keystring="fixture-key",
        shared_secret="fixture-secret",
        access_token="5.fixture",
        authorize=authorize_access,
        mode="draft",
        transport=httpx.MockTransport(request),
    )
    with pytest.raises(PermissionError):
        await adapter.read_listing_files(replace(_TARGET, listing_id=30))
    envelope = json.loads(slot.read_bytes())
    envelope["signature"] = b64encode(bytes(64)).decode()
    slot.write_text(json.dumps(envelope))
    with pytest.raises(PermissionError):
        await adapter.read_listing_files(_TARGET)


@pytest.mark.skipif(os.name != "posix", reason="protected grant mounts require POSIX")
def test_writable_grant_directory_is_refused(tmp_path: Path) -> None:
    (tmp_path / "active-grant.json").write_bytes(_envelope())
    reader = auth.SignedEtsyAttachmentGrantReader(tmp_path, _PRIVATE_KEY.public_key())
    with pytest.raises(PermissionError):
        reader.current(_JOB)


def test_direct_cli_composes_draft_runtime_and_refuses_before_writes(
    slot: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in {
        "APP_ENV": "production",
        "MONEY_MACHINE_DATABASE_URL": "postgresql+asyncpg://fixture@localhost/fixture",
        "MONEY_MACHINE_ETSY_GRANT_DIRECTORY": str(slot.parent),
        "MONEY_MACHINE_ETSY_OWNER_PUBLIC_KEY": _PRIVATE_KEY.public_key().public_bytes_raw().hex(),
        "MONEY_MACHINE_ETSY_KEYSTRING": "fixture-key",
        "MONEY_MACHINE_ETSY_SHARED_SECRET": "fixture-secret",
        "MONEY_MACHINE_ETSY_ACCESS_TOKEN": "5.fixture",
    }.items():
        monkeypatch.setenv(name, value)

    writes: list[UUID] = []
    requested = _UPLOAD

    async def attach(
        runtime: EtsyAttachmentRuntime, job_id: UUID, lease_owner: str
    ) -> tuple[AttachmentReceipt, ...]:
        assert runtime.mode == "draft"
        assert runtime.target == _TARGET
        assert runtime.factory.kw["bind"] is not None
        assert lease_owner == "fixture"
        assert runtime.authorize is not None
        await runtime.authorize(_SCOPE, requested)
        writes.append(job_id)
        return (
            AttachmentReceipt(
                _SHOP,
                _VERSION,
                _MANIFEST.sha256,
                ListingFile(42, 20, 1, "guide.pdf", 7),
                _FILE.sha256,
            ),
        )

    monkeypatch.setattr(EtsyAttachmentRuntime, "attach", attach)
    requested = replace(_UPLOAD, draft=replace(_TARGET, listing_id=30))
    assert cli.main(_ARGS) == 78
    assert writes == []
    requested = _UPLOAD
    assert cli.main(_ARGS) == 0
    assert writes == [_JOB]
    output = capsys.readouterr()
    assert json.loads(output.out)["listing_file_ids"] == [42]
    assert json.loads(output.out)["provider_bytes_verified"] is False
    monkeypatch.delenv("MONEY_MACHINE_ETSY_ACCESS_TOKEN")
    assert cli.main(_ARGS) == 78
    monkeypatch.setenv("MONEY_MACHINE_ETSY_ACCESS_TOKEN", "5.fixture")
    slot.unlink()
    assert cli.main(_ARGS) == 78
    assert writes == [_JOB]
