from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from money_machine.application.etsy_attachments import EtsyAttachmentRuntime
from money_machine.application.real_draft_authority import DraftRunRefused
from money_machine.cli.etsy_attachments import main
from money_machine.integrations.etsy.api_adapter import DraftTarget, ShopIdentity
from money_machine.integrations.etsy.draft_client import DraftSpec


def test_cli_requires_in_process_authenticated_runtime(capsys: pytest.CaptureFixture[str]):
    assert main([]) == 78
    assert capsys.readouterr().err == "authenticated_etsy_runtime_required\n"


async def test_runtime_requires_draft_mode_and_an_authenticated_grant_reader(
    tmp_path: Path,
) -> None:
    target = DraftTarget(
        ShopIdentity(10, 5, "QuietlyBuiltStudio"),
        DraftSpec(UUID(int=1), 1, 10, "Guide", "Copy", "4", 999, "i_did", "2020_2026", 9),
        20,
        UUID(int=2),
    )
    runtime = EtsyAttachmentRuntime(
        async_sessionmaker(), target, tmp_path, "synthetic", "fixture", "5.synthetic"
    )
    for mode in ("simulation", "draft", "live"):
        with pytest.raises(DraftRunRefused, match="authenticated_etsy_draft_runtime_required"):
            await replace(runtime, mode=mode).attach(UUID(int=3), "fixture")
