#!/bin/sh
set -eu

if [ "${GITHUB_ACTIONS:-}" != true ] ||
    [ "${MM_CI_RUNNER_ENVIRONMENT:-}" != github-hosted ] ||
    [ "$(uname -s)" != Linux ]; then
    echo "Container startup rehearsal requires GitHub-hosted Linux." >&2
    exit 78
fi

cd "$(dirname "$0")/.."
scratch=$(mktemp -d "${RUNNER_TEMP:-/tmp}/mm-startup.XXXXXXXX")
suffix=${scratch##*.}
COMPOSE_PROJECT_NAME="mm-startup-$(printf '%s' "$suffix" | tr '[:upper:]' '[:lower:]')"
COMPOSE_PROFILES=
POSTGRES_DB=money_machine_ci
POSTGRES_USER=money_machine_ci
POSTGRES_PASSWORD=ci-validation-only
export COMPOSE_PROJECT_NAME COMPOSE_PROFILES POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD
export MONEY_MACHINE_A05_GRANT_DIRECTORY="$scratch/a05-grants"
export MONEY_MACHINE_A05_MLFLOW_DIRECTORY="$scratch/a05-mlflow"
export MONEY_MACHINE_A05_OWNER_PUBLIC_KEY=ci-validation-only
export MONEY_MACHINE_A05_OPENAI_PROJECT=ci-validation-only
export MONEY_MACHINE_A05_OPENAI_MODEL=ci-validation-only
export MONEY_MACHINE_A05_OPENAI_API_KEY=ci-validation-only
export MONEY_MACHINE_A05_MLFLOW_EXPERIMENT_ID=0
unset DOCKER_HOST DOCKER_CONTEXT

docker_ci() {
    duration=$1
    shift
    timeout --kill-after=10s "$duration" docker --host unix:///var/run/docker.sock "$@"
}

compose() {
    limit=$1
    shift
    docker_ci "$limit" compose --env-file /dev/null --project-name "$COMPOSE_PROJECT_NAME" \
        --profile a05-inference -f compose.prod.yaml -f compose.inference.yaml \
        -f "$scratch/isolation.yaml" "$@"
}

cleanup() {
    result=$?
    trap - 0 HUP INT TERM
    if [ "$result" -ne 0 ]; then
        compose 20s ps --all >&2 || :
        compose 20s logs --no-color --tail=60 postgres migrate api web >&2 || :
    fi
    cleanup_status=0
    project_filter="label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
    # A timed-out Compose client can leave a one-off holding a network and volume.
    for service in worker a05-inference; do
        containers=$(docker_ci 15s ps --all --quiet --filter "$project_filter" \
            --filter "label=com.docker.compose.service=$service") || cleanup_status=$?
        for container in $containers; do
            docker_ci 15s rm --force "$container" || cleanup_status=$?
        done
    done
    compose 60s down --volumes --remove-orphans --rmi local || cleanup_status=$?
    for resource in container network volume; do
        set -- ls --filter "$project_filter" --quiet
        if [ "$resource" = container ]; then
            set -- "$@" --all
        fi
        remaining=$(docker_ci 15s "$resource" "$@") || cleanup_status=$?
        if [ -n "$remaining" ]; then
            printf 'Rehearsal %ss remain:\n%s\n' "$resource" "$remaining" >&2
            cleanup_status=1
        fi
    done
    rm -f "$scratch/isolation.yaml" "$scratch/failure.yaml" || cleanup_status=$?
    for directory in "$MONEY_MACHINE_A05_GRANT_DIRECTORY" "$MONEY_MACHINE_A05_MLFLOW_DIRECTORY"; do
        rm -f "$directory/rehearsal-marker" || cleanup_status=$?
    done
    for directory in "$scratch/empty-agent-prompts" \
        "$MONEY_MACHINE_A05_GRANT_DIRECTORY" "$MONEY_MACHINE_A05_MLFLOW_DIRECTORY"; do
        if [ -d "$directory" ]; then
            rmdir "$directory" || cleanup_status=$?
        fi
    done
    rmdir "$scratch" || cleanup_status=$?
    if [ "$cleanup_status" -eq 0 ]; then
        echo "Verified rehearsal cleanup of containers, networks, and volumes."
    else
        echo "Rehearsal cleanup failed (exit $cleanup_status)." >&2
    fi
    if [ "$result" -eq 0 ]; then
        result=$cleanup_status
    fi
    exit "$result"
}
trap cleanup 0
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

fail() {
    echo "$*" >&2
    exit 1
}

cat >"$scratch/isolation.yaml" <<'YAML'
networks:
  backend:
    internal: true
  ingress:
    internal: true
YAML
cat >"$scratch/failure.yaml" <<'YAML'
services:
  migrate:
    environment:
      DATABASE_URL: postgresql+asyncpg://money_machine_ci@postgres:5432/ci_missing_database
YAML

mkdir -m 755 "$MONEY_MACHINE_A05_GRANT_DIRECTORY"
mkdir -m 700 "$MONEY_MACHINE_A05_MLFLOW_DIRECTORY"
printf '%s\n' ci-grant-mount >"$MONEY_MACHINE_A05_GRANT_DIRECTORY/rehearsal-marker"

compose 12m build api web
failure=0
compose 180s -f "$scratch/failure.yaml" up --no-build --wait --wait-timeout 150 web || failure=$?
[ "$failure" -eq 1 ] || fail "Expected failed startup (exit 1), got $failure."
migration=$(compose 15s ps --all --quiet migrate)
[ -n "$migration" ] || fail "The failed startup did not create a migration container."
[ "$(docker_ci 15s inspect --format '{{.State.Status}} {{.State.ExitCode}}' "$migration")" = 'exited 1' ] ||
    fail "The migration container did not exit 1."
migration_log=$(compose 15s logs --no-color migrate)
printf '%s\n' "$migration_log" | grep -F 'InvalidCatalogNameError: database "ci_missing_database" does not exist' ||
    fail "Alembic did not fail on the deliberately missing database."
for service in api web; do
    container=$(compose 15s ps --all --quiet "$service")
    if [ -n "$container" ]; then
        [ "$(docker_ci 15s inspect --format '{{.State.Status}}' "$container")" = created ] ||
            fail "$service started despite the failed migration."
    fi
done
echo "Alembic failure blocked API and console startup."

compose 30s rm --force migrate
compose 210s up --no-build --wait --wait-timeout 180 web
migration=$(compose 15s ps --all --quiet migrate)
[ "$(docker_ci 15s inspect --format '{{.State.Status}} {{.State.ExitCode}}' "$migration")" = 'exited 0' ] ||
    fail "The repaired migration did not exit 0."
for service in api web; do
    container=$(compose 15s ps --quiet "$service")
    [ "$(docker_ci 15s inspect --format '{{.State.Health.Status}}' "$container")" = healthy ] ||
        fail "$service did not become healthy."
done
echo "Alembic succeeded, API readiness passed against Postgres, and the console is healthy."

idle=$(compose 15s ps --all --quiet worker scheduler a05-inference)
[ -z "$idle" ] || fail "A worker, scheduler, or A05 inference container started automatically."

connected_marker='Database connectivity verified; starting worker loop'
commissioned="$COMPOSE_PROJECT_NAME-commissioned"
compose 30s run --detach --name "$commissioned" --no-deps -T worker
attempt=1
while :; do
    worker_log=$(docker_ci 3s logs "$commissioned" 2>&1)
    worker_state=$(docker_ci 3s inspect --format '{{.State.Status}}' "$commissioned")
    if [ "$worker_state" = exited ] || [ "$worker_state" = dead ]; then
        printf '%s\n' "$worker_log"
        fail "The commissioned worker exited before completing the startup probe."
    fi
    if [ "$worker_state" = running ] && printf '%s\n' "$worker_log" | grep -Fq "$connected_marker"; then
        printf '%s\n' "$worker_log"
        break
    fi
    if [ "$attempt" -ge 30 ]; then
        printf '%s\n' "$worker_log"
        fail "The commissioned worker did not emit the database connectivity marker."
    fi
    attempt=$((attempt + 1))
    sleep 1
done
docker_ci 15s rm --force "$commissioned"

mkdir "$scratch/empty-agent-prompts"
refusing="$COMPOSE_PROJECT_NAME-missing-evidence"
compose 30s run --detach --name "$refusing" --no-deps -T \
    --volume "$scratch/empty-agent-prompts:/app/prompts/agents:ro" worker
wait_status=0
worker_status=$(docker_ci 30s wait "$refusing") || wait_status=$?
worker_log=$(docker_ci 10s logs "$refusing" 2>&1)
printf '%s\n' "$worker_log"
[ "$wait_status" -eq 0 ] || exit "$wait_status"
[ "$worker_status" = 78 ] || fail "Expected worker commissioning refusal (exit 78), got $worker_status."
printf '%s\n' "$worker_log" | grep -Fq 'file not found at prompts/agents/' ||
    fail "The worker did not identify missing prompt evidence."
printf '%s\n' "$worker_log" | grep -Fq 'Commissioning evidence gates FAILED' ||
    fail "The worker did not report a commissioning refusal."
if printf '%s\n' "$worker_log" | grep -Fq "$connected_marker"; then
    fail "Refusing worker reached the database."
fi

# Help exits in argument parsing before settings, jobs, or providers are opened.
compose 45s run --rm --name "$COMPOSE_PROJECT_NAME-inference-help" --no-deps -T \
    a05-inference --help || {
    status=$?
    echo "A05 inference help probe failed (exit $status)." >&2
    exit "$status"
}

# Check the mounts in the same service as its configured user, with no application startup.
compose 30s run --rm --name "$COMPOSE_PROJECT_NAME-inference-mounts" --no-deps -T \
    --entrypoint python a05-inference - <<'PYTHON' || {
import os
from pathlib import Path

grant = Path("/run/money-machine/a05-grants")
mlflow = Path("/var/lib/money-machine/a05-mlflow")
if (grant / "rehearsal-marker").read_text() != "ci-grant-mount\n":
    raise SystemExit("A05 grant marker is unreadable or incorrect")
if not os.statvfs(grant).f_flag & os.ST_RDONLY:
    raise SystemExit("A05 grant mount is writable")
(mlflow / "rehearsal-marker").write_text("ci-mlflow-mount\n")
PYTHON
    status=$?
    echo "A05 inference mount probe failed (exit $status)." >&2
    exit "$status"
}
[ -f "$MONEY_MACHINE_A05_MLFLOW_DIRECTORY/rehearsal-marker" ] &&
    [ "$(cat "$MONEY_MACHINE_A05_MLFLOW_DIRECTORY/rehearsal-marker")" = ci-mlflow-mount ] ||
    fail "A05 MLflow mount marker did not persist on the host."
echo "A05 inference help, read-only grant mount, and persistent MLflow mount passed."
