# Run one authorized A05 inference job

The launcher takes the UUID of an existing, ready A05 `ProductStrategyJob` in the canonical production database. It uses the ordinary worker's commissioning gates, lease, spend reservation and settlement. The job must carry the live inference contract and the exact signed input. Use a project-restricted OpenAI credential issued for the authorized project.

## Install authority for the specific job

Provision these values through protected deployment configuration under the operator's control.

| Setting | Value |
| --- | --- |
| `APP_ENV` | `production` |
| `MONEY_MACHINE_DATABASE_URL` | Canonical production database DSN, with credentials provisioned through the usual secret source |
| `MONEY_MACHINE_A05_GRANT_DIRECTORY` | Absolute, canonical path to the owner service's grant directory outside the checkout |
| `MONEY_MACHINE_A05_OWNER_PUBLIC_KEY` | Independently pinned 32-byte Ed25519 public key encoded as hex |
| `MONEY_MACHINE_A05_OPENAI_PROJECT` | Exact authorized `proj_…` project |
| `MONEY_MACHINE_A05_OPENAI_MODEL` | Exact authorized model ID |
| `MONEY_MACHINE_A05_OPENAI_API_KEY` | Project-restricted credential from secret storage |
| `MONEY_MACHINE_A05_MLFLOW_EXPERIMENT_ID` | ID of the pre-created, active experiment |
| `MLFLOW_TRACKING_URI` | `sqlite:////absolute/private/path/tracking.sqlite3` |
| `MLFLOW_DISABLE_TELEMETRY` | `true` |
| `MLFLOW_ENABLE_OTLP_EXPORTER`, `MLFLOW_ENABLE_ASYNC_TRACE_LOGGING` | `false` |

Give the authenticated owner authority service sole write access to the directory and its replaceable path components. On the production Linux host, mount the directory read-only for the worker, with a worker identity that cannot modify it or restore withdrawn grants. Mount the directory as a unit so atomic replacements and revocations are visible. The launcher checks the mount on each read. Provision the public key independently of that mount. Keep the signing key with the owner service.

The owner service installs `active-grant.json` by atomic replacement after authenticating the owner and recording their scope. The JSON object contains `payload` and `signature` as standard Base64 strings. `payload` encodes the UTF-8 JSON of the `InferenceGrant` contract, including exact job, workflow, shop, project, model, mode, input and prompt SHA-256, UTC window, budget and conservative token and rate ceilings. `signature` encodes the Ed25519 signature over the bytes `money-machine:a05:inference-grant:v1` followed by one NUL byte and the decoded payload bytes. Revoke the grant by removing `active-grant.json` through the owner service. The worker reopens it at every authority check, including immediately before the provider call. An already submitted call cannot be withdrawn this way.

Place the persistent MLflow SQLite database in a directory with permissions `0700` and the experiment's `file:///` artifact directory under the same private directory. Keep the tracing volume private and persistent across worker invocations. The launcher opens the configured experiment through the local SDK. The worker writes and reads back the sanitized trace during execution.

## Invoke the worker

```sh
python -m money_machine.cli.inference JOB_UUID
```

Confirm successful settlement in the canonical database after exit `0`. Exit `78` means grant, configuration, trace preflight or worker commissioning was refused. Exit `1` means the worker could not complete the job, including a job that was ineligible or a grant revoked after preflight. Consult the original durable job, run, reservation and provider-effect records before taking any action on a failed or interrupted run. Hold an `UNKNOWN` effect for reconciliation under its original identity.

## Recover a confirmed result locally

If tracing fails, the job is blocked and its original run retains the validated strategy. After process loss, let the scheduler reclaim the expired lease into `UNCERTAIN_EXTERNAL_EFFECT`. Use the same database and private MLflow experiment with the original job and agent run UUIDs.

```sh
python -m money_machine.cli.inference_recovery JOB_UUID RUN_UUID
```

This command needs no inference credential or grant. It checks the original reservation, confirmation, run and saved output, then verifies the sanitized trace through the local SDK. If the process died before export, recovery creates a local trace from the saved draft and usage. Exit `0` means the original run, job, product and specification settled together. Exit `1` includes duplicates, lock contention and missing or inconsistent evidence. Inspect the original records before retrying local recovery. Keep ambiguous attempts and historical confirmations without a saved draft on hold. Never use generic effect reconciliation or submit a replacement call.
