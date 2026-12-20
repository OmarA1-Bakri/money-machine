"""Attach files to one leased Etsy draft under a current owner-signed grant."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from money_machine.application.etsy_attachment_authorization import SignedEtsyAttachmentGrantReader
from money_machine.application.etsy_attachments import EtsyAttachmentRuntime
from money_machine.config.runtime import load_runtime_settings
from money_machine.config.settings import RuntimeEnvironment
from money_machine.integrations.etsy.api_adapter import AttachmentReceipt
from money_machine.persistence.database import create_engine, create_session_factory


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError("missing Etsy attachment configuration")
    return value


async def _attach_configured(job_id: UUID, lease_owner: str) -> tuple[AttachmentReceipt, ...]:
    settings = load_runtime_settings()
    if settings.environment is not RuntimeEnvironment.PRODUCTION:
        raise PermissionError("Etsy attachment CLI requires production settings")
    directory = Path(_required("MONEY_MACHINE_ETSY_GRANT_DIRECTORY"))
    public_key = _required("MONEY_MACHINE_ETSY_OWNER_PUBLIC_KEY")
    if not directory.is_absolute() or not re.fullmatch(r"[0-9a-fA-F]{64}", public_key):
        raise PermissionError("invalid Etsy grant configuration")
    reader = SignedEtsyAttachmentGrantReader(
        directory, Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
    )
    grant = reader.current(job_id)
    keystring = _required("MONEY_MACHINE_ETSY_KEYSTRING")
    shared_secret = _required("MONEY_MACHINE_ETSY_SHARED_SECRET")
    access_token = _required("MONEY_MACHINE_ETSY_ACCESS_TOKEN")
    engine = create_engine(settings.database)
    try:
        runtime = EtsyAttachmentRuntime(
            factory=create_session_factory(engine),
            target=grant.target,
            artifact_root=Path(settings.storage.artifact_root).absolute(),
            keystring=keystring,
            shared_secret=shared_secret,
            access_token=access_token,
            authorize=reader.authorizer(grant),
            mode="draft",
        )
        return await runtime.attach(job_id, lease_owner)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None, *, runtime: EtsyAttachmentRuntime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode", choices=["draft"], help="enable the configured draft-only runtime"
    )
    parser.add_argument("--job-id", type=UUID)
    parser.add_argument("--lease-owner")
    args = parser.parse_args(argv)
    if runtime is None and args.mode is None:
        print("authenticated_etsy_runtime_required", file=sys.stderr)
        return 78
    if args.job_id is None or not args.lease_owner:
        parser.error("--job-id and --lease-owner are required")
    try:
        attach = _attach_configured if runtime is None else runtime.attach
        receipts = asyncio.run(attach(args.job_id, args.lease_owner))
    except Exception:
        # Provider errors, credentials and local storage references are private.
        print("etsy_attachments_refused_or_unreconciled", file=sys.stderr)
        return 78
    print(
        json.dumps(
            {
                "job_id": str(args.job_id),
                "listing_file_ids": [receipt.file.listing_file_id for receipt in receipts],
                "manifest_sha256": receipts[0].manifest_sha256,
                "provider_bytes_verified": False,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
