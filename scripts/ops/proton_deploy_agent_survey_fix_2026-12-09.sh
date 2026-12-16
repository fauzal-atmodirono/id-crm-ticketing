#!/usr/bin/env bash
# Proton agent: (1) a customer message after a resolve goes to the AI instead
# of being taken as the survey answer (dev-yuda 8f8edbe5): after an agent
# resolved a WhatsApp chat, "Hi" got "Thank you for your feedback!" and the AI
# never answered; (2) the business-hours stamp reads an ISO created_at
# (d13d40cc). Agent only, no env change. The new image is the image proton
# runs TODAY (rc27) plus the three patched files taken from it; the shared
# `latest` tag is put back afterwards, so aeon360 and default are untouched.
#
# Copy to the VM /tmp with agent-survey-handback-and-bh-stamp.patch, then:
#   sudo bash /tmp/proton_deploy_agent_survey_fix_2026-12-09.sh --dry-run
#   sudo bash /tmp/proton_deploy_agent_survey_fix_2026-12-09.sh --apply
#   sudo bash /tmp/proton_deploy_agent_survey_fix_2026-12-09.sh --verify
#   sudo bash /tmp/proton_deploy_agent_survey_fix_2026-12-09.sh --rollback
# No secret value is ever printed.
set -euo pipefail
MODE="${1:---dry-run}"
D=/opt/platform/deploy
BK=/backups/predeploy-agent-survey-fix-20261209
SRC=/tmp
P=agent-survey-handback-and-bh-stamp.patch
NEW=platform-agent:proton-rc27-survey
PRE=platform-agent:pre-survey-fix
FILES="services/lifecycle.py services/orchestrator.py services/sync.py"
C="docker compose -p proton -f docker-compose.tenant.yml --env-file tenants/proton.env"
cd "$D"

backend_healthy() {
  for i in $(seq 1 60); do
    docker exec proton-agent python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)" 2>/dev/null && { echo "ok: agent healthz"; return 0; }
    sleep 5
  done
  echo "FAIL: agent not healthy"; docker logs proton-agent --tail 30 2>&1 | cut -c1-200; return 1
}
pkg_dir() { docker exec proton-agent python -c "import app,os;print(os.path.dirname(app.__file__))"; }
applied_in_container() {
  local n; n=$(docker exec proton-agent sh -c "grep -c abandon_survey $(pkg_dir)/services/lifecycle.py $(pkg_dir)/services/orchestrator.py | grep -c \":[1-9]\"" 2>/dev/null || true)
  echo "${n:-0}"
}
SAVED=""
restore_latest() { [ -n "$SAVED" ] && docker tag "$SAVED" platform-agent:latest && SAVED=""; return 0; }
trap restore_latest EXIT
recreate_on() {
  SAVED=$(docker image inspect -f '{{.Id}}' platform-agent:latest)
  docker tag "$1" platform-agent:latest
  $C up -d --no-build --force-recreate agent 2>&1 | tail -1
  restore_latest
  docker tag "$1" platform-agent:proton-demo
}
patch_tree() {
  local pk rel; pk=$(pkg_dir)
  for rel in $FILES; do
    mkdir -p "$1/agent/app/$(dirname "$rel")"
    docker cp "proton-agent:$pk/$rel" "$1/agent/app/$rel"
  done
  (cd "$1" && patch -p1 -F0 $2 < "$SRC/$P")
}
# The running agent has both fixes and imports cleanly.
verify() {
  docker exec -i proton-agent python - <<'PY'
from app.services import lifecycle, orchestrator, sync
import inspect
print("  ok :" if hasattr(lifecycle, "abandon_survey") else "  MISSING:", "lifecycle.abandon_survey")
print("  ok :" if "abandon_survey" in inspect.getsource(orchestrator._maybe_handle_lifecycle_reply) else "  MISSING:", "orchestrator routes a non-rating reply to the AI")
t = sync._arrival_time("2026-12-09T07:42:22.004Z")
print("  ok :" if t.isoformat().startswith("2026-12-09T07:42:22") else "  MISSING:", "ISO created_at ->", t.isoformat())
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
  echo "running proton-agent image: $(docker inspect -f '{{.Image}}' proton-agent | cut -c8-19)"
  echo "latest (kept as is):          $(docker image inspect -f '{{.Id}}' platform-agent:latest | cut -c8-19)"
  [ -e "$BK/applied" ] && echo "NOTE: already applied (marker $BK/applied)"
  echo "==> dry-run complete";;
--apply)
  [ -e "$BK/applied" ] && { echo "already applied; use --rollback first"; exit 1; }
  [ -s "$SRC/$P" ] || { echo "missing $SRC/$P"; exit 1; }
  mkdir -p "$BK"; cp "$SRC/$P" "$BK/"; cp "$0" "$BK/" 2>/dev/null || true
  PK=$(pkg_dir)
  docker tag "$(docker inspect -f '{{.Image}}' proton-agent)" "$PRE"
  echo "ok: running image tagged $PRE"
  W=$(mktemp -d); trap 'rm -rf "$W"; restore_latest' EXIT
  patch_tree "$W" "" >/dev/null
  { echo "FROM $PRE"; for rel in $FILES; do echo "COPY agent/app/$rel $PK/$rel"; done; } > "$W/Dockerfile"
  docker build -q -t "$NEW" "$W" >/dev/null && echo "ok: built $NEW"
  touch "$BK/applied"
  recreate_on "$NEW"; backend_healthy
  echo "in container: $(applied_in_container) (expect 2)"
  echo "tracebacks: agent=$(docker logs proton-agent 2>&1 | grep -c Traceback || true)"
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
