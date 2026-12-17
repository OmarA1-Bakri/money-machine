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
        -f compose.prod.yaml -f "$scratch/isolation.yaml" "$@"
}

cleanup() {
    result=$?
    trap - 0 HUP INT TERM
    if [ "$result" -ne 0 ]; then
        compose 20s ps --all >&2 || :
        compose 20s logs --no-color --tail=60 postgres migrate api web >&2 || :
    fi
    cleanup_status=0
    compose 60s down --volumes --rmi local || cleanup_status=$?
    rm -f "$scratch/isolation.yaml" "$scratch/failure.yaml"
    rmdir "$scratch"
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

idle=$(compose 15s ps --all --quiet worker scheduler)
[ -z "$idle" ] || fail "A worker or scheduler container started automatically."
worker_status=0
worker_log=$(compose 45s run --rm --no-deps -T worker 2>&1) || worker_status=$?
printf '%s\n' "$worker_log"
[ "$worker_status" -eq 78 ] || fail "Expected worker commissioning refusal (exit 78), got $worker_status."
printf '%s\n' "$worker_log" | grep -Fq 'Commissioning evidence gates FAILED' ||
    fail "The worker did not report a commissioning refusal."
