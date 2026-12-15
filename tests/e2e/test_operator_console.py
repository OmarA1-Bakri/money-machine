"""Live browser acceptance for the seven request-time operator collections.

Run against the integrated fixture stack; no test-only dataset supplies the UI.
The fresh-workflow proof also rereads the isolated database directly, so a rendered
record cannot stand in for a missing product build, QA verdict or artifact.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest
from playwright.sync_api import Page, expect, sync_playwright

ROUTES = [
    ("/", "now"),
    ("/pipeline", "pipeline"),
    ("/shop", "shop"),
    ("/blocked", "blocked"),
    ("/decisions", "decisions"),
    ("/incidents", "incidents"),
    ("/settings", "settings"),
]
EXECUTION_KIND = "deterministic_fixture_library"
DEFAULT_RUN_ID = "20261020T211445Z"


@dataclass(frozen=True)
class OperatorStack:
    """The isolated integration stack and the one workflow it proved."""

    web_url: str
    api_url: str
    run_id: str
    ids: dict[str, str]
    database_url: str | None
    external: bool


@dataclass(frozen=True)
class FixtureReread:
    """The persisted proof read back through a connection owned by the test."""

    shop_id: str
    workflow_id: str
    product_id: str
    listing_version_id: str
    build_id: str
    qa_id: str
    qa_outcome: str
    artifact_ids: tuple[str, ...]
    execution_kinds: tuple[str, ...]


def _assert_port_free(port: int) -> None:
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as error:
            raise RuntimeError(f"Assigned console test port {port} is occupied") from error


async def _database_action(admin: str, name: str, *, drop: bool = False) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(admin, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            command = (
                f'DROP DATABASE "{name}" WITH (FORCE)' if drop else f'CREATE DATABASE "{name}"'
            )
            await connection.execute(text(command))
    finally:
        await engine.dispose()


async def _reread_fixture_workflow(database_url: str, ids: dict[str, str]) -> FixtureReread:
    """Read the same run through a new connection independent of API and fixture state."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from money_machine.persistence import tables as t

    engine = create_async_engine(database_url)
    try:
        async with AsyncSession(engine) as session:
            shop = (
                await session.execute(
                    select(t.Shop).where(t.Shop.name == "fixture:" + ids["run_id"])
                )
            ).scalar_one()
            workflow = (
                await session.execute(
                    select(t.WorkflowRun).where(t.WorkflowRun.id == uuid.UUID(ids["workflow_id"]))
                )
            ).scalar_one()
            product = (
                await session.execute(
                    select(t.Product).where(t.Product.id == uuid.UUID(ids["product_id"]))
                )
            ).scalar_one()
            assert workflow.shop_id == shop.id
            assert workflow.completed_at is not None
            assert product.shop_id == shop.id
            assert product.workflow_id == workflow.id

            build = (
                await session.execute(
                    select(t.NotionBuild).where(
                        t.NotionBuild.product_id == product.id,
                        t.NotionBuild.build_kind == "PRIMARY",
                    )
                )
            ).scalar_one()
            build_job = (
                await session.execute(select(t.Job).where(t.Job.id == build.job_id))
            ).scalar_one()
            qa = (
                await session.execute(select(t.QaResult).where(t.QaResult.build_id == build.id))
            ).scalar_one()
            assert build.completed_at is not None
            assert build_job.status == "SUCCEEDED"
            assert qa.outcome == "PASS"
            assert qa.checks
            assert all(check["passed"] is True for check in qa.checks)
            assert qa.completed_at is not None

            version = (
                await session.execute(
                    select(t.ListingVersion).where(
                        t.ListingVersion.id == uuid.UUID(ids["listing_version_id"])
                    )
                )
            ).scalar_one()
            assert version.product_id == product.id
            assert version.qa_result_id == qa.id
            assert len(version.package_sha256) == 64

            artifacts = (
                await session.execute(
                    select(t.Artifact, t.ListingVersionArtifact)
                    .join(
                        t.ListingVersionArtifact,
                        t.ListingVersionArtifact.artifact_id == t.Artifact.id,
                    )
                    .where(t.ListingVersionArtifact.listing_version_id == version.id)
                )
            ).all()
            assert len(artifacts) == 13
            roles = sorted(membership.role for _artifact, membership in artifacts)
            assert roles == sorted(
                ["listing_image"] * 10 + ["listing_video", "delivery_pdf", "free_gift_pdf"]
            )
            for artifact, _membership in artifacts:
                assert len(artifact.sha256) == 64
                assert artifact.byte_size > 0
                assert Path(artifact.storage_reference).is_file()

            runs = (
                await session.execute(
                    select(t.AgentRun.output, t.Job.job_type)
                    .join(t.Job, t.AgentRun.job_id == t.Job.id)
                    .where(t.Job.workflow_id == workflow.id)
                )
            ).all()
            assert runs
            assert "ProductBuildJob" in {job_type for _output, job_type in runs}
            assert all(output.get("execution_kind") == EXECUTION_KIND for output, _job_type in runs)
            assert all(output.get("prompt_used") is False for output, _job_type in runs)
            execution_kinds = tuple(
                sorted({str(output.get("execution_kind")) for output, _job_type in runs})
            )

            return FixtureReread(
                shop_id=str(shop.id),
                workflow_id=str(workflow.id),
                product_id=str(product.id),
                listing_version_id=str(version.id),
                build_id=str(build.id),
                qa_id=str(qa.id),
                qa_outcome=qa.outcome,
                artifact_ids=tuple(sorted(str(artifact.id) for artifact, _membership in artifacts)),
                execution_kinds=execution_kinds,
            )
    finally:
        await engine.dispose()


def _wait_for(url: str, process: subprocess.Popen[bytes], log: Path) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Console test service exited: {log.read_text()}")
        try:
            response = httpx.get(url, timeout=httpx.Timeout(240, connect=2), trust_env=False)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            time.sleep(0.2)
            continue
        except httpx.TransportError as error:
            raise RuntimeError(f"Console test request failed: {log.read_text()}") from error
        if response.status_code == 200:
            return
        raise RuntimeError(f"Console test returned HTTP {response.status_code}: {log.read_text()}")
    raise RuntimeError(f"Console test service did not become ready: {log.read_text()}")


@pytest.fixture(scope="module")
def operator_stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[OperatorStack]:
    """External mode preserves baseline RED; default mode owns an isolated real stack."""
    external_web = os.environ.get("MONEY_MACHINE_WEB_URL")
    api_url = os.environ.get("API_BASE_URL", "http://127.0.0.1:8100")
    if external_web:
        yield OperatorStack(
            web_url=external_web,
            api_url=api_url,
            run_id=os.environ.get("MONEY_MACHINE_RUN_ID", DEFAULT_RUN_ID),
            ids={},
            database_url=None,
            external=True,
        )
        return

    _assert_port_free(8100)
    _assert_port_free(3100)
    admin = os.environ.get("MONEY_MACHINE_TEST_ADMIN_DATABASE_URL")
    if not admin:
        raise RuntimeError(
            "Self-contained console E2E requires the explicit test admin database URL"
        )
    run_id = os.environ.get("MONEY_MACHINE_RUN_ID") or "console-" + uuid.uuid4().hex[:16]
    root = Path(__file__).resolve().parents[2]
    output = tmp_path_factory.mktemp("operator-console")
    name = "mm_console_" + uuid.uuid4().hex[:16]
    database_url = admin.rsplit("/", 1)[0] + "/" + name
    environment = {
        **os.environ,
        "APP_ENV": "test",
        "MONEY_MACHINE_DATABASE_URL": database_url,
        "MONEY_MACHINE_RUN_ID": run_id,
        "MONEY_MACHINE_EVIDENCE_ROOT": str(output),
        "API_BASE_URL": "http://127.0.0.1:8100",
        "NEXT_TELEMETRY_DISABLED": "1",
    }
    asyncio.run(_database_action(admin, name))
    try:
        migrated = subprocess.run(
            ["uv", "run", "--frozen", "alembic", "upgrade", "head"],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert migrated.returncode == 0, migrated.stdout + migrated.stderr
        seeded = subprocess.run(
            ["bash", "scripts/e2e.sh", "--fixture"],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert seeded.returncode == 0, seeded.stdout + seeded.stderr
        ids: dict[str, str] = json.loads(seeded.stdout)
        assert ids["run_id"] == run_id
        with serve_operator_stack(database_url, run_id, output, ids) as stack:
            yield stack
    finally:
        asyncio.run(_database_action(admin, name, drop=True))


@contextmanager
def serve_operator_stack(
    database_url: str, run_id: str, output: Path, ids: dict[str, str]
) -> Generator[OperatorStack]:
    """Serve an already committed run without migrating or seeding a second database."""
    _assert_port_free(8100)
    _assert_port_free(3100)
    root = Path(__file__).resolve().parents[2]
    web = output / "web"
    shutil.copytree(
        root / "apps/web",
        web,
        ignore=shutil.ignore_patterns("node_modules", ".next", "*.tsbuildinfo", ".env*"),
    )
    (web / "node_modules").symlink_to(root / "apps/web/node_modules", target_is_directory=True)
    environment = {
        **os.environ,
        "APP_ENV": "test",
        "MONEY_MACHINE_DATABASE_URL": database_url,
        "MONEY_MACHINE_RUN_ID": run_id,
        "MONEY_MACHINE_EVIDENCE_ROOT": str(output),
        "API_BASE_URL": "http://127.0.0.1:8100",
        "NEXT_TELEMETRY_DISABLED": "1",
    }
    processes: list[subprocess.Popen[bytes]] = []
    try:
        for command, filename, url in [
            (
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "money_machine.api.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8100",
                ],
                "api.log",
                f"http://127.0.0.1:8100/operator/now?{urlencode({'run_id': run_id})}",
            ),
            (
                [
                    "node",
                    "node_modules/next/dist/bin/next",
                    "dev",
                    "--webpack",
                    "--hostname",
                    "127.0.0.1",
                    "--port",
                    "3100",
                ],
                "web.log",
                "http://127.0.0.1:3100",
            ),
        ]:
            log = output / filename
            with log.open("wb") as stream:
                process = subprocess.Popen(
                    command,
                    cwd=web if filename == "web.log" else root,
                    env=environment,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            processes.append(process)
            _wait_for(url, process, log)
        yield OperatorStack(
            web_url="http://127.0.0.1:3100",
            api_url="http://127.0.0.1:8100",
            run_id=run_id,
            ids=ids,
            database_url=database_url,
            external=False,
        )
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)


@contextmanager
def browser_page() -> Generator[Page]:
    with sync_playwright() as playwright:
        executable = os.environ.get("MONEY_MACHINE_BROWSER_EXECUTABLE")
        browser = playwright.chromium.launch(
            executable_path=executable,
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            yield browser.new_page(viewport={"width": 1280, "height": 800})
        finally:
            browser.close()


@pytest.fixture
def operator_page() -> Iterator[Page]:
    with browser_page() as page:
        yield page


@pytest.mark.parametrize(("route", "view"), ROUTES)
def test_all_routes_show_run_records(
    operator_page: Page, operator_stack: OperatorStack, route: str, view: str
) -> None:
    web_url = operator_stack.web_url
    api_url = operator_stack.api_url
    run_id = operator_stack.run_id
    query = urlencode({"run_id": run_id})
    operator_page.goto(f"{web_url}{route}?{query}", wait_until="commit")
    main_locator = operator_page.locator("main")
    expect(main_locator).to_contain_text(run_id, timeout=30_000)
    main = main_locator.inner_text()
    response = httpx.get(f"{api_url}/operator/{view}?{query}")
    assert response.status_code == 200
    envelope = response.json()
    assert envelope["run_id"] == run_id
    assert envelope["items"], f"{view} must contain persisted fixture rows"
    for item in envelope["items"]:
        assert item["label"] in main
        assert item["state"] in main
        assert item["id"] in main
        if view in {"now", "pipeline", "shop"} and item["product_id"]:
            assert item["product_id"] in main
        if view == "shop" and item["listing_version_id"]:
            assert item["listing_version_id"] in main
    for link in operator_page.locator("nav a").all():
        assert f"run_id={run_id}" in (link.get_attribute("href") or "")


def test_fresh_fixture_workflow_is_proven_by_browser_api_and_database(
    operator_stack: OperatorStack,
    record_property: Callable[[str, object], None],
) -> None:
    """Bind one fresh fixture run to the rendered record, API and persisted product proof."""
    if operator_stack.external:
        pytest.skip("Fresh fixture proof requires the self-contained isolated stack")
    database_url = operator_stack.database_url
    assert database_url is not None
    run_id = operator_stack.run_id
    product_id = operator_stack.ids["product_id"]
    listing_version_id = operator_stack.ids["listing_version_id"]
    query = urlencode({"run_id": run_id})

    with browser_page() as page:
        page.goto(f"{operator_stack.web_url}/?{query}", wait_until="commit")
        expect(page.locator("main")).to_contain_text(run_id, timeout=30_000)
        now_card = page.locator(f'article.record-card[data-record-id="{product_id}"]')
        assert now_card.count() == 1
        assert product_id in now_card.inner_text()
        assert listing_version_id in now_card.inner_text()

        now_response = httpx.get(
            f"{operator_stack.api_url}/operator/now",
            params={"run_id": run_id},
            timeout=10,
        )
        assert now_response.status_code == 200
        now_envelope = now_response.json()
        assert now_envelope["run_id"] == run_id
        assert now_envelope["execution_mode"] == "fixture"
        now_items = [item for item in now_envelope["items"] if item["id"] == product_id]
        assert len(now_items) == 1
        assert now_items[0]["product_id"] == product_id
        assert now_items[0]["listing_version_id"] == listing_version_id

        page.goto(f"{operator_stack.web_url}/shop?{query}", wait_until="commit")
        expect(page.locator("main")).to_contain_text(run_id, timeout=30_000)
        shop_card = page.locator(f'article.record-card[data-record-id="{listing_version_id}"]')
        assert shop_card.count() == 1
        assert product_id in shop_card.inner_text()
        assert listing_version_id in shop_card.inner_text()

    shop_response = httpx.get(
        f"{operator_stack.api_url}/operator/shop",
        params={"run_id": run_id},
        timeout=10,
    )
    assert shop_response.status_code == 200
    shop_envelope = shop_response.json()
    assert shop_envelope["run_id"] == run_id
    shop_items = [item for item in shop_envelope["items"] if item["id"] == listing_version_id]
    assert len(shop_items) == 1
    assert shop_items[0]["product_id"] == product_id

    proof = asyncio.run(_reread_fixture_workflow(database_url, operator_stack.ids))
    assert proof.shop_id == operator_stack.ids["shop_id"]
    assert proof.workflow_id == operator_stack.ids["workflow_id"]
    assert proof.product_id == product_id
    assert proof.listing_version_id == listing_version_id
    assert proof.qa_outcome == "PASS"
    assert len(proof.artifact_ids) == 13
    assert proof.execution_kinds == (EXECUTION_KIND,)

    record_property("operator_console_run_id", run_id)
    record_property("operator_console_product_id", product_id)
    record_property("operator_console_listing_version_id", listing_version_id)
    record_property("operator_console_workflow_id", proof.workflow_id)
    record_property("operator_console_shop_id", proof.shop_id)
    record_property("operator_console_build_id", proof.build_id)
    record_property("operator_console_qa_id", proof.qa_id)
    record_property("operator_console_qa_outcome", proof.qa_outcome)
    record_property("operator_console_artifact_count", len(proof.artifact_ids))
    record_property("operator_console_execution_kind", EXECUTION_KIND)
