#!/bin/sh
set -eu
# pandacode-preview: http://127.0.0.1:3000
cd "$(dirname "$0")"
export COREPACK_ENABLE_NETWORK=0 NEXT_TELEMETRY_DISABLED=1
exec pnpm --filter @money-machine/web dev --hostname 127.0.0.1 --port 3000
