#!/usr/bin/env bash
# Guarded DailyFX redeploy.
#
# A plain "docker compose up -d api web" restarts the api container, whose startup recovery marks
# every running generation_tasks row as failed. Host CLI runs (dailyfx-agent --schedule-id ... -x N)
# are invisible to the scheduler's active_tasks_count, so this wrapper checks the host runtime
# records, /proc and the backend tables twice — before the build and again right before the restart —
# and refuses the restart unless the stack is really idle.
#
# Exit codes: 0 deployed (or preflight clear), 3 blocked by in-flight work, 4 blocked by a
# preflight control error, 2 bad usage. Nothing is built or restarted before the first check passes,
# and the check runs again right before the restart because a run can start while the images build.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

COMPOSE_FILE="docker-compose.yml"
SERVICES=(api web)
FORCE=0
PREFLIGHT_ONLY=0
SKIP_BUILD=0
BUILT=0
PREFLIGHT_EXIT=0
HEALTH_WAIT_SECONDS=180

usage() {
  cat <<'USAGE'
usage: scripts/deploy.sh [options]

  --preflight-only   only run the read-only idle check (no build, no restart)
  --no-build         restart the running images without rebuilding them
  --force            redeploy even when the preflight blocks (loses in-flight runs)
  --services LIST    space separated compose services (default: "api web")
  --compose-file F   compose file to use (default: docker-compose.yml)
  -h, --help         show this help

The preflight never writes: it reads data/ runtime records, /proc and SELECTs the backend tables.
It runs before the build and again after it, directly before the restart.
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --preflight-only) PREFLIGHT_ONLY=1; shift ;;
    --no-build) SKIP_BUILD=1; shift ;;
    --force) FORCE=1; shift ;;
    --services)
      [[ $# -ge 2 ]] || { echo "error: --services needs a value" >&2; exit 2; }
      read -r -a SERVICES <<<"$2"
      shift 2
      ;;
    --compose-file)
      [[ $# -ge 2 ]] || { echo "error: --compose-file needs a value" >&2; exit 2; }
      COMPOSE_FILE="$2"
      shift 2
      ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "error: unknown option $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ ${#SERVICES[@]} -eq 0 ]]; then
  echo "error: --services must name at least one service" >&2
  exit 2
fi

run_preflight() {
  set +e
  "${ROOT}/dailyfx-agent" --preflight-deploy --compose-file "${COMPOSE_FILE}" --project-dir "${ROOT}"
  PREFLIGHT_EXIT=$?
  set -e
}

echo "==> deploy preflight (read-only)"
run_preflight

if [[ ${PREFLIGHT_EXIT} -ne 0 ]]; then
  if [[ ${FORCE} -eq 1 ]]; then
    echo "warning: --force overrides preflight exit ${PREFLIGHT_EXIT}; in-flight runs may be marked failed" >&2
  else
    echo "deploy aborted: no image was built and no container was restarted" >&2
    exit "${PREFLIGHT_EXIT}"
  fi
fi

if [[ ${PREFLIGHT_ONLY} -eq 1 ]]; then
  echo "==> preflight only requested, stopping before any build or restart"
  exit 0
fi

if [[ ${SKIP_BUILD} -eq 0 ]]; then
  echo "==> docker compose build ${SERVICES[*]}"
  docker compose -f "${COMPOSE_FILE}" build "${SERVICES[@]}"
  BUILT=1
fi

if [[ ${BUILT} -eq 1 ]]; then
  # A host CLI run can start while the images build, so the first verdict may already be outdated.
  echo "==> post-build preflight (read-only, directly before the restart)"
  run_preflight
  if [[ ${PREFLIGHT_EXIT} -ne 0 ]]; then
    if [[ ${FORCE} -eq 1 ]]; then
      echo "warning: --force overrides post-build preflight exit ${PREFLIGHT_EXIT}; in-flight runs may be marked failed" >&2
    else
      echo "deploy aborted: the images were built but no container was restarted" >&2
      exit "${PREFLIGHT_EXIT}"
    fi
  fi
fi

echo "==> docker compose up -d ${SERVICES[*]}"
docker compose -f "${COMPOSE_FILE}" up -d "${SERVICES[@]}"

echo "==> waiting for api health"
WAITED=0
HEALTHY=0
while [[ ${WAITED} -lt ${HEALTH_WAIT_SECONDS} ]]; do
  if API_HEALTH="$(docker compose -f "${COMPOSE_FILE}" exec -T api python -c \
    "import urllib.request; print(urllib.request.urlopen('http://localhost:8438/api/health', timeout=5).read().decode())" \
    2>/dev/null)"; then
    HEALTHY=1
    break
  fi
  sleep 5
  WAITED=$((WAITED + 5))
done

if [[ ${HEALTHY} -ne 1 ]]; then
  echo "error: api did not become healthy within ${HEALTH_WAIT_SECONDS}s; inspect with: docker compose logs --tail=100 api" >&2
  exit 1
fi

echo "==> api health: ${API_HEALTH}"
docker compose -f "${COMPOSE_FILE}" ps "${SERVICES[@]}"
echo "==> deployed"
