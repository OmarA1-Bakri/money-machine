"""One leased Etsy attachment job, invoked by the authenticated owner runtime."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from uuid import UUID

from money_machine.application.etsy_attachments import EtsyAttachmentRuntime


def main(argv: list[str] | None = None, *, runtime: EtsyAttachmentRuntime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-id", type=UUID, required=True)
    parser.add_argument("--lease-owner", required=True)
    argv = sys.argv[1:] if argv is None else argv
    if argv in (["--help"], ["-h"]):
        parser.parse_args(argv)
    if runtime is None:
        print("authenticated_etsy_runtime_required", file=sys.stderr)
        return 78
    args = parser.parse_args(argv)
    try:
        receipts = asyncio.run(runtime.attach(args.job_id, args.lease_owner))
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
