#!/usr/bin/env bash
# Proton backend: the phone AI waits for the caller's answer before an
# appointment handoff (dev-yuda dbe08c26). On the 9 Dec call (conversation
# 299) it asked "would you like me to schedule an appointment?" and handed
# off in the same turn, so the caller's "Yes" landed on the queue message.
#
# Backend only, no env change. The new image is the image proton runs TODAY
# (rc27 + the 8 Dec reports fix) plus the patched features/chat/router.py taken
# from it, so nothing else reaches proton. The shared `latest` tag is put back
# afterwards, so aeon360 and default are untouched.
#
# Copy to the VM /tmp with backend-phone-appointment-handoff.patch, then:
#   sudo bash /tmp/proton_deploy_phone_appt_fix_2026-12-09.sh --dry-run
#   sudo bash /tmp/proton_deploy_phone_appt_fix_2026-12-09.sh --apply
#   sudo bash /tmp/proton_deploy_phone_appt_fix_2026-12-09.sh --verify
#   sudo bash /tmp/proton_deploy_phone_appt_fix_2026-12-09.sh --rollback
# No secret value is ever printed.
set -euo pipefail
MODE="${1:---dry-run}"
D=/opt/platform/deploy
BK=/backups/predeploy-phone-appt-fix-20261209
SRC=/tmp
P=backend-phone-appointment-handoff.patch
NEW=platform-backend:proton-rc27-phone-appt
PRE=platform-backend:pre-phone-appt-fix
FILES="features/chat/router.py"
C="docker compose -p proton -f docker-compose.tenant.yml --env-file tenants/proton.env"
cd "$D"

backend_healthy() {
  for i in $(seq 1 60); do
    docker exec proton-backend python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)" 2>/dev/null && { echo "ok: backend healthz"; return 0; }
    sleep 5
  done
  echo "FAIL: backend not healthy"; docker logs proton-backend --tail 30 2>&1 | cut -c1-200; return 1
}
pkg_dir() { docker exec proton-backend python -c "import chatbot,os;print(os.path.dirname(chatbot.__file__))"; }
applied_in_container() {
  local n; n=$(docker exec proton-backend sh -c "grep -c \"WAIT FOR THEIR ANSWER\" $(pkg_dir)/features/chat/router.py" 2>/dev/null || true)
  echo "${n:-0}"
}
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
patch_tree() {
  local pk rel; pk=$(pkg_dir)
  for rel in $FILES; do
    mkdir -p "$1/backend/apps/backend/src/chatbot/$(dirname "$rel")"
    docker cp "proton-backend:$pk/$rel" "$1/backend/apps/backend/src/chatbot/$rel"
  done
  (cd "$1" && patch -p1 -F0 $2 < "$SRC/$P")
}
# The running phone instruction carries the new rule, and the app imports.
verify() {
  docker exec -i proton-backend python - <<'PY'
from chatbot.features.chat.router import _HANDOFF_GUARDRAILS as g
for s in ("cannot book service appointments", "WAIT FOR THEIR ANSWER", "Never ask the caller a question and call a tool in the same turn"):
    print(f"  {'ok ' if s in g else 'MISSING'}: {s}")
PY
}

case "$MODE" in
--dry-run)
  echo "==> DRY RUN (nothing changes)"
  [ -s "$SRC/$P" ] || { echo "missing $SRC/$P"; exit 1; }
  [ "$(applied_in_container)" != "0" ] && echo "NOTE: already in the running container"
  W=$(mktemp -d); trap 'rm -rf "$W"; restore_latest' EXIT
  out=$(patch_tree "$W" --dry-run 2>&1) || { echo "FAIL: patch does not apply to the running files:"; echo "$out" | head -20; exit 1; }
  echo "$out" | sed 's/^/  /'
  echo "ok: patch applies to the running files ($(pkg_dir))"
  echo "running proton-backend image: $(docker inspect -f '{{.Image}}' proton-backend | cut -c8-19)"
  echo "latest (kept as is):          $(docker image inspect -f '{{.Id}}' platform-backend:latest | cut -c8-19)"
  [ -e "$BK/applied" ] && echo "NOTE: already applied (marker $BK/applied)"
  echo "==> dry-run complete";;
--apply)
  [ -e "$BK/applied" ] && { echo "already applied; use --rollback first"; exit 1; }
  [ -s "$SRC/$P" ] || { echo "missing $SRC/$P"; exit 1; }
  mkdir -p "$BK"; cp "$SRC/$P" "$BK/"; cp "$0" "$BK/" 2>/dev/null || true
  PK=$(pkg_dir)
  docker tag "$(docker inspect -f '{{.Image}}' proton-backend)" "$PRE"
  echo "ok: running image tagged $PRE"
  W=$(mktemp -d); trap 'rm -rf "$W"; restore_latest' EXIT
  patch_tree "$W" "" >/dev/null
  { echo "FROM $PRE"; for rel in $FILES; do echo "COPY backend/apps/backend/src/chatbot/$rel $PK/$rel"; done; } > "$W/Dockerfile"
  docker build -q -t "$NEW" "$W" >/dev/null && echo "ok: built $NEW"
  touch "$BK/applied"
  recreate_on "$NEW"; backend_healthy
  echo "in container: $(applied_in_container) (expect 1)"
  echo "tracebacks: backend=$(docker logs proton-backend 2>&1 | grep -c Traceback || true)"
  verify
  echo "==> APPLY DONE";;
--verify) verify;;
--rollback)
  docker image inspect "$PRE" >/dev/null 2>&1 || { echo "no $PRE image"; exit 1; }
  recreate_on "$PRE"
  backend_healthy || true
  echo "in container: $(applied_in_container) (expect 0)"
  rm -f "$BK/applied"; echo "==> ROLLBACK DONE";;
*) echo "usage: $0 --dry-run|--apply|--verify|--rollback"; exit 2;;
esac
