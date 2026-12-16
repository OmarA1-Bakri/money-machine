"""Render and retain bytes from the checked fixture product, never remote pages."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import asdict, replace
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from uuid import uuid5

from pydantic import TypeAdapter

from money_machine.agents.contracts.merchandising import IMAGE_ROLES
from money_machine.agents.implementations.merchandising import require_one_https_link
from money_machine.assets.design_tokens import listing_token_payload, load_tokens
from money_machine.assets.pdf_objects import delivery_link_uris

if TYPE_CHECKING:
    from money_machine.assets.asset_lineage import BoundAsset


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def write_json(path: Path, value: object) -> None:
    data = (json.dumps(value, default=str, sort_keys=True, indent=2) + "\n").encode()
    temporary = path.with_suffix(path.suffix + ".next")
    temporary.write_bytes(data)
    temporary.replace(path)


def verify_bundle(directory: Path) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in (directory / "lineage.jsonl").read_text().splitlines()]
    if not rows:
        raise ValueError("artifact manifest empty")
    for row in rows:
        path = directory / row["relative_path"]
        if not path.resolve().is_relative_to(directory.resolve()) or path.is_symlink():
            raise ValueError("artifact path escaped bundle")
        value = path.read_bytes()
        if len(value) != row["byte_size"] or sha(value) != row["sha256"]:
            raise ValueError(f"artifact bytes changed: {row['relative_path']}")
    return rows


def readme_links_for(
    secret_link: str,
    variant_links: tuple[tuple[str, str], ...],
) -> tuple[str, ...]:
    """The README order: each variant's own link, then the primary duplication link."""
    if not variant_links:
        raise ValueError("fixture PDF expected links missing")
    links = tuple(link for _name, link in variant_links)
    require_one_https_link(secret_link, label="fixture README primary link")
    for link in links:
        require_one_https_link(link, label="fixture README variant link")
    if len(set(links)) != len(links):
        raise ValueError("fixture README variant links must be distinct")
    if links[0] != secret_link:
        raise ValueError("fixture README primary link is not the first variant link")
    return (*links, secret_link)


def expected_readme_links(request) -> tuple[str, ...]:
    facts = [fact.fact_value for fact in request.facts if fact.fact_key == "secret_links"]
    if len(facts) != 1:
        raise ValueError("fixture PDF expected links missing")
    links: list[tuple[str, str]] = []
    for variant in request.variants:
        if variant.secret_link is None:
            raise ValueError("fixture PDF variant links missing")
        links.append((variant.name, variant.secret_link))
    return readme_links_for(facts[0], tuple(links))


def persisted_readme_links(
    fact_value: dict[str, Any],
    variant_names: tuple[str, ...],
) -> tuple[str, ...]:
    """Reuse the mapping written with the checked facts, not a repeated first link."""
    rows = fact_value.get("variant_links")
    if not isinstance(rows, list) or not rows:
        raise ValueError("fixture PDF variant mapping missing")
    mapping: list[tuple[str, str]] = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or frozenset(row) != frozenset({"name", "secret_link"})
            or not isinstance(row["name"], str)
            or not isinstance(row["secret_link"], str)
            or row["name"] == ""
            or row["secret_link"] == ""
        ):
            raise ValueError("fixture PDF variant mapping is malformed")
        mapping.append((row["name"], row["secret_link"]))
    if len(mapping) != len(variant_names) or {name for name, _link in mapping} != set(
        variant_names
    ):
        raise ValueError("fixture PDF variant mapping disagrees with persisted variants")
    value = fact_value.get("value")
    if not isinstance(value, str):
        raise ValueError("fixture PDF checked facts missing")
    return readme_links_for(value, tuple(mapping))


def admit_delivery_pdf(pdf: bytes, expected: tuple[str, ...]) -> None:
    actual = delivery_link_uris(pdf, accepted=frozenset(expected))
    if actual != expected:
        raise ValueError("fixture PDF links disagree with checked facts")


def validate_delivery_pdfs(directory: Path, readme_links: tuple[str, ...]) -> None:
    for name, expected in (("readme.pdf", readme_links), ("free_gift.pdf", ())):
        admit_delivery_pdf((directory / name).read_bytes(), expected)


def load_verified_assets(directory: Path, rows) -> tuple[BoundAsset, ...]:
    from money_machine.assets.asset_lineage import BoundAsset

    saved_assets = TypeAdapter(tuple[BoundAsset, ...]).validate_json(
        (directory / "bound-assets.json").read_bytes()
    )
    for asset in saved_assets:
        matched = [
            row for row in rows if str(directory / row["relative_path"]) == asset.storage_uri
        ]
        if len(matched) != 1 or matched[0]["sha256"] != asset.output_sha256:
            raise ValueError("saved asset binding disagrees with verified bytes")
    return saved_assets


def render_readme_pdf(*args: Any, **kwargs: Any) -> Any:
    """Keep the README renderer replaceable without loading browser tooling at startup."""
    from money_machine.assets.delivery_pdfs import render_readme_pdf as render

    return render(*args, **kwargs)


def render_bundle(spec, probe, built, request, copy, directory: Path):
    """Paint actual fixture structure; existing claim-gated renderers derive buyer files."""
    manifest = directory / "lineage.jsonl"
    if manifest.exists():
        rows = verify_bundle(directory)
        validate_delivery_pdfs(directory, expected_readme_links(request))
        saved_assets = load_verified_assets(directory, rows)
        return rows, saved_assets

    from playwright.sync_api import sync_playwright

    from money_machine.assets.asset_lineage import BoundAsset, bind_asset
    from money_machine.assets.delivery_pdfs import render_gift_pdf
    from money_machine.assets.listing_images import render_listing_images
    from money_machine.assets.screenshots import LAUNCH_ARGS
    from money_machine.assets.video import render_walkthrough

    rows: list[dict[str, Any]] = []
    assets: list[BoundAsset] = []

    def record(name: str, kind: str, value: bytes, parents=(), bound=None):
        path = directory / name
        if path.exists() and path.read_bytes() != value:
            raise ValueError(f"refuse replacing existing artifact: {name}")
        path.write_bytes(value)
        artifact_id = uuid5(spec.spec_id, name)
        row = dict(
            run_id=directory.parent.name,
            artifact_id=str(artifact_id),
            kind=kind,
            relative_path=name,
            sha256=sha(value),
            byte_size=len(value),
            product_id=str(spec.product_id),
            spec_version=spec.version,
            build_version=built.build_version,
            parent_artifact_ids=list(parents),
        )
        rows.append(row)
        if bound is not None:
            assets.append(replace(bound, output_sha256=row["sha256"], storage_uri=str(path)))
        return str(artifact_id)

    structure = {
        key: {identity: asdict(item) for identity, item in getattr(probe, key).items()}
        for key in ("pages", "databases", "blocks", "views", "linked_views")
    }
    structure_bytes = json.dumps(structure, default=str, sort_keys=True).encode()
    parent = record("product-structure.json", "product_structure", structure_bytes)
    # This HTML is generated only from actual fixture page/database/block objects.
    page = probe.pages[built.page_id]
    blocks = "".join(
        f"<p>{escape(getattr(block, 'content', ''))}</p>"
        for _, block in sorted(probe.blocks.items())
    )
    hubs = "".join(f"<li>{escape(hub.name)}</li>" for hub in spec.hubs)
    databases = "".join(f"<li>{escape(kind)}</li>" for kind, _ in built.database_ids)
    document = (
        "<!doctype html><html><meta charset='utf-8'><style>"
        "body{font-family:DejaVu Sans,sans-serif;background:#f6f3ee;"
        "color:#1c1917;margin:18px}h1{font-size:22px}p,li{font-size:12px}"
        "section{display:flex;gap:30px}</style>"
        f"<h1>{escape(page.title)}</h1><section><ul>{hubs}</ul>"
        f"<ul>{databases}</ul></section>{blocks}</html>"
    )
    html_id = record("product.html", "product_html", document.encode(), (parent,))
    screenshots = {}
    source_ids = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=list(LAUNCH_ARGS),
            executable_path=os.environ.get("MONEY_MACHINE_BROWSER_EXECUTABLE"),
        )
        context = browser.new_context(
            viewport={"width": 480, "height": 270}, java_script_enabled=False
        )
        context.route(
            "**/*",
            lambda route: (
                route.abort()
                if route.request.url.startswith(("http:", "https:"))
                else route.continue_()
            ),
        )
        tab = context.new_page()
        for index, variant in enumerate(built.variants):
            tab.set_content(document.replace("<h1>", f"<h1>{escape(variant.name)} · ", 1))
            value = tab.screenshot(type="png")
            name = f"screenshot-{index}.png"
            digest = sha(value)
            bound = BoundAsset(
                spec.product_id,
                spec.version,
                built.build_version,
                (),
                "",
                "actual-fixture-product-1",
                digest,
                480,
                270,
                None,
                "passed",
                str(directory / name),
                "screenshot",
            )
            source_ids.append(record(name, "screenshot", value, (html_id,), bound))
            screenshots[variant.name] = directory / name
        context.close()
        browser.close()
    primary = directory / "screenshot-0.png"
    screenshots.update({role: primary for role in IMAGE_ROLES})
    screenshots.update(
        {
            role: primary
            for role in (
                "dashboard",
                "notification_panel",
                "strongest_hubs",
                "colour_options",
                "duplication_access",
                "hub_1",
                "hub_2",
                "hub_3",
                "hub_4",
                "hub_5",
                "notification",
            )
        }
    )
    allowed = frozenset(sha(path.read_bytes()) for path in screenshots.values())
    tokens = load_tokens(listing_token_payload())
    for index, image in enumerate(
        render_listing_images(
            copy, request, screenshots, allowed, tokens, build_version=built.build_version
        )
    ):
        record(
            f"listing-{index + 1:02}.png",
            "listing_image",
            image.png,
            tuple(source_ids),
            bind_asset(image.lineage),
        )
    video = render_walkthrough(
        copy, request, screenshots, allowed, tokens, build_version=built.build_version
    )
    source_video = directory / "walkthrough.mkv"
    video_id = record("walkthrough.mkv", "walkthrough_source", video.video, tuple(source_ids))
    target = directory / "walkthrough.mp4"
    with TemporaryDirectory(prefix="money-machine-fixture-video-") as temporary:
        encoded = Path(temporary) / "walkthrough.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(source_video),
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-threads",
                "1",
                "-map_metadata",
                "-1",
                "-fflags",
                "+bitexact",
                "-flags:v",
                "+bitexact",
                str(encoded),
            ],
            check=True,
            capture_output=True,
        )
        video_bytes = encoded.read_bytes()
    record(
        "walkthrough.mp4",
        "walkthrough",
        video_bytes,
        (video_id,),
        bind_asset(video.lineage),
    )
    metadata = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(target)],
        check=True,
        capture_output=True,
    ).stdout
    observed = json.loads(metadata)
    if (
        "mp4" not in observed["format"]["format_name"]
        or observed["streams"][0]["codec_name"] != "h264"
    ):
        raise ValueError("MP4 codec verification failed")
    record("video-probe.json", "video_probe", metadata, (video_id,))
    for role, renderer in (("readme", render_readme_pdf), ("free_gift", render_gift_pdf)):
        pdf = renderer(copy, request, tokens, build_version=built.build_version)
        admit_delivery_pdf(pdf.pdf, expected_readme_links(request) if role == "readme" else ())
        record(f"{role}.pdf", "delivery_pdf", pdf.pdf, (), bind_asset(pdf.lineage))
    record(
        "README.txt",
        "readme_text",
        (
            "Fixture-only Notion product. Open product.html for the actual build export.\n"
            + "\n".join(f"{row.name}: {row.secret_link}" for row in built.variants)
        ).encode(),
        (parent,),
    )
    write_json(directory / "bound-assets.json", [asdict(asset) for asset in assets])
    (directory / "lineage.jsonl").write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    )
    verify_bundle(directory)
    return rows, tuple(assets)
