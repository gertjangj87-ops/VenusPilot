#!/usr/bin/env bash
# Controlled deployment helper for VenusPilot on a Docker host.
#
# Usage:
#   ./scripts/deploy.sh <git-tag>                 # Deploy tag, refresh base image, verify /health
#   ./scripts/deploy.sh <git-tag> --pull-sidecars # Also pull latest sidecar images (epexpredictor, astrameter, uni-meter)
#   ./scripts/deploy.sh --pull-sidecars           # Refresh sidecars + base image on current tag
#
# Never runs blindly in the background (no Watchtower): sidecar updates are explicit
# and always followed by a /health verification and dangling-image cleanup.

set -euo pipefail

TAG=""
PULL_SIDECARS=false

for arg in "$@"; do
  case "$arg" in
    --pull-sidecars)
      PULL_SIDECARS=true
      ;;
    -h|--help)
      sed -n '2,10p' "$0"
      exit 0
      ;;
    *)
      if [[ -z "$TAG" ]]; then
        TAG="$arg"
      else
        echo "Unexpected argument: $arg" >&2
        exit 2
      fi
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_DIR"

# Load optional API_PORT / HEALTH_TIMEOUT_S / GIT_REMOTE overrides from .env if present
if [[ -f ".env" ]]; then
  ENV_API_PORT="$(grep -E '^API_PORT=' .env | tail -n 1 | cut -d= -f2- | tr -d '[:space:]"'\''')" || true
  if [[ -n "${ENV_API_PORT:-}" && -z "${API_PORT:-}" ]]; then
    API_PORT="$ENV_API_PORT"
  fi
fi

GIT_REMOTE="${GIT_REMOTE:-origin}"
API_PORT="${API_PORT:-8080}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:${API_PORT}/health}"
HEALTH_TIMEOUT_S="${HEALTH_TIMEOUT_S:-120}"
HEALTH_RETRIES="$(( (HEALTH_TIMEOUT_S + 1) / 2 ))"

if [[ -n "$TAG" ]]; then
  echo "==> Fetching tags and checking out $TAG..."
  git fetch --tags "$GIT_REMOTE"
  git checkout "$TAG"
fi

if [[ "$PULL_SIDECARS" == "true" ]]; then
  echo "==> Pulling latest sidecar images for active COMPOSE_PROFILES..."
  docker compose pull --ignore-buildable
fi

echo "==> Building venuspilot image (with --pull for latest Python security patches)..."
docker compose build --pull venuspilot

echo "==> Starting / recreating changed services..."
docker compose up -d

echo "==> Waiting for ${HEALTH_URL} (up to ${HEALTH_TIMEOUT_S}s)..."
HEALTH_OK=false
for _ in $(seq 1 "$HEALTH_RETRIES"); do
  if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then
    HEALTH_OK=true
    break
  fi
  sleep 2
done

if [[ "$HEALTH_OK" != "true" ]]; then
  echo "ERROR: VenusPilot /health did not respond within ${HEALTH_TIMEOUT_S}s. Recent logs:" >&2
  docker compose logs --tail 30 venuspilot >&2 || true
  exit 1
fi

echo "==> Pruning dangling Docker images..."
docker image prune -f >/dev/null

echo "==> Deployment verified:"
docker compose ps
curl -fsS "$HEALTH_URL" && echo ""
