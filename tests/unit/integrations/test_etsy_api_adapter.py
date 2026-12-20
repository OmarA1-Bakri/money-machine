from dataclasses import replace
from hashlib import sha256
from uuid import UUID

import httpx
import pytest

from money_machine.integrations.etsy.api_adapter import (
    Create,
    DraftTarget,
    EtsyAccess,
    EtsyAPIAdapter,
    EtsyAPIRefused,
    EtsyUploadUncertain,
    ProviderObject,
    Reconcile,
    ShopIdentity,
)
from money_machine.integrations.etsy.attachment_manifest import Attachment, AttachmentManifest
from money_machine.integrations.etsy.draft_client import DraftSpec, draft_marker, fixture_hash

SHOP = ShopIdentity(10, 5, "TestShop")
SPEC = DraftSpec(UUID(int=1), 2, 10, "Guide", "Approved copy", "4.00", 999, "i_did", "2020_2026", 9)
TARGET = DraftTarget(SHOP, SPEC, 20, UUID(int=2))
PACKAGE = b"exact approved pdf bytes"
FILE = Attachment("guide.pdf", len(PACKAGE), sha256(PACKAGE).hexdigest())
MANIFEST = AttachmentManifest(SPEC.product_id, TARGET.listing_version_id, 10, 20, (FILE,))
DRAFT: dict[str, object] = {
    "listing_id": 20,
    "shop_id": 10,
    "user_id": 5,
    "state": "draft",
    "listing_type": "download",
    "title": SPEC.title,
    "description": f"{SPEC.description}\n{draft_marker(SPEC.spec_version, fixture_hash(SPEC))}",
}
METADATA: dict[str, object] = {
    "listing_file_id": 30,
    "listing_id": 20,
    "rank": 1,
    "filename": FILE.filename,
    "size_bytes": FILE.size_bytes,
}


class Effects:
    """Minimal durable engine contract double with a pending reservation."""

    def __init__(self) -> None:
        self.pending = False
        self.accepted_id: str | None = None
        self.checked_lease = False
        self.key: str | None = None

    async def assert_lease(self) -> None:
        assert self.pending
        self.checked_lease = True

    async def execute(
        self,
        operation_key: str,
        *,
        provider: str,
        operation: str,
        create: Create,
        reconcile: Reconcile,
        shop_id: int,
    ) -> ProviderObject:
        assert (provider, operation, shop_id) == ("etsy", "etsy.upload_file", 10)
        assert MANIFEST.sha256 in operation_key
        self.key = operation_key
        observed = await reconcile(self.accepted_id)
        if observed is not None:
            return observed
        if self.pending:
            raise EtsyUploadUncertain("durable_effect_pending")
        self.pending = True
        created = await create()
        self.accepted_id = str(created["id"])
        observed = await reconcile(self.accepted_id)
        if observed is None:
            raise EtsyUploadUncertain("missing_readback")
        return observed


class Etsy:
    def __init__(self) -> None:
        self.me: dict[str, object] = {"user_id": 5, "shop_id": 10}
        self.shop: dict[str, object] = {**self.me, "shop_name": "TestShop"}
        self.draft: dict[str, object] = DRAFT.copy()
        self.pages: dict[int, list[dict[str, object]]] = {}
        self.draft_count: int | None = None
        self.files: list[dict[str, object]] = []
        self.file_count: int | None = None
        self.uploaded: dict[str, object] = METADATA.copy()
        self.post_failure: str | None = None
        self.accesses: list[EtsyAccess] = []
        self.requests: list[httpx.Request] = []
        self.deny_upload = False
        self.effects = Effects()

    async def authorize(self, access: EtsyAccess) -> None:
        self.accesses.append(access)
        if access.operation == "etsy.upload_file":
            assert access.draft == TARGET
            assert access.manifest_sha256 == MANIFEST.sha256
            assert access.filename == FILE.filename
            if self.deny_upload:
                raise EtsyAPIRefused("grant")

    async def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "openapi.etsy.com"
        assert request.headers["x-api-key"] == "synthetic:fixture"
        assert request.headers["authorization"] == "Bearer 5.synthetic"
        if request.method == "POST":
            assert self.effects.checked_lease
            assert request.url.path == "/v3/application/shops/10/listings/20/files"
            content = await request.aread()
            assert request.headers["content-type"].startswith("multipart/form-data;")
            assert b'name="name"\r\n\r\nguide.pdf\r\n' in content
            assert b'name="file"; filename="guide.pdf"' in content
            assert b"\r\n\r\n" + PACKAGE + b"\r\n" in content
            assert b'name="rank"\r\n\r\n1\r\n' in content
            if self.post_failure == "timeout":
                raise httpx.ReadTimeout("synthetic")
            if self.post_failure == "redirect":
                return httpx.Response(307, headers={"Location": "https://example.invalid/"})
            if self.post_failure != "lost_readback":
                self.files.append(self.uploaded.copy())
            return httpx.Response(201, json=self.uploaded)
        assert request.method == "GET"
        match request.url.path:
            case "/v3/application/users/me":
                return httpx.Response(200, json=self.me)
            case "/v3/application/shops/10":
                return httpx.Response(200, json=self.shop)
            case "/v3/application/shops/10/listings":
                assert request.url.params["state"] == "draft"
                offset = int(request.url.params["offset"])
                rows = self.pages.get(offset, [self.draft])
                return httpx.Response(
                    200, json={"count": self.draft_count or len(rows), "results": rows}
                )
            case "/v3/application/shops/10/listings/20/files":
                assert not request.url.query
                return httpx.Response(
                    200,
                    json={
                        "count": len(self.files) if self.file_count is None else self.file_count,
                        "results": self.files,
                    },
                )
            case _:
                raise AssertionError(request.url.path)

    def adapter(self, *, mode: str = "draft") -> EtsyAPIAdapter:
        return EtsyAPIAdapter(
            keystring="synthetic",
            shared_secret="fixture",
            access_token="5.synthetic",
            authorize=self.authorize,
            transport=httpx.MockTransport(self.respond),
            mode=mode,
        )

    def post_count(self) -> int:
        return sum(req.method == "POST" for req in self.requests)


async def test_verified_upload_records_original_id_and_metadata_only() -> None:
    etsy = Etsy()
    adapter = etsy.adapter()
    receipt = await adapter.upload_attachment(
        TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
    )
    replay = await adapter.upload_attachment(
        TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
    )
    assert receipt == replay
    assert receipt.file.listing_file_id == 30
    assert receipt.manifest_sha256 == MANIFEST.sha256
    assert receipt.byte_verified is False
    assert etsy.effects.accepted_id == "30"
    assert etsy.post_count() == 1


async def test_undocumented_provider_field_is_not_byte_proof() -> None:
    etsy = Etsy()
    etsy.uploaded["sha256"] = FILE.sha256
    receipt = await etsy.adapter().upload_attachment(
        TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
    )
    assert receipt.byte_verified is False


async def test_lost_readback_reconciles_accepted_id_without_another_upload() -> None:
    etsy = Etsy()
    etsy.post_failure = "lost_readback"
    adapter = etsy.adapter()
    with pytest.raises(EtsyUploadUncertain, match="missing_readback"):
        await adapter.upload_attachment(
            TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
        )
    assert etsy.effects.accepted_id == "30"

    etsy.files = [METADATA]
    receipt = await adapter.upload_attachment(
        TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
    )
    assert receipt.file.listing_file_id == 30
    assert etsy.post_count() == 1


@pytest.mark.parametrize("field", ["size_bytes", "filename", "rank"])
async def test_mismatching_upload_response_preserves_id_and_requires_reconciliation(
    field: str,
) -> None:
    etsy = Etsy()
    etsy.uploaded[field] = "extra.pdf" if field == "filename" else 2
    with pytest.raises(EtsyAPIRefused, match="attachment_metadata"):
        await etsy.adapter().upload_attachment(
            TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
        )
    assert etsy.effects.accepted_id == "30"
    assert etsy.post_count() == 1


@pytest.mark.parametrize("failure", ["timeout", "redirect"])
async def test_uncertain_upload_is_never_reposted_or_adopted_by_name(failure: str) -> None:
    etsy = Etsy()
    etsy.post_failure = failure
    adapter = etsy.adapter()
    with pytest.raises(EtsyUploadUncertain):
        await adapter.upload_attachment(
            TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
        )
    with pytest.raises(EtsyUploadUncertain, match="durable_effect_pending"):
        await adapter.upload_attachment(
            TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
        )
    etsy.files.append(METADATA)
    with pytest.raises(EtsyAPIRefused, match="unbound_attachment"):
        await adapter.upload_attachment(
            TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
        )
    assert etsy.post_count() == 1


@pytest.mark.parametrize("field,value", [("shop_id", 11), ("user_id", 6)])
async def test_authenticated_owner_and_shop_must_match(field: str, value: int) -> None:
    etsy = Etsy()
    etsy.me[field] = value
    with pytest.raises(EtsyAPIRefused, match="authenticated_shop"):
        await etsy.adapter().read_shop(SHOP)
    assert len(etsy.requests) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("shop_id", 11),
        ("state", "active"),
        ("listing_type", "physical"),
        ("title", "Edited title"),
        ("description", "Approved copy\n" + draft_marker(1, fixture_hash(SPEC))),
    ],
)
async def test_wrong_draft_cannot_receive_files(field: str, value: object) -> None:
    etsy = Etsy()
    etsy.draft[field] = value
    with pytest.raises(EtsyAPIRefused, match="draft_binding"):
        await etsy.adapter().upload_attachment(
            TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
        )
    assert etsy.post_count() == 0


async def test_only_exact_manifest_version_and_bytes_are_admitted() -> None:
    etsy = Etsy()
    adapter = etsy.adapter()
    with pytest.raises(EtsyAPIRefused, match="manifest_binding"):
        await adapter.upload_attachment(
            TARGET,
            replace(MANIFEST, listing_version_id=UUID(int=3)),
            FILE.filename,
            PACKAGE,
            effects=etsy.effects,
        )
    with pytest.raises(ValueError, match="attachment_bytes"):
        await adapter.upload_attachment(
            TARGET, MANIFEST, FILE.filename, b"changed", effects=etsy.effects
        )
    assert not etsy.requests


async def test_authority_is_required_for_write_and_mode_is_private_draft() -> None:
    etsy = Etsy()
    etsy.deny_upload = True
    with pytest.raises(EtsyAPIRefused, match="grant"):
        await etsy.adapter().upload_attachment(
            TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
        )
    assert etsy.post_count() == 0
    assert not etsy.effects.pending
    etsy.requests.clear()
    for mode in ("simulation", "live"):
        with pytest.raises(EtsyAPIRefused, match="draft_mode_required"):
            await etsy.adapter(mode=mode).read_shop(SHOP)
    assert not etsy.requests


@pytest.mark.parametrize("fault", ["partial", "duplicate_id", "duplicate_name", "foreign_listing"])
async def test_invalid_file_inventory_blocks_upload(fault: str) -> None:
    etsy = Etsy()
    etsy.files = [METADATA]
    if fault == "partial":
        etsy.file_count = 2
    elif fault == "duplicate_id":
        etsy.files.append({**METADATA, "filename": "other.pdf", "rank": 2})
    elif fault == "duplicate_name":
        etsy.files.append({**METADATA, "listing_file_id": 31, "rank": 2})
    else:
        etsy.files = [{**METADATA, "listing_id": 21}]
    with pytest.raises(EtsyAPIRefused, match="file_inventory"):
        await etsy.adapter().upload_attachment(
            TARGET, MANIFEST, FILE.filename, PACKAGE, effects=etsy.effects
        )
    assert etsy.post_count() == 0


@pytest.mark.parametrize("fault", [None, "partial", "duplicate"])
async def test_draft_pagination_reconciles_all_pages(fault: str | None) -> None:
    etsy = Etsy()
    etsy.pages[0] = [
        {**DRAFT, "listing_id": 100 + i, "description": "Other file"} for i in range(100)
    ]
    etsy.draft_count = 101
    etsy.pages[100] = [DRAFT]
    if fault == "partial":
        etsy.pages[100] = []
    elif fault == "duplicate":
        etsy.pages[0][0] = {**DRAFT, "listing_id": 100}
    adapter = etsy.adapter()
    if fault is None:
        assert await adapter.read_draft(TARGET) == TARGET
    else:
        with pytest.raises(EtsyAPIRefused, match=r"draft_(inventory|binding)"):
            await adapter.read_draft(TARGET)
