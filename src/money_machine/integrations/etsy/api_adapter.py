"""Etsy Open API v3 readback and private digital-file upload port."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

import httpx

from money_machine.integrations.etsy.attachment_manifest import (
    MAX_FILES,
    Attachment,
    AttachmentManifest,
)
from money_machine.integrations.etsy.draft_client import (
    PAGE_CAP,
    PAGE_LIMIT,
    DraftSpec,
    draft_marker,
    fixture_hash,
)
from money_machine.integrations.etsy.sales_reader import ORIGIN

ProviderObject = Mapping[str, object]
Create = Callable[[], Awaitable[ProviderObject]]
Reconcile = Callable[[str | None], Awaitable[ProviderObject | None]]
_Operation = Literal["etsy.read_draft", "etsy.upload_file"]


class EtsyAPIRefused(ValueError):
    """A sanitized provider or local guard failure."""


class EtsyUploadUncertain(EtsyAPIRefused):
    """The original effect requires reconciliation before it can be treated as successful."""


class DraftEffects(Protocol):
    """The existing durable draft-effect boundary, supplied by the orchestrator."""

    async def assert_lease(self) -> None: ...

    async def execute(
        self,
        operation_key: str,
        *,
        provider: str,
        operation: str,
        create: Create,
        reconcile: Reconcile,
        shop_id: int,
    ) -> ProviderObject: ...


@dataclass(frozen=True, slots=True)
class ShopIdentity:
    shop_id: int
    owner_user_id: int
    shop_name: str

    def __post_init__(self) -> None:
        _id(self.shop_id, "shop_identity")
        _id(self.owner_user_id, "shop_identity")
        if not self.shop_name:
            raise EtsyAPIRefused("shop_identity")


@dataclass(frozen=True, slots=True)
class DraftTarget:
    shop: ShopIdentity
    spec: DraftSpec
    listing_id: int
    listing_version_id: UUID

    def __post_init__(self) -> None:
        _id(self.listing_id, "draft_binding")
        _id(self.spec.spec_version, "draft_binding")
        if self.spec.shop_id != self.shop.shop_id or self.spec.when_made == "made_to_order":
            raise EtsyAPIRefused("draft_binding")


@dataclass(frozen=True, slots=True)
class EtsyAccess:
    """Exact scope for the caller's current owner-grant check before each HTTP request."""

    operation: _Operation
    shop: ShopIdentity
    draft: DraftTarget | None = None
    manifest_sha256: str | None = None
    filename: str | None = None


@dataclass(frozen=True, slots=True)
class ListingFile:
    listing_file_id: int
    listing_id: int
    rank: int
    filename: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class AttachmentReceipt:
    shop: ShopIdentity
    listing_version_id: UUID
    manifest_sha256: str
    file: ListingFile
    approved_sha256: str

    @property
    def byte_verified(self) -> Literal[False]:
        """Etsy v3 listing-file readback supplies metadata only."""
        return False


class EtsyAPIAdapter:
    """Observe a bound draft and submit one authorized file via the durable effect engine."""

    def __init__(
        self,
        *,
        keystring: str,
        shared_secret: str,
        access_token: str,
        authorize: Callable[[EtsyAccess], Awaitable[None]],
        transport: httpx.AsyncBaseTransport | None = None,
        mode: str = "simulation",
    ) -> None:
        self._api_key = f"{keystring}:{shared_secret}"
        self._access_token = access_token
        self._authorize = authorize
        self._transport = transport
        self._mode = mode
        if not all(
            re.fullmatch(r"[A-Za-z0-9_.-]+", value)
            for value in (keystring, shared_secret, access_token)
        ):
            raise EtsyAPIRefused("credential_format")

    async def read_shop(self, shop: ShopIdentity) -> ShopIdentity:
        """Match the OAuth user and shop IDs to the configured shop owner and name."""
        return await self._read_shop(EtsyAccess("etsy.read_draft", shop))

    async def _read_shop(self, access: EtsyAccess) -> ShopIdentity:
        shop = access.shop
        me = await self._request(access, "/v3/application/users/me")
        if (
            not _same_id(me.get("shop_id"), shop.shop_id)
            or not _same_id(me.get("user_id"), shop.owner_user_id)
            or self._access_token.partition(".")[0] != str(shop.owner_user_id)
        ):
            raise EtsyAPIRefused("authenticated_shop")
        row = await self._request(access, f"/v3/application/shops/{shop.shop_id}")
        if (
            not _same_id(row.get("shop_id"), shop.shop_id)
            or not _same_id(row.get("user_id"), shop.owner_user_id)
            or row.get("shop_name") != shop.shop_name
        ):
            raise EtsyAPIRefused("shop_identity")
        return shop

    async def read_draft(self, target: DraftTarget) -> DraftTarget:
        """Walk the shop's private draft pages and require a unique matching version marker."""
        access = EtsyAccess("etsy.read_draft", target.shop, target)
        await self._read_shop(access)
        expected_marker = draft_marker(target.spec.spec_version, fixture_hash(target.spec))
        copy = target.spec.description
        separator = "\n" if copy and not copy.endswith("\n") else ""
        expected_description = (copy + separator + expected_marker).splitlines()
        count: int | None = None
        ids: set[int] = set()
        matched = False
        for page in range(PAGE_CAP):
            body = await self._request(
                access,
                f"/v3/application/shops/{target.shop.shop_id}/listings",
                params={"state": "draft", "limit": PAGE_LIMIT, "offset": page * PAGE_LIMIT},
            )
            count, rows = _page(body, "draft_inventory", count)
            if len(rows) != min(PAGE_LIMIT, count - len(ids)):
                raise EtsyAPIRefused("draft_inventory")
            for row in rows:
                listing_id = _id(row.get("listing_id"), "draft_inventory")
                if listing_id in ids:
                    raise EtsyAPIRefused("draft_inventory")
                ids.add(listing_id)
                description = row.get("description")
                markers = _markers(description)
                if listing_id != target.listing_id and expected_marker not in markers:
                    continue
                if (
                    listing_id != target.listing_id
                    or markers != [expected_marker]
                    or not isinstance(description, str)
                    or description.splitlines() != expected_description
                    or row.get("title") != target.spec.title
                    or not _same_id(row.get("shop_id"), target.shop.shop_id)
                    or not _same_id(row.get("user_id"), target.shop.owner_user_id)
                    or row.get("state") != "draft"
                    or row.get("listing_type") != "download"
                ):
                    raise EtsyAPIRefused("draft_binding")
                matched = True
            if len(ids) == count:
                if matched:
                    return target
                raise EtsyAPIRefused("draft_binding")
        raise EtsyAPIRefused("draft_inventory")

    async def read_listing_files(self, target: DraftTarget) -> tuple[ListingFile, ...]:
        """Read the complete file collection for the freshly bound private draft."""
        await self.read_draft(target)
        access = EtsyAccess("etsy.read_draft", target.shop, target)
        body = await self._request(access, _files_path(target))
        # getAllListingFiles has no offset, limit, or cursor in the Etsy v3 schema.
        count, rows = _page(body, "file_inventory")
        if count != len(rows) or count > MAX_FILES:
            raise EtsyAPIRefused("file_inventory")
        files = tuple(_file(row, target, "file_inventory") for row in rows)
        if (
            len({file.listing_file_id for file in files}) != count
            or len({file.filename.casefold() for file in files}) != count
        ):
            raise EtsyAPIRefused("file_inventory")
        return files

    async def upload_attachment(
        self,
        target: DraftTarget,
        manifest: AttachmentManifest,
        filename: str,
        data: bytes,
        *,
        effects: DraftEffects,
    ) -> AttachmentReceipt:
        """Submit approved bytes once and read back the accepted provider file identity."""
        self._require_draft_mode()
        if (
            manifest.product_id != target.spec.product_id
            or manifest.listing_version_id != target.listing_version_id
            or manifest.shop_id != target.shop.shop_id
            or manifest.listing_id != target.listing_id
        ):
            raise EtsyAPIRefused("manifest_binding")
        rank, expected = manifest.validated_file(filename, data)
        digest = manifest.sha256
        access = EtsyAccess("etsy.upload_file", target.shop, target, digest, filename)
        await self._authorize(access)
        accepted_row: ProviderObject | None = None
        observed_file: ListingFile | None = None

        async def create() -> ProviderObject:
            nonlocal accepted_row
            prior = await self.read_listing_files(target)
            _match_inventory(prior, manifest, expected, known_id=None)
            await effects.assert_lease()
            accepted_row = await self._request(
                access, _files_path(target), upload=(rank, expected, data)
            )
            try:
                uploaded_id = _file_id(accepted_row, target, "upload_response_identity")
            except EtsyAPIRefused:
                raise EtsyUploadUncertain("upload_response_identity") from None
            if any(file.listing_file_id == uploaded_id for file in prior):
                raise EtsyUploadUncertain("upload_response_identity")
            # SqlDraftEffects persists this ID before invoking reconciliation again.
            return {"id": str(uploaded_id)}

        async def reconcile(known_id: str | None) -> ProviderObject | None:
            nonlocal observed_file
            files = await self.read_listing_files(target)
            observed_file = _match_inventory(files, manifest, expected, known_id=known_id)
            if accepted_row is not None:
                accepted = _file(accepted_row, target, "attachment_metadata")
                _match_file(accepted, expected, rank)
            if observed_file is None:
                return None
            return {"id": str(observed_file.listing_file_id)}

        result = await effects.execute(
            f"etsy.upload_file:{digest}:{rank}",
            provider="etsy",
            operation="etsy.upload_file",
            shop_id=target.shop.shop_id,
            create=create,
            reconcile=reconcile,
        )
        if observed_file is None or str(observed_file.listing_file_id) != result.get("id"):
            raise EtsyUploadUncertain("missing_readback")
        return AttachmentReceipt(
            target.shop, target.listing_version_id, digest, observed_file, expected.sha256
        )

    async def _request(
        self,
        access: EtsyAccess,
        path: str,
        *,
        params: dict[str, str | int] | None = None,
        upload: tuple[int, Attachment, bytes] | None = None,
    ) -> ProviderObject:
        self._require_draft_mode()
        await self._authorize(access)
        try:
            async with httpx.AsyncClient(
                base_url=ORIGIN,
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
                timeout=20.0,
                headers={
                    "x-api-key": self._api_key,
                    "Authorization": f"Bearer {self._access_token}",
                },
            ) as client:
                if upload is None:
                    response = await client.get(path, params=params)
                else:
                    rank, file, data = upload
                    response = await client.post(
                        path,
                        data={"name": file.filename, "rank": str(rank)},
                        files={"file": (file.filename, data, "application/octet-stream")},
                    )
            if response.status_code == (200 if upload is None else 201):
                body = response.json(object_pairs_hook=_unique_object)
                if isinstance(body, dict):
                    return body
        except (httpx.HTTPError, ValueError):
            pass
        if upload is not None:
            raise EtsyUploadUncertain("upload_exchange")
        raise EtsyAPIRefused("read_exchange")

    def _require_draft_mode(self) -> None:
        if self._mode != "draft":
            raise EtsyAPIRefused("draft_mode_required")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    body = dict(pairs)
    if len(body) != len(pairs):
        raise ValueError("duplicate_json_member")
    return body


def _id(value: object, code: str) -> int:
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise EtsyAPIRefused(code)
    return value


def _same_id(value: object, expected: int) -> bool:
    return type(value) is int and value == expected


def _page(
    body: ProviderObject, code: str, expected: int | None = None
) -> tuple[int, list[ProviderObject]]:
    count, rows = body.get("count"), body.get("results")
    if (
        type(count) is not int
        or count < 0
        or (expected is not None and count != expected)
        or not isinstance(rows, list)
        or any(not isinstance(row, dict) for row in rows)
    ):
        raise EtsyAPIRefused(code)
    return count, rows


def _markers(description: object) -> list[str]:
    if not isinstance(description, str):
        return []
    return [line for line in description.splitlines() if line.startswith("mm-draft:")]


def _files_path(target: DraftTarget) -> str:
    return f"/v3/application/shops/{target.shop.shop_id}/listings/{target.listing_id}/files"


def _file_id(row: ProviderObject, target: DraftTarget, code: str) -> int:
    if not _same_id(row.get("listing_id"), target.listing_id) or (
        "shop_id" in row and not _same_id(row["shop_id"], target.shop.shop_id)
    ):
        raise EtsyAPIRefused(code)
    return _id(row.get("listing_file_id"), code)


def _file(row: ProviderObject, target: DraftTarget, code: str) -> ListingFile:
    file_id = _file_id(row, target, code)
    rank, filename, size = row.get("rank"), row.get("filename"), row.get("size_bytes")
    if (
        type(rank) is not int
        or rank < 0
        or not isinstance(filename, str)
        or not filename
        or type(size) is not int
        or size <= 0
    ):
        raise EtsyAPIRefused(code)
    return ListingFile(file_id, target.listing_id, rank, filename, size)


def _match_file(file: ListingFile, expected: Attachment, rank: int) -> None:
    if (
        file.filename != expected.filename
        or file.size_bytes != expected.size_bytes
        or file.rank != rank
    ):
        raise EtsyAPIRefused("attachment_metadata")


def _match_inventory(
    files: tuple[ListingFile, ...],
    manifest: AttachmentManifest,
    wanted: Attachment,
    *,
    known_id: str | None,
) -> ListingFile | None:
    approved = {file.filename: (rank, file) for rank, file in enumerate(manifest.files, 1)}
    match = None
    for file in files:
        entry = approved.get(file.filename)
        if entry is None:
            raise EtsyAPIRefused("attachment_metadata")
        rank, expected = entry
        _match_file(file, expected, rank)
        if expected == wanted:
            if str(file.listing_file_id) != known_id:
                raise EtsyAPIRefused("unbound_attachment")
            match = file
        elif str(file.listing_file_id) == known_id:
            raise EtsyAPIRefused("attachment_metadata")
    return match
