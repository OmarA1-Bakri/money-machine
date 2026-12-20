"""Prepare or claim one owner-signed Etsy attachment job without contacting Etsy."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from money_machine.application.etsy_attachment_authorization import SignedEtsyAttachmentGrantReader
from money_machine.application.etsy_attachment_job import EtsyAttachmentJobs
from money_machine.config.runtime import load_runtime_settings
from money_machine.config.settings import RuntimeEnvironment
from money_machine.persistence.database import create_engine, create_session_factory
from money_machine.persistence.tables import Job


async def _configured(job_id: UUID, owner: str | None) -> Job:
    settings = load_runtime_settings()
    if settings.environment is not RuntimeEnvironment.PRODUCTION:
        raise PermissionError("production_settings_required")
    directory = Path(os.environ["MONEY_MACHINE_ETSY_GRANT_DIRECTORY"].strip())
    key = os.environ["MONEY_MACHINE_ETSY_OWNER_PUBLIC_KEY"].strip()
    if not directory.is_absolute() or not re.fullmatch(r"[0-9a-fA-F]{64}", key):
        raise PermissionError("invalid_grant_configuration")
    reader = SignedEtsyAttachmentGrantReader(
        directory, Ed25519PublicKey.from_public_bytes(bytes.fromhex(key))
    )
    engine = create_engine(settings.database)
    try:
        jobs = EtsyAttachmentJobs(
            create_session_factory(engine), reader, Path(settings.storage.artifact_root).absolute()
        )
        if owner is None:
            return await jobs.prepare(job_id)
        return await jobs.claim(
            job_id, owner, duration=timedelta(seconds=settings.worker.lease_seconds)
        )
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("prepare", "claim"))
    parser.add_argument("--mode", choices=("draft",), required=True)
    parser.add_argument("--job-id", type=UUID, required=True)
    parser.add_argument("--lease-owner")
    args = parser.parse_args(argv)
    if (args.action == "claim") != (args.lease_owner is not None):
        parser.error("--lease-owner is required only for claim")
    try:
        job = asyncio.run(_configured(args.job_id, args.lease_owner))
    except Exception:
        print("etsy_attachment_job_refused", file=sys.stderr)
        return 78
    print(
        json.dumps(
            {
                "job_id": str(job.id),
                "status": job.status,
                "attempt": job.attempt,
                "lease_expires_at": job.lease_expires_at.isoformat()
                if job.lease_expires_at
                else None,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
