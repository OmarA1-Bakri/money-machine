"""Durable fixture-provider data, separate from the existing build checkpoint engine."""

from __future__ import annotations

import dataclasses
import inspect
import json
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from money_machine.agents.implementations.notion_product_builder import (
    PRODUCT_ID_PROPERTY,
    SPEC_ID_PROPERTY,
    require_workspace_id,
)
from money_machine.agents.implementations.notion_progress import ProductBuildError
from money_machine.assets.fixture_bundle import write_json
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.integrations.notion import domain
from money_machine.integrations.notion.fixture_adapter import FixtureNotionAdapter

COLLECTION_TYPES = {
    "workspaces": (domain.NotionWorkspace,),
    "pages": (domain.NotionPage,),
    "databases": (domain.NotionDatabase,),
    "blocks": (domain.NotionTextBlock, domain.NotionCalloutBlock),
    "views": (domain.NotionView,),
    "linked_views": (domain.NotionLinkedView,),
}
TYPES = {
    name: value
    for name, value in vars(domain).items()
    if isinstance(value, type) and dataclasses.is_dataclass(value)
}


def encode(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return {
            "type": type(value).__name__,
            "fields": {
                field.name: encode(getattr(value, field.name))
                for field in dataclasses.fields(value)
            },
        }
    if isinstance(value, datetime):
        return {"datetime": value.isoformat()}
    if isinstance(value, tuple):
        return {"tuple": [encode(item) for item in value]}
    if isinstance(value, list):
        return [encode(item) for item in value]
    if isinstance(value, dict):
        return {key: encode(item) for key, item in value.items()}
    return value


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"datetime"}:
        return datetime.fromisoformat(value["datetime"])
    if set(value) == {"tuple"}:
        return tuple(decode(item) for item in value["tuple"])
    if set(value) == {"type", "fields"}:
        if value["type"] not in TYPES:
            raise ValueError("unknown fixture provider type")
        return TYPES[value["type"]](**{key: decode(item) for key, item in value["fields"].items()})
    return {key: decode(item) for key, item in value.items()}


def _snapshot_payload(raw: bytes) -> dict[str, dict[str, object]]:
    """Decode one snapshot without touching the file it came from."""
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise ProductBuildError("fixture provider snapshot could not be read") from None
    try:
        payload = decode(json.loads(text))
    except (AttributeError, TypeError, ValueError, RecursionError):
        raise ProductBuildError("fixture provider snapshot is invalid") from None
    if type(payload) is not dict or set(payload) != set(COLLECTION_TYPES):
        raise ProductBuildError("fixture provider snapshot shape is invalid")
    for name, kinds in COLLECTION_TYPES.items():
        records = payload[name]
        if type(records) is not dict or any(
            type(record) not in kinds or record.id != identifier
            for identifier, record in records.items()
        ):
            raise ProductBuildError("fixture provider snapshot collection is invalid")
    return cast(dict[str, dict[str, object]], payload)


def _apply_snapshot(probe: FixtureNotionAdapter, payload: dict[str, dict[str, object]]) -> None:
    for name in COLLECTION_TYPES:
        setattr(probe, name, payload[name])


def restore_probe(data: bytes) -> FixtureNotionAdapter:
    """Restore saved simulated state from bytes only.

    Nothing is read from or written to disk, and no adapter call persists. A
    caller that already holds immutable evidence can therefore inspect it
    without changing the evidence bytes.
    """
    if type(data) is not bytes:
        raise ProductBuildError("fixture provider snapshot is invalid")
    probe = FixtureNotionAdapter()
    _apply_snapshot(probe, _snapshot_payload(data))
    return probe


def _restore_snapshot(probe: FixtureNotionAdapter, path: Path, *, require_existing: bool) -> None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if require_existing:
            raise ProductBuildError("fixture provider snapshot is missing") from None
        return
    except OSError:
        raise ProductBuildError("fixture provider snapshot could not be read") from None
    _apply_snapshot(probe, _snapshot_payload(raw))


def durable_probe(
    path: Path, *, require_existing: bool = False, primary_spec: ProductSpec | None = None
) -> FixtureNotionAdapter:
    """Restore saved simulated state without writing on open."""
    probe = FixtureNotionAdapter()
    _restore_snapshot(probe, path, require_existing=require_existing)

    def persist():
        write_json(path, encode({name: getattr(probe, name) for name in COLLECTION_TYPES}))

    for name in dir(probe):
        original = getattr(probe, name)
        if name.startswith("_") or not inspect.iscoroutinefunction(original):
            continue

        def bind(method, method_name: str):
            async def wrapped(*args, **kwargs):
                first_page = method_name == "create_page" and not probe.pages
                result = await method(*args, **kwargs)
                # The builder normally sets ownership only after create_page returns.
                if (
                    first_page
                    and primary_spec is not None
                    and result.parent_type == "workspace"
                    and result.parent_id == require_workspace_id(probe)
                    and result.title == primary_spec.title
                ):
                    result.properties[SPEC_ID_PROPERTY] = str(primary_spec.spec_id)
                    result.properties[PRODUCT_ID_PROPERTY] = str(primary_spec.product_id)
                persist()
                return result

            return wrapped

        setattr(probe, name, bind(original, name))
    return probe
