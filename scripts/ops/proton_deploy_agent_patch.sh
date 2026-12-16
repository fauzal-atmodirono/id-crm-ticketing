#!/usr/bin/env bash
# Proton agent: ship one reviewed dev-yuda patch onto the image proton runs
# TODAY, nothing else. Generic form of proton_deploy_agent_survey_fix_2026-12-09.sh,
# and the agent twin of proton_deploy_backend_patch.sh.
#
# The changed files come from the patch itself (its "+++ b/agent/app/" lines).
# The running image's copies are patched in a scratch dir and layered on as a
# new image, so code proton has not yet received never rides along (the VM
# source lags dev-yuda; a whole file would import its whole future). The
# shared `latest` tag is put back afterwards, so aeon360 and default are
# untouched.
#
# Copy this script and the patch to the VM /tmp, then:
#   sudo NAME=<short-name> bash /tmp/proton_deploy_agent_patch.sh --dry-run
#   sudo NAME=<short-name> bash /tmp/proton_deploy_agent_patch.sh --apply
#   sudo NAME=<short-name> bash /tmp/proton_deploy_agent_patch.sh --verify
#   sudo NAME=<short-name> bash /tmp/proton_deploy_agent_patch.sh --recreate   (after a proton.env edit)
#   sudo NAME=<short-name> bash /tmp/proton_deploy_agent_patch.sh --rollback
# with the patch at /tmp/agent-<short-name>.patch, made WITHOUT test files
# (the image does not carry agent/tests):
#   git diff <proton base> <fix> -- agent/app \
#     ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > agent-<short-name>.patch
# (run `rtk proxy git diff ...` if rtk is installed: it rewrites diff output.)
#
# Backup: /backups/predeploy-agent-<short-name>/ holds the patch, this script,
# the patched files (patched.tgz) and the `applied` marker. The image running
# before --apply is tagged platform-agent:pre-<short-name>; --rollback
# re-creates proton-agent on it. Roll back in the reverse order of deploys:
# each pre-<name> is the image that ran before THAT patch.
#
# PLATFORM_DEPLOY_DIR / DEPLOY_BACKUP_ROOT / DEPLOY_SRC_DIR override the
# paths (tests only). No secret value is ever printed.
set -euo pipefail
MODE="${1:---dry-run}"
: "${NAME:?set NAME=<short-name>, e.g. NAME=escalate-dialog}"
D="${PLATFORM_DEPLOY_DIR:-/opt/platform/deploy}"
BK="${DEPLOY_BACKUP_ROOT:-/backups}/predeploy-agent-$NAME"
SRC="${DEPLOY_SRC_DIR:-/tmp}"
P=agent-$NAME.patch
NEW=platform-agent:proton-$NAME
PRE=platform-agent:pre-$NAME
ROOT=agent/app
CT=proton-agent
C="docker compose -p proton -f docker-compose.tenant.yml --env-file tenants/proton.env"
cd "$D"

[ -s "$SRC/$P" ] || { echo "missing $SRC/$P"; exit 1; }
FILES=$(sed -n "s#^+++ b/$ROOT/##p" "$SRC/$P" | sort -u)
[ -n "$FILES" ] || { echo "FAIL: the patch changes no file under $ROOT"; exit 1; }
OTHER=$(grep '^+++ ' "$SRC/$P" | grep -v "^+++ b/$ROOT/" || true)
[ -z "$OTHER" ] || { echo "FAIL: the patch touches files outside $ROOT:"; echo "$OTHER"; exit 1; }
if printf '%s\n' $FILES | grep -Eq '(^|/)(test_[^/]*|conftest)\.py$'; then
  echo "FAIL: the patch carries test files; regenerate it with the exclusions above"; exit 1
fi
NEWFILES=$(awk '/^--- \/dev\/null/{n=1;next} n&&/^\+\+\+ b\//{sub("^\\+\\+\\+ b/'"$ROOT"'/","");print;n=0;next}{n=0}' "$SRC/$P")

agent_healthy() {
  for _ in $(seq 1 "${HEALTH_TRIES:-60}"); do
    docker exec "$CT" python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)" 2>/dev/null && { echo "ok: agent healthz"; return 0; }
    sleep "${HEALTH_SLEEP:-5}"
  done
  echo "FAIL: agent not healthy"; docker logs "$CT" --tail 30 2>&1 | cut -c1-200; return 1
}
pkg_dir() { docker exec "$CT" python -c "import app,os;print(os.path.dirname(app.__file__))"; }
SAVED=""
restore_latest() { [ -n "$SAVED" ] && docker tag "$SAVED" platform-agent:latest && SAVED=""; return 0; }
trap restore_latest EXIT
# proton-agent runs an image that is NOT platform-agent:latest (default's), so
# compose is pointed at the wanted image through `latest` for one `up` and
# `latest` is put back at once (the EXIT trap covers a failing `up`).
recreate_on() {
  SAVED=$(docker image inspect -f '{{.Id}}' platform-agent:latest)
  docker tag "$1" platform-agent:latest
  $C up -d --no-build --force-recreate agent 2>&1 | tail -1
  restore_latest
  docker tag "$1" platform-agent:proton-demo
}
is_new() { printf '%s\n' $NEWFILES | grep -qx "$1"; }
# Copy the running files (except ones the patch creates) and apply the patch.
# -F0: a hunk whose context differs from the running file fails instead of
# landing somewhere nearby.
patch_tree() {
  local pk rel; pk=$(pkg_dir)
  for rel in $FILES; do
    mkdir -p "$1/$ROOT/$(dirname "$rel")"
    is_new "$rel" || docker cp "$CT:$pk/$rel" "$1/$ROOT/$rel"
  done
  (cd "$1" && patch -p1 -F0 $2 < "$SRC/$P")
}
# Every patched file in the container matches the patched copy, and every
# changed module imports.
verify() {
  local pk rel ok=0 W2 m; pk=$(pkg_dir); W2=$(mktemp -d)
  cp "$BK/patched.tgz" "$W2/" && tar -xzf "$W2/patched.tgz" -C "$W2"
  for rel in $FILES; do
    if [ "$(docker exec "$CT" sha256sum "$pk/$rel" | cut -d' ' -f1)" = "$(sha256sum "$W2/$ROOT/$rel" | cut -d' ' -f1)" ]; then
      echo "  ok : $rel"
    else
      echo "  DIFF: $rel"; ok=1
    fi
  done
  rm -rf "$W2"
  for rel in $FILES; do
    # main.py builds the app on import (clients, background loops): compile
    # it instead of importing a second copy inside the running container.
    if [ "$rel" = "main.py" ]; then
      docker exec "$CT" python -m py_compile "$pk/$rel" \
        && echo "  compiles: app.main" || { echo "  COMPILE FAIL: app.main"; ok=1; }
      continue
    fi
    case "$rel" in *.py) m="app.${rel%.py}"; m="${m//\//.}"; m="${m%.__init__}"
      docker exec "$CT" python -c "import importlib;importlib.import_module('$m')" 2>/dev/null \
        && echo "  imports: $m" || { echo "  IMPORT FAIL: $m"; ok=1; };; esac
  done
  return $ok
}

case "$MODE" in
--dry-run)
  echo "==> DRY RUN (nothing changes)"
  echo "files: $(echo $FILES)"
  [ -z "$NEWFILES" ] || echo "new files: $(echo $NEWFILES)"
  W=$(mktemp -d); trap 'rm -rf "$W"; restore_latest' EXIT
  out=$(patch_tree "$W" --dry-run 2>&1) || { echo "FAIL: patch does not apply to the running files:"; echo "$out" | head -20; exit 1; }
  echo "$out" | sed 's/^/  /'
  echo "ok: patch applies to the running files ($(pkg_dir))"
  echo "running $CT image: $(docker inspect -f '{{.Image}}' "$CT" | cut -c8-19)"
  echo "latest (kept as is):     $(docker image inspect -f '{{.Id}}' platform-agent:latest | cut -c8-19)"
  [ -e "$BK/applied" ] && echo "NOTE: already applied (marker $BK/applied)"
  echo "==> dry-run complete";;
--apply)
  [ -e "$BK/applied" ] && { echo "already applied; use --rollback first"; exit 1; }
  mkdir -p "$BK"; cp "$SRC/$P" "$BK/"; cp "$0" "$BK/" 2>/dev/null || true
  PK=$(pkg_dir)
  docker tag "$(docker inspect -f '{{.Image}}' "$CT")" "$PRE"
  echo "ok: running image tagged $PRE"
  W=$(mktemp -d); trap 'rm -rf "$W"; restore_latest' EXIT
  patch_tree "$W" "" >/dev/null
  (cd "$W" && tar -czf "$BK/patched.tgz" "$ROOT")
  { echo "FROM $PRE"; for rel in $FILES; do echo "COPY $ROOT/$rel $PK/$rel"; done; } > "$W/Dockerfile"
  docker build -q -t "$NEW" "$W" >/dev/null && echo "ok: built $NEW"
  touch "$BK/applied"
  recreate_on "$NEW"; agent_healthy
  verify
  sleep "${SETTLE_SECONDS:-20}"
  echo "tracebacks since start: $(docker logs "$CT" 2>&1 | grep -c Traceback || true)"
  echo "==> APPLY DONE (rollback: --rollback)";;
--verify) verify;;
--recreate)
  # Re-create proton-agent on the image it runs NOW, to pick up a
  # tenants/proton.env change. A plain `compose up agent` would start
  # platform-agent:latest (default's image) and drop every proton layer.
  CUR=$(docker inspect -f '{{.Image}}' "$CT")
  echo "re-creating on the running image $(echo "$CUR" | cut -c8-19)"
  recreate_on "$CUR"; agent_healthy
  [ "$(docker inspect -f '{{.Image}}' "$CT")" = "$CUR" ] \
    && echo "ok: $CT still on $(echo "$CUR" | cut -c8-19)" \
    || { echo "FAIL: $CT changed image"; exit 1; }
  echo "==> RECREATE DONE";;
--rollback)
  docker image inspect "$PRE" >/dev/null 2>&1 || { echo "no $PRE image"; exit 1; }
  recreate_on "$PRE"
  agent_healthy || true
  rm -f "$BK/applied"; echo "==> ROLLBACK DONE (running $PRE)";;
*) echo "usage: NAME=<short-name> $0 --dry-run|--apply|--verify|--recreate|--rollback"; exit 2;;
esac
