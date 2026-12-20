# Reproduce the staging product preview

Run these commands in Bash from the root of a clean checkout that contains the trace
test and preview renderer. Install `uv`, Python 3.12, and the PostgreSQL 16 server
tools. Use a local, unprivileged OS account. The commands start a fresh PostgreSQL 16
cluster on loopback with temporary fixture-only authentication, and store the
exports, MLflow SQLite database, and preview in a new temporary directory.

## Execute the fixture and export the trace

```bash
set -eu
scratch=$(mktemp -d)
pg_bin=${PG_BIN:-$(pg_config --bindir)}
"$pg_bin/postgres" --version | grep -E '^postgres \(PostgreSQL\) 16\.'
export UV_PROJECT_ENVIRONMENT="$scratch/venv"
uv sync --frozen --python 3.12

port=$(uv run --frozen python -c \
  'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
"$pg_bin/initdb" -D "$scratch/pg" -U money_machine --auth=trust
"$pg_bin/pg_ctl" -D "$scratch/pg" -l "$scratch/postgres.log" \
  -o "-h 127.0.0.1 -k '' -p $port" -w start
trap '"$pg_bin/pg_ctl" -D "$scratch/pg" -w stop' EXIT

APP_ENV=test \
MONEY_MACHINE_TEST_ADMIN_DATABASE_URL="postgresql+asyncpg://money_machine@127.0.0.1:$port/postgres" \
MONEY_MACHINE_KEEP_STAGING_TRACE=0 MLFLOW_DISABLE_TELEMETRY=true \
  uv run --frozen --with 'mlflow==3.10.1' python -m pytest -q -s -rs \
  --basetemp "$scratch/pytest" tests/integration/test_staging_product_trace.py

"$pg_bin/pg_ctl" -D "$scratch/pg" -w stop
trap - EXIT

receipt=$(find "$scratch/pytest" -name mlflow-receipt.json -type f -print -quit)
test -n "$receipt"
```

The expected result is one passed test with workflow, run, and trace IDs. The
test compares the workflow and four executed agent outputs with durable SQL
records, retrieves the trace, and verifies both artifact copies byte for byte.
If MLflow is omitted, pytest can skip at the optional import after writing the
two SQL exports. A missing or unreachable PostgreSQL also causes a skip. Require
one pass and the receipt for MLflow evidence.

## Verify and render the paired exports

Use the artifact copies recovered from the successful MLflow run as the source
of the two expected digests. The renderer compares them with the local export
bytes and checks that both files describe the same workflow and product.

```bash
uv run --frozen --with 'mlflow==3.10.1' python - "$receipt" "$scratch/preview/index.html" <<'PY'
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

from mlflow import MlflowClient

receipt, output = map(Path, sys.argv[1:])
run = json.loads(receipt.read_bytes())
client = MlflowClient(tracking_uri=run["tracking_uri"])
command = [sys.executable, "scripts/render_staging_preview.py", "--output", str(output)]
for name in ("product", "workflow"):
    filename = f"{name}.json"
    recovered = Path(client.download_artifacts(run["run_id"], filename))
    command.extend([
        f"--{name}", str(receipt.with_name(filename)),
        f"--{name}-sha256", sha256(recovered.read_bytes()).hexdigest(),
    ])
subprocess.run(command, check=True)
print(output)
PY
```

Open the printed `preview/index.html` path in a browser. The renderer prints
the HTML SHA-256 and requires a new destination for an explicit `--output`.
The same pair and template render the same bytes. Fresh fixture executions
create new workflow and variant IDs, so their HTML digests can differ.

The trace records deterministic simulated agent execution through retrospective
SQL instrumentation. The preview uses a selected projection of the exported
product. This exercise makes no model inference or live provider calls.

For the historical retained pair only, `python scripts/render_staging_preview.py`
uses the original local paths and digests. Use `--output /path/to/new/index.html`
alone to render that same pair into scratch. Its HTML SHA-256 is
`a3a76256bcd7db1ef248876ab87847b9a9d4fa82a915258b3a76df9023cb9862`.
The historical exports are generated evidence and are absent from a clean checkout.
