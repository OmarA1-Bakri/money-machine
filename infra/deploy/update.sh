#!/bin/sh
set -eu

refuse() {
    printf '%s\n' "$1" >&2
    exit 78
}

validate_ingress() {
    # Reject characters that could alter the Caddyfile during environment substitution.
    case ${CONSOLE_HOST:-} in
        ''|*[!a-zA-Z0-9.-]*) refuse 'CONSOLE_HOST must be a fully qualified DNS hostname.' ;;
    esac
    if [ "${#CONSOLE_HOST}" -gt 253 ] || ! printf '%s\n' "$CONSOLE_HOST" | LC_ALL=C grep -Eq \
        '^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$'; then
        refuse 'CONSOLE_HOST must be a fully qualified DNS hostname.'
    fi

    case ${CONSOLE_PASSWORD_HASH:-} in
        ''|*[!a-zA-Z0-9./$]*) refuse 'CONSOLE_PASSWORD_HASH must be a Caddy bcrypt password hash.' ;;
    esac
    if ! printf '%s\n' "$CONSOLE_PASSWORD_HASH" | LC_ALL=C grep -Eq '^\$2[aby]\$(0[4-9]|[12][0-9]|3[01])\$[./A-Za-z0-9]{53}$'; then
        refuse 'CONSOLE_PASSWORD_HASH must be a Caddy bcrypt password hash.'
    fi
}

case ${1:-} in
    serve-console|validate-console)
        validate_ingress
        if [ "$1" = validate-console ]; then
            # The adapted configuration contains the password hash. Keep diagnostics private.
            if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1; then
                printf '%s\n' 'Caddy console configuration failed validation.' >&2
                exit 1
            fi
            exit 0
        fi
        exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
        ;;
    preflight)
        [ "$#" -eq 1 ] || refuse 'Usage: update.sh preflight'
        ;;
    deploy)
        [ "$#" -eq 2 ] && [ "$2" = --recovery-verified ] ||
            refuse 'Deploy requires --recovery-verified after verifying a backup and rollback candidate.'
        ;;
    *) refuse 'Update is uncommissioned by default. Usage: update.sh preflight | deploy --recovery-verified' ;;
esac

[ -n "${POSTGRES_PASSWORD:-}" ] || refuse 'POSTGRES_PASSWORD is required.'
validate_ingress

repo_root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
export COMPOSE_DISABLE_ENV_FILE=1

compose() {
    docker compose --project-directory "$repo_root" -f "$repo_root/compose.prod.yaml" --profile ingress "$@"
}

compose config --quiet
[ "$1" = deploy ] || exit 0

compose run --rm --no-deps caddy validate-console
compose build api web
# Quiesce the previous application before applying migrations. Compose keeps the database volumes.
compose stop caddy web api scheduler worker
compose up --no-build --wait --wait-timeout 180 caddy
