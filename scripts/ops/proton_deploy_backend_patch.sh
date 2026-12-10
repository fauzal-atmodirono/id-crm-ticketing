#!/usr/bin/env bash
# Proton backend: ship one reviewed dev-yuda patch onto the image proton runs
# TODAY, nothing else. Generic form of proton_deploy_*_2026-12-09.sh.
#
# The changed files come from the patch itself (its "+++ b/" lines). The
# running image's copies are patched in a scratch dir and layered on as a new
# image, so code proton has not yet received never rides along. The shared
# `latest` tag is put back afterwards, so aeon360 and default are untouched.
#
# Copy this script and the patch to the VM /tmp, then:
#   sudo NAME=<short-name> bash /tmp/proton_deploy_backend_patch.sh --dry-run
#   sudo NAME=<short-name> bash /tmp/proton_deploy_backend_patch.sh --apply
#   sudo NAME=<short-name> bash /tmp/proton_deploy_backend_patch.sh --verify
#   sudo NAME=<short-name> bash /tmp/proton_deploy_backend_patch.sh --recreate   (after a proton.env edit)
#   sudo NAME=<short-name> bash /tmp/proton_deploy_backend_patch.sh --rollback
# with the patch at /tmp/backend-<short-name>.patch, made WITHOUT test files
# (the image may not carry them):
#   git diff <proton base> <fix> -- backend/apps/backend/src \
#     ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > backend-<short-name>.patch
# (run `rtk proxy git diff ...` if rtk is installed: it rewrites diff output.)
# No secret value is ever printed.
set -euo pipefail
MODE="${1:---dry-run}"
: "${NAME:?set NAME=<short-name>, e.g. NAME=retest-fixes}"
D=/opt/platform/deploy
BK=/backups/predeploy-backend-$NAME
SRC=/tmp
P=backend-$NAME.patch
NEW=platform-backend:proton-$NAME
PRE=platform-backend:pre-$NAME
ROOT=backend/apps/backend/src/chatbot
C="docker compose -p proton -f docker-compose.tenant.yml --env-file tenants/proton.env"
cd "$D"

[ -s "$SRC/$P" ] || { echo "missing $SRC/$P"; exit 1; }
FILES=$(sed -n "s#^+++ b/$ROOT/##p" "$SRC/$P" | sort -u)
OTHER=$(grep '^+++ b/' "$SRC/$P" | grep -v "^+++ b/$ROOT/" || true)
[ -z "$OTHER" ] || { echo "FAIL: the patch touches files outside $ROOT:"; echo "$OTHER"; exit 1; }
if printf '%s\n' $FILES | grep -Eq '(^|/)(test_[^/]*|conftest)\.py$'; then
  echo "FAIL: the patch carries test files; regenerate it with the exclusions above"; exit 1
fi
NEWFILES=$(awk '/^--- \/dev\/null/{n=1;next} n&&/^\+\+\+ b\//{sub("^\\+\\+\\+ b/'"$ROOT"'/","");print;n=0;next}{n=0}' "$SRC/$P")

backend_healthy() {
  for _ in $(seq 1 60); do
    docker exec proton-backend python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)" 2>/dev/null && { echo "ok: backend healthz"; return 0; }
    sleep 5
  done
  echo "FAIL: backend not healthy"; docker logs proton-backend --tail 30 2>&1 | cut -c1-200; return 1
}
pkg_dir() { docker exec proton-backend python -c "import chatbot,os;print(os.path.dirname(chatbot.__file__))"; }
SAVED=""
restore_latest() { [ -n "$SAVED" ] && docker tag "$SAVED" platform-backend:latest && SAVED=""; return 0; }
trap restore_latest EXIT
recreate_on() {
  SAVED=$(docker image inspect -f '{{.Id}}' platform-backend:latest)
  docker tag "$1" platform-backend:latest
  $C up -d --no-build --force-recreate backend 2>&1 | tail -1
  restore_latest
  docker tag "$1" platform-backend:proton-demo
}
# Copy the running files (except ones the patch creates) and apply the patch.
patch_tree() {
  local pk rel; pk=$(pkg_dir)
  for rel in $FILES; do
    mkdir -p "$1/$ROOT/$(dirname "$rel")"
    if ! printf '%s\n' $NEWFILES | grep -qx "$rel"; then
      docker cp "proton-backend:$pk/$rel" "$1/$ROOT/$rel"
    fi
  done
  (cd "$1" && patch -p1 -F0 $2 < "$SRC/$P")
}
# Every patched file in the container matches the patched copy, and every
# changed module imports.
verify() {
  local pk rel ok=0 W2; pk=$(pkg_dir); W2=$(mktemp -d)
  cp "$BK/patched.tgz" "$W2/" && tar -xzf "$W2/patched.tgz" -C "$W2"
  for rel in $FILES; do
    if [ "$(docker exec proton-backend sha256sum "$pk/$rel" | cut -d' ' -f1)" = "$(sha256sum "$W2/$ROOT/$rel" | cut -d' ' -f1)" ]; then
      echo "  ok : $rel"
    else
      echo "  DIFF: $rel"; ok=1
    fi
  done
  rm -rf "$W2"
  for rel in $FILES; do
    # main.py builds the whole app on import (clients, schedulers): compile it
    # instead of importing a second copy inside the running container.
    if [ "$rel" = "main.py" ]; then
      docker exec proton-backend python -m py_compile "$pk/$rel" \
        && echo "  compiles: chatbot.main" || { echo "  COMPILE FAIL: chatbot.main"; ok=1; }
      continue
    fi
    case "$rel" in *.py) m="chatbot.${rel%.py}"; m="${m//\//.}"
      docker exec proton-backend python -c "import importlib;importlib.import_module('$m')" 2>/dev/null \
        && echo "  imports: $m" || { echo "  IMPORT FAIL: $m"; ok=1; };; esac
  done
  return $ok
}

case "$MODE" in
--dry-run)
  echo "==> DRY RUN (nothing changes)"
  echo "files: $(echo $FILES)"
  W=$(mktemp -d); trap 'rm -rf "$W"; restore_latest' EXIT
  out=$(patch_tree "$W" --dry-run 2>&1) || { echo "FAIL: patch does not apply to the running files:"; echo "$out" | head -20; exit 1; }
  echo "$out" | sed 's/^/  /'
  echo "ok: patch applies to the running files ($(pkg_dir))"
  echo "running proton-backend image: $(docker inspect -f '{{.Image}}' proton-backend | cut -c8-19)"
  [ -e "$BK/applied" ] && echo "NOTE: already applied (marker $BK/applied)"
  echo "==> dry-run complete";;
--apply)
  [ -e "$BK/applied" ] && { echo "already applied; use --rollback first"; exit 1; }
  mkdir -p "$BK"; cp "$SRC/$P" "$BK/"; cp "$0" "$BK/" 2>/dev/null || true
  PK=$(pkg_dir)
  docker tag "$(docker inspect -f '{{.Image}}' proton-backend)" "$PRE"
  echo "ok: running image tagged $PRE"
  W=$(mktemp -d); trap 'rm -rf "$W"; restore_latest' EXIT
  patch_tree "$W" "" >/dev/null
  (cd "$W" && tar -czf "$BK/patched.tgz" "$ROOT")
  { echo "FROM $PRE"; for rel in $FILES; do echo "COPY $ROOT/$rel $PK/$rel"; done; } > "$W/Dockerfile"
  docker build -q -t "$NEW" "$W" >/dev/null && echo "ok: built $NEW"
  touch "$BK/applied"
  recreate_on "$NEW"; backend_healthy
  verify
  sleep 20
  echo "tracebacks since start: $(docker logs proton-backend 2>&1 | grep -c Traceback || true)"
  echo "==> APPLY DONE (rollback: --rollback)";;
--verify) verify;;
--recreate)
  # Re-create proton-backend on the image it runs NOW, to pick up a
  # tenants/proton.env change. A plain `compose up backend` would start
  # platform-backend:latest (default's image) and drop every proton layer.
  CUR=$(docker inspect -f '{{.Image}}' proton-backend)
  echo "re-creating on the running image $(echo "$CUR" | cut -c8-19)"
  recreate_on "$CUR"; backend_healthy
  [ "$(docker inspect -f '{{.Image}}' proton-backend)" = "$CUR" ] \
    && echo "ok: proton-backend still on $(echo "$CUR" | cut -c8-19)" \
    || { echo "FAIL: proton-backend changed image"; exit 1; }
  echo "==> RECREATE DONE";;
--rollback)
  docker image inspect "$PRE" >/dev/null 2>&1 || { echo "no $PRE image"; exit 1; }
  recreate_on "$PRE"
  backend_healthy || true
  rm -f "$BK/applied"; echo "==> ROLLBACK DONE (running $PRE)";;
*) echo "usage: NAME=<short-name> $0 --dry-run|--apply|--verify|--recreate|--rollback"; exit 2;;
esac
