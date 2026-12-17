"""Observe the same committed simulation from SQL, the operator API and Chromium."""

import asyncio
import json
import os
from collections.abc import Iterator
from datetime import timedelta
from hashlib import sha256
from multiprocessing import get_context
from pathlib import Path
from unittest.mock import patch
from uuid import UUID
from zipfile import ZipFile

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.simulated_delivery_package import (
    SimulatedDeliveryPackage,
    admit_simulated_preflight,
)
from money_machine.application.simulated_publication import (
    _copy_pdf,  # pyright: ignore[reportPrivateUsage]  # Isolate filesystem fault injection.
)
from money_machine.orchestration.successor_factory import SuccessorFactory
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.e2e.test_operator_console import browser_page, serve_operator_stack
from tests.integration.test_joined_staging import (
    claimed_qa as claimed_qa,
)
from tests.integration.test_joined_staging import (
    claimed_variant as claimed_variant,
)
from tests.integration.test_joined_staging import (
    delivery as delivery,
)
from tests.integration.test_joined_staging import (
    exercise_joined_publication,
)
from tests.integration.test_joined_staging import (
    pending_publication as pending_publication,
)
from tests.integration.test_joined_staging import (
    released_variant as released_variant,
)
from tests.integration.test_joined_staging import (
    run_id as run_id,
)
from tests.integration.test_joined_staging import (
    verified_claim as verified_claim,
)
from tests.integration.test_simulated_qa_worker import EXECUTED_DEDUPE


def _observe(
    url: str, root: Path, run: str, ids: dict[str, str], pdf: bytes, jobs: list[dict[str, str]]
) -> None:
    with serve_operator_stack(url, run, root, ids) as stack, browser_page() as page:
        page.context.tracing.start(snapshots=True)
        with httpx.Client(base_url=stack.api_url, timeout=15, trust_env=False) as client:
            summary = client.get(f"/operator/runs/{run}/summary").raise_for_status().json()
            assert summary["run_id"] == run and summary["execution_mode"] == "fixture"
            for field in ("workflow_id", "product_id", "listing_version_id"):
                assert summary[field] == ids[field]
            assert all(job in summary["jobs"] for job in jobs)
            (artifact,) = summary["artifacts"]
            assert artifact["id"] == ids["artifact"] and artifact["byte_size"] == len(pdf)
            assert client.get(artifact["href"]).raise_for_status().content == pdf
            for route, view, key in [
                ("/", "now", "product_id"),
                ("/shop", "shop", "listing_version_id"),
            ]:
                page.goto(
                    f"{stack.web_url}{route}?run_id={run}", wait_until="networkidle", timeout=60000
                )
                assert run in page.locator("main").inner_text()
                card = page.locator(
                    f'article.record-card[data-record-id="{ids[key]}"]'
                ).inner_text()
                envelope = (
                    client.get(f"/operator/{view}", params={"run_id": run})
                    .raise_for_status()
                    .json()
                )
                assert envelope["run_id"] == run and envelope["execution_mode"] == "fixture"
                (item,) = [row for row in envelope["items"] if row["id"] == ids[key]]
                for field in ("product_id", "listing_version_id"):
                    assert item[field] == ids[field] and ids[field] in card
                if view == "now":
                    job_list = page.get_by_role("list", name="Stored workflow jobs")
                    for job in jobs:
                        row = job_list.get_by_role("listitem").filter(has_text=job["id"])
                        assert job["job_type"] in row.inner_text()
                        assert row.locator(".state").inner_text() == job["status"]
            href = page.locator(".artifact-list a").get_attribute("href")
            assert href is not None
            assert href == f"/api/runs/{run}/artifacts/{ids['artifact']}"
            with page.expect_response(stack.web_url + href, timeout=180_000) as download:
                page.locator(".artifact-list a").evaluate(
                    """async link => {
                        const signal = AbortSignal.timeout(175000);
                        const response = await fetch(link.href, {signal});
                        await response.arrayBuffer();
                    }""",
                    timeout=180_000,
                )
            assert download.value.ok and download.value.body() == pdf
        page.context.tracing.stop(path=root / "operator.zip")
        with ZipFile(root / "operator.zip") as trace:
            network = trace.read("trace.network")
            assert f"/shop?run_id={run}".encode() in network
            assert any(
                all(job["id"].encode() in body for job in jobs)
                for body in _trace_response_bodies(trace, f"{stack.web_url}/?run_id={run}")
            ), "missing traced workflow page with the SQL job identities"
            _assert_trace_pdf(trace, stack.web_url + href, pdf)


def _trace_response_bodies(trace: ZipFile, url: str) -> Iterator[bytes]:
    for line in trace.read("trace.network").splitlines():
        event = json.loads(line)
        if event["type"] != "resource-snapshot":
            continue
        snapshot = event["snapshot"]
        request = snapshot["request"]
        if request["method"] != "GET" or request["url"] != url:
            continue
        response = snapshot["response"]
        if 200 <= response["status"] < 300:
            resource = response["content"]["_file"]
            assert resource.startswith("resources/")
            yield trace.read(resource)


def _assert_trace_pdf(trace: ZipFile, url: str, pdf: bytes) -> None:
    bodies = list(_trace_response_bodies(trace, url))
    assert bodies, "missing successful artifact response"
    assert all(body == pdf for body in bodies)


def test_unrelated_trace_body(tmp_path: Path) -> None:
    url = "http://127.0.0.1:8001/api/runs/run/artifacts/artifact"
    pdf = b"%PDF-original"
    with ZipFile(tmp_path / "trace.zip", "w") as trace:
        events = []
        for request_url, status, resource in [
            (url, 200, "wrong.pdf"),
            (url.replace(":8001", ":8002"), 200, "match.pdf"),
            (url, 404, "match.pdf"),
        ]:
            snapshot = {
                "request": {"url": request_url, "method": "GET"},
                "response": {"status": status, "content": {"_file": f"resources/{resource}"}},
            }
            events.append(json.dumps({"type": "resource-snapshot", "snapshot": snapshot}))
        trace.writestr("trace.network", "\n".join(events))
        trace.writestr("resources/wrong.pdf", b"%PDF-modified")
        trace.writestr("resources/match.pdf", pdf)
        with pytest.raises(AssertionError):
            _assert_trace_pdf(trace, url, pdf)


def _exit_after_link(root: Path, run: UUID, source: t.Artifact) -> None:
    link = os.link

    def publish(src: str, dst: str, *, dst_dir_fd: int) -> None:
        link(src, dst, dst_dir_fd=dst_dir_fd)
        os._exit(42)

    with patch("os.link", side_effect=publish):
        _copy_pdf(root, run, source)


def test_interrupted_export(tmp_path: Path) -> None:
    run = UUID(int=1)
    pdf = b"%PDF-original"
    original = tmp_path / "source" / "readme.pdf"
    original.parent.mkdir()
    original.write_bytes(pdf)
    source = t.Artifact(
        storage_reference="source/readme.pdf", byte_size=len(pdf), sha256=sha256(pdf).hexdigest()
    )
    target = tmp_path / str(run) / "e2e" / "delivery.pdf"
    fdopen = os.fdopen

    def interrupt(fd: int, mode: str) -> object:
        stream = fdopen(fd, mode)
        if mode.startswith("w"):
            with stream:
                stream.write(pdf[:4])
            raise OSError("interrupted export")
        return stream

    with patch("os.fdopen", side_effect=interrupt), pytest.raises(OSError, match="interrupted"):
        _copy_pdf(tmp_path, run, source)
    assert not list(target.parent.iterdir())
    writer = get_context("spawn").Process(target=_exit_after_link, args=(tmp_path, run, source))
    writer.start()
    writer.join()
    assert writer.exitcode == 42
    assert target.stat().st_nlink == 1
    assert _copy_pdf(tmp_path, run, source) == target
    assert target.read_bytes() == original.read_bytes() == pdf
    assert target.stat().st_mode & 0o777 == 0o600


async def test_conflicting_export(
    run_id: UUID, delivery: SimulatedDeliveryPackage, tmp_path: Path, session: AsyncSession
) -> None:
    when = delivery.qa_at + timedelta(seconds=1)
    await admit_simulated_preflight(
        session, package=delivery, evidence_root=tmp_path, completed_at=when
    )
    await session.commit()
    target = tmp_path / str(run_id) / "e2e" / "delivery.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"wrong")
    with pytest.raises(ValueError, match="invalid fixture PDF file"):
        await SuccessorFactory(UnitOfWork(session)).dispatch_simulated_publication(
            run_id=run_id, package=delivery, evidence_root=tmp_path, preflight_at=when
        )
    assert target.read_bytes() == b"wrong"
    assert await session.scalar(select(t.Asset.id)) is None
    assert not list(target.parent.parent.rglob("fixture-marketplace.json"))


@pytest.mark.parametrize("claimed_qa", [EXECUTED_DEDUPE], indirect=True)
async def test_joined_operator(
    run_id: UUID,
    delivery: SimulatedDeliveryPackage,
    tmp_path: Path,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    migrated_url: str,
) -> None:
    jobs = await exercise_joined_publication(run_id, delivery, tmp_path, session, session_factory)
    async with session_factory() as read:
        version = await read.get_one(t.ListingVersion, delivery.identity.listing_version_id)
        product = await read.get_one(t.Product, version.product_id)
        workflow = await read.get_one(t.WorkflowRun, product.workflow_id)
        assert workflow.shop_id == product.shop_id
        assert (await read.get_one(t.Shop, product.shop_id)).name == f"fixture:{run_id}"
        source = await read.get_one(t.Artifact, delivery.delivery_id)
        assert not Path(source.storage_reference).is_absolute()
        pdf = (tmp_path / source.storage_reference).read_bytes()
        copy = (
            await read.scalars(
                select(t.Artifact)
                .join(t.Asset)
                .where(t.Asset.product_id == product.id, t.Asset.asset_role == "delivery_pdf")
            )
        ).one()
        assert copy.id != source.id and copy.sha256 == source.sha256 == sha256(pdf).hexdigest()
        assert copy.byte_size == source.byte_size == len(pdf)
        path = Path(copy.storage_reference)
        assert path.parent == tmp_path / str(run_id) / "e2e" and path.read_bytes() == pdf
        assert (
            await read.scalars(
                select(t.ArtifactLineage.parent_artifact_id).where(
                    t.ArtifactLineage.artifact_id == copy.id
                )
            )
        ).one() == source.id
        assert (
            await read.scalars(
                select(t.ListingVersionArtifact.artifact_id).where(
                    t.ListingVersionArtifact.listing_version_id == version.id
                )
            )
        ).one() == source.id
        job = await read.get_one(t.Job, copy.producing_job_id)
        assert job.workflow_id == workflow.id and job.object_id == product.id
        assert (await read.get_one(t.AgentRun, copy.producing_agent_run_id)).job_id == job.id
        receipt = (
            await read.scalars(
                select(t.Receipt).where(t.Receipt.idempotency_key == f"ETSY_PUBLISH:{version.id}")
            )
        ).one()
        assert (
            receipt.effect_state == "CONFIRMED"
            and receipt.safe_detail["package_sha256"] == version.package_sha256
        )
        sales = (
            await read.scalars(
                select(t.EvidenceReference.id).where(t.EvidenceReference.owner_id == version.id)
            )
        ).all()
        assert len(set(sales)) == 3
        ids = dict(
            workflow_id=str(workflow.id),
            product_id=str(product.id),
            listing_version_id=str(version.id),
            artifact=str(copy.id),
            job=str(receipt.job_id),
        )
    await asyncio.to_thread(_observe, migrated_url, tmp_path, str(run_id), ids, pdf, jobs)
