#!/usr/bin/env bash
# Proton backend: Devoteam reports read the day-keyed views correctly
# (dev-yuda bd034e0d). Before this, Call Centre, Departments, Dealer
# Escalation, SLA buckets and Case Aging all showed empty on proton, and the
# weekly report's call-centre section raised.
#
# Backend only, no env change, no DDL. The new image is the image proton runs
# TODAY (rc27) plus the four patched metrics files taken from it, so nothing
# else reaches proton. The shared `latest` tag is put back afterwards, so
# aeon360 and default are untouched.
#
# Copy to the VM /tmp with backend-reports-day-grain.patch, then:
#   sudo bash /tmp/proton_deploy_reports_fix_2026-12-08.sh --dry-run
#   sudo bash /tmp/proton_deploy_reports_fix_2026-12-08.sh --apply
#   sudo bash /tmp/proton_deploy_reports_fix_2026-12-08.sh --verify
#   sudo bash /tmp/proton_deploy_reports_fix_2026-12-08.sh --rollback
# No secret value is ever printed.
set -euo pipefail
MODE="${1:---dry-run}"
D=/opt/platform/deploy
BK=/backups/predeploy-reports-fix-20261208
SRC=/tmp
P=backend-reports-day-grain.patch
NEW=platform-backend:proton-rc27-reports
PRE=platform-backend:pre-reports-fix
FILES="features/metrics/bigquery_schema.py features/metrics/query_adapter.py features/metrics/query_port.py features/metrics/sync.py"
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
  local n; n=$(docker exec proton-backend sh -c "grep -c windowed_aggregate_sql $(pkg_dir)/features/metrics/query_adapter.py" 2>/dev/null || true)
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
# Every report block's row count, and any view that still fails (v_quality is
# expected: the call-QA view is not created on proton).
verify() {
  docker exec -i proton-backend python - <<'PY'
import asyncio, dataclasses, datetime as dt
from chatbot.platform.config import Settings
from chatbot.features.metrics import query_adapter as qa
from chatbot.features.metrics.period import PeriodRange
failed = []
qa._log.error = lambda event, **kw: failed.append(kw.get("view"))
q = qa.BigQueryMetricsQuery(Settings())
t = dt.date.today(); week = PeriodRange(t - dt.timedelta(days=6), t, "week")
for name in ("fetch_callcenter", "fetch_departments", "fetch_dealer_escalation", "fetch_sla_buckets", "fetch_case_aging", "fetch_after_hours"):
    for label, args in (("all-time", ()), ("7 days", (week,))):
        r = asyncio.run(getattr(q, name)(*args))
        n = " ".join(f"{f.name}={len(getattr(r, f.name))}" for f in dataclasses.fields(r) if isinstance(getattr(r, f.name), list))
        print(f"  {name:26} {label:8} {n}")
print("  failing views:", sorted(set(failed)) or "none")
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
  echo "in container: $(applied_in_container) (expect >= 2)"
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
