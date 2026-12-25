#!/usr/bin/env bash
# Throwaway Nodeglow stack from this checkout for the Playwright suite.
#
#   frontend/e2e/stack.sh up      build and start it, wait until the UI answers
#   frontend/e2e/stack.sh test    up, run the suite, down (E2E_KEEP=1 keeps it)
#   frontend/e2e/stack.sh down    stop it and delete its data
#
# Environment: E2E_PROJECT (compose project, default nodeglow-e2e), E2E_PORT
# (UI port on 127.0.0.1, default 8100), E2E_NO_BUILD=1 (use the images
# <project>-nodeglow and <project>-frontend as they are), E2E_COMPOSE_FILES
# (extra override files, space separated). Arguments after `test` go to
# `playwright test`.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
project=${E2E_PROJECT:-nodeglow-e2e}
port=${E2E_PORT:-8100}
envfile="$here/.stack-$project.env"
files=(-f "$root/docker-compose.yml" -f "$here/compose.e2e.yml")
for f in ${E2E_COMPOSE_FILES:-}; do files+=(-f "$f"); done

compose() {
  E2E_PORT=$port docker compose -p "$project" --project-directory "$root" \
    --env-file "$envfile" "${files[@]}" "$@"
}

up() {
  if [ ! -f "$envfile" ]; then
    umask 077
    {
      echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)"
      echo "UPDATE_SIDECAR_TOKEN=$(openssl rand -hex 16)"
      echo "NODEGLOW_SETUP_TOKEN=$(openssl rand -hex 16)"
      echo "APP_VERSION=$(head -n1 "$root/VERSION")"
    } > "$envfile"
  fi
  build=(--build)
  [ -n "${E2E_NO_BUILD:-}" ] && build=(--no-build)
  compose up -d "${build[@]}" db clickhouse nodeglow frontend target
  echo "Waiting for http://127.0.0.1:$port ..."
  for _ in $(seq 1 120); do
    if curl -fsS "http://127.0.0.1:$port/setup/status" >/dev/null 2>&1; then
      echo "Stack $project is up on http://127.0.0.1:$port"
      return 0
    fi
    sleep 2
  done
  echo "The stack did not answer within 4 minutes:" >&2
  compose logs --tail 50 nodeglow frontend >&2
  return 1
}

down() {
  compose down -v --remove-orphans
  rm -f "$envfile"
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  test)
    shift
    up
    rc=0
    (cd "$here/.." && E2E_BASE_URL="http://127.0.0.1:$port" \
      E2E_SETUP_TOKEN=$(sed -n 's/^NODEGLOW_SETUP_TOKEN=//p' "$envfile") \
      npx playwright test -c e2e "$@") || rc=$?
    [ -n "${E2E_KEEP:-}" ] || down
    exit $rc
    ;;
  *) echo "usage: $0 up|test|down" >&2; exit 2 ;;
esac
