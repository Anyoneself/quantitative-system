#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ENV_FILE="$ROOT_DIR/.env"
ACTION=${1:-start}

log() { printf '[quant] %s\n' "$*"; }
fail() { printf '[quant] ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
    printf '%s\n' \
        'Usage: ./start.sh [start|stop|status|logs|help]' \
        '  start   Copy missing .env, install tools, start Colima and the app.' \
        '  stop    Stop the app; keep Colima and persistent data.' \
        '  status  Show app containers without starting Colima.' \
        '  logs    Follow app logs (Ctrl-C exits logs only).' \
        'Configuration: .env (created from .env.example, never overwritten).' \
        'Requires macOS and Homebrew; Docker Desktop is not required.'
}

case "$ACTION" in
    help|-h|--help) usage; exit 0 ;;
    start|stop|status|logs) ;;
    *) usage >&2; exit 2 ;;
esac
[ "$#" -le 1 ] || fail "Expected at most one action."

trim() {
    local value=$1
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    REPLY=$value
}

load_env() {
    local line key value number=0
    if [ ! -e "$ENV_FILE" ]; then
        [ "$ACTION" = start ] || fail ".env is missing. Run ./start.sh first."
        [ -f "$ROOT_DIR/.env.example" ] || fail ".env.example is missing."
        (umask 077; cp -n "$ROOT_DIR/.env.example" "$ENV_FILE")
        log "Created .env from .env.example; edit it to change configuration."
    fi
    [ -f "$ENV_FILE" ] || fail ".env must be a regular file."
    # Parse literal values instead of sourcing executable shell code.
    while IFS= read -r line || [ -n "$line" ]; do
        number=$((number + 1))
        line=${line%$'\r'}
        trim "$line"; line=$REPLY
        case "$line" in ''|\#*) continue ;; esac
        [[ "$line" == *=* ]] || fail ".env:$number: expected KEY=VALUE."
        trim "${line%%=*}"; key=$REPLY
        trim "${line#*=}"; value=$REPLY
        case "$key" in
            QUANT_WEB_BIND|QUANT_WEB_PORT|COMPOSE_PROJECT_NAME|COLIMA_PROFILE|\
            COLIMA_CPU|COLIMA_MEMORY|COLIMA_DISK|QUANT_AUTO_INSTALL|\
            QUANT_START_TIMEOUT|QUANT_BASE_IMAGE|QUANT_BASE_IMAGE_FALLBACKS|\
            QUANT_PIP_INDEX_URL|QUANT_PIP_FALLBACK_INDEX_URL) ;;
            *) fail ".env:$number: unsupported key '$key'." ;;
        esac
        if [[ "$value" == \"* ]]; then
            [[ ${#value} -ge 2 && "$value" == *\" ]] || fail ".env:$number: unclosed quote."
            value=${value:1:${#value}-2}
        elif [[ "$value" == \'* ]]; then
            [[ ${#value} -ge 2 && "$value" == *\' ]] || fail ".env:$number: unclosed quote."
            value=${value:1:${#value}-2}
        fi
        export "$key=$value"
    done < "$ENV_FILE"
}

positive_integer() {
    [[ "$2" =~ ^[1-9][0-9]{0,8}$ ]] || fail "$1 must be a positive integer."
}

install_formula() {
    [ "$QUANT_AUTO_INSTALL" = 1 ] || fail "Missing $1. Install it with 'brew install $1', or set QUANT_AUTO_INSTALL=1."
    command -v brew >/dev/null 2>&1 || fail "Homebrew is required. Install it from https://brew.sh and rerun."
    log "Installing $1 with Homebrew (no Docker Desktop)."
    brew install "$1"
}

compose() {
    "${COMPOSE[@]}" --project-directory "$ROOT_DIR" \
        --env-file "$ENV_FILE" -f "$ROOT_DIR/docker-compose.yml" \
        --project-name "$COMPOSE_PROJECT_NAME" "$@"
}

load_env
: "${QUANT_WEB_BIND:=127.0.0.1}"
: "${QUANT_WEB_PORT:=8000}"
: "${COMPOSE_PROJECT_NAME:=quantitative-system}"
: "${COLIMA_PROFILE:=quantitative-system}"
: "${COLIMA_CPU:=2}"
: "${COLIMA_MEMORY:=4}"
: "${COLIMA_DISK:=30}"
: "${QUANT_AUTO_INSTALL:=1}"
: "${QUANT_START_TIMEOUT:=180}"
: "${QUANT_BASE_IMAGE:=python:3.11-slim}"
: "${QUANT_BASE_IMAGE_FALLBACKS:=}"
: "${QUANT_PIP_INDEX_URL:=https://pypi.org/simple}"
: "${QUANT_PIP_FALLBACK_INDEX_URL:=}"

for key in COLIMA_CPU COLIMA_MEMORY COLIMA_DISK QUANT_WEB_PORT QUANT_START_TIMEOUT; do
    positive_integer "$key" "${!key}"
done
[ "$QUANT_WEB_PORT" -le 65535 ] || fail "QUANT_WEB_PORT must be <= 65535."
[[ "$QUANT_AUTO_INSTALL" =~ ^[01]$ ]] || fail "QUANT_AUTO_INSTALL must be 0 or 1."
[[ "$COLIMA_PROFILE" =~ ^[a-z][a-z0-9-]*$ ]] || fail "Invalid COLIMA_PROFILE."
[[ "$COMPOSE_PROJECT_NAME" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail "Invalid COMPOSE_PROJECT_NAME."
[[ "$QUANT_WEB_BIND" =~ ^[0-9.]+$ ]] || fail "QUANT_WEB_BIND must be an IPv4 address."

export QUANT_WEB_BIND QUANT_WEB_PORT QUANT_BASE_IMAGE
export QUANT_PIP_INDEX_URL QUANT_PIP_FALLBACK_INDEX_URL
export COMPOSE_PROJECT_NAME

if [ "$ACTION" = start ]; then
    [ "$(uname -s)" = Darwin ] || fail "This installer supports macOS. Use the native Python entrypoint on other platforms."
    command -v colima >/dev/null 2>&1 || install_formula colima
    command -v docker >/dev/null 2>&1 || install_formula docker
fi
command -v colima >/dev/null 2>&1 || fail "Colima is not installed."
command -v docker >/dev/null 2>&1 || fail "Docker CLI is not installed."

# Scope every Docker operation to this profile, without changing the user's context.
unset DOCKER_HOST DOCKER_TLS_VERIFY DOCKER_CERT_PATH BUILDX_BUILDER
if [ "$COLIMA_PROFILE" = default ]; then
    export DOCKER_CONTEXT=colima
else
    export DOCKER_CONTEXT="colima-$COLIMA_PROFILE"
fi

if docker compose version >/dev/null 2>&1; then
    COMPOSE=(docker compose)
else
    if ! command -v docker-compose >/dev/null 2>&1; then
        [ "$ACTION" = start ] || fail "Docker Compose CLI is not installed."
        install_formula docker-compose
    fi
    COMPOSE=(docker-compose)
fi

if [ "$ACTION" != start ]; then
    docker info >/dev/null 2>&1 || fail "Colima profile '$COLIMA_PROFILE' is stopped or has no Docker engine."
    case "$ACTION" in
        stop) compose stop ;;
        status) compose ps --all ;;
        logs) compose logs --follow --tail 100 quant ;;
    esac
    exit 0
fi

if ! docker buildx version >/dev/null 2>&1; then
    install_formula docker-buildx
    plugin_dir="${DOCKER_CONFIG:-$HOME/.docker}/cli-plugins"
    plugin_source="$(brew --prefix docker-buildx)/bin/docker-buildx"
    [ -x "$plugin_source" ] || fail "Cannot find the Homebrew docker-buildx executable."
    mkdir -p "$plugin_dir"
    [ ! -e "$plugin_dir/docker-buildx" ] && [ ! -L "$plugin_dir/docker-buildx" ] \
        || fail "Existing buildx plugin is unusable: $plugin_dir/docker-buildx (not overwritten)."
    ln -s "$plugin_source" "$plugin_dir/docker-buildx"
    docker buildx version >/dev/null 2>&1 || fail "Docker Buildx plugin is unavailable."
fi

compose config --quiet || fail "Invalid Compose configuration; Docker Compose 2.24+ is required."
if colima --profile "$COLIMA_PROFILE" status >/dev/null 2>&1; then
    log "Reusing running Colima profile '$COLIMA_PROFILE' (resource settings unchanged)."
else
    log "Starting Colima '$COLIMA_PROFILE': CPU=$COLIMA_CPU, memory=${COLIMA_MEMORY}GiB, disk=${COLIMA_DISK}GiB."
    colima start --profile "$COLIMA_PROFILE" --runtime docker --activate=false \
        --cpu "$COLIMA_CPU" --memory "$COLIMA_MEMORY" --disk "$COLIMA_DISK"
fi
docker info >/dev/null 2>&1 \
    || fail "Profile '$COLIMA_PROFILE' does not expose Docker. Check 'colima --profile $COLIMA_PROFILE status'; existing profiles are never deleted or converted."

# Only user-configured image sources are tried; never rewrite daemon mirrors.
images=("$QUANT_BASE_IMAGE")
if [ -n "$QUANT_BASE_IMAGE_FALLBACKS" ]; then
    read -r -a fallback_images <<< "$QUANT_BASE_IMAGE_FALLBACKS"
    images+=("${fallback_images[@]}")
fi
image_ready=0
for image in "${images[@]}"; do
    [ -n "$image" ] || continue
    log "Checking base image: $image"
    if docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"; then
        export QUANT_BASE_IMAGE=$image
        image_ready=1
        break
    fi
    log "Image unavailable; trying the next configured source."
done
[ "$image_ready" = 1 ] || fail "No base image available. Configure trusted QUANT_BASE_IMAGE_FALLBACKS in .env."

log "Building application image."
compose build --build-arg "PYTHON_IMAGE=$QUANT_BASE_IMAGE" quant
log "Starting application and waiting for its database health check."
if ! compose up --detach --no-build --wait --wait-timeout "$QUANT_START_TIMEOUT"; then
    compose ps --all || true
    compose logs --tail 80 quant || true
    fail "Application did not become healthy. Containers and data are retained for diagnosis."
fi

display_host=$QUANT_WEB_BIND
[ "$display_host" != 0.0.0.0 ] || display_host=127.0.0.1
log "Ready: http://$display_host:$QUANT_WEB_PORT"
log "Status: ./start.sh status | Logs: ./start.sh logs | Stop: ./start.sh stop"
log "Data is stored in a persistent volume in Colima '$COLIMA_PROFILE'; do not delete that profile."
log "The macOS Tonghuashun desktop bridge is unavailable inside this Linux container."
