#!/usr/bin/env bash
# Proton backend: delete Twilio's copy of a call recording once it is verified
# in Cloud Storage (plan 2026-11-24-rfp-remaining-builds.md, Task 17).
#
# Why: Twilio kept every recording forever after we archived it to
# gs://<archive bucket>, billing monthly storage on a duplicate. The GCS copy
# (the 7-year record the CRM player reads) is never touched by any of this.
#
# Backend only. The new image is the image proton runs TODAY plus the files in
# backend-twilio-rec-cleanup.patch taken from it, so nothing else merged into
# /opt/platform reaches proton. The shared `latest` tag is put back afterwards,
# so aeon360 is untouched. --apply changes NO behaviour on its own: the flag
# PHONE_RECORDING_TWILIO_DELETE_ENABLED defaults off. (One deliberate change
# ships with it: a voicemail is archived whenever the archive is on, not only
# when transcription is on.)
#
# Copy this script and backend-twilio-rec-cleanup.patch to the VM /tmp, then,
# in this order:
#   sudo bash /tmp/proton_deploy_twilio_recording_cleanup.sh --dry-run
#   sudo bash /tmp/proton_deploy_twilio_recording_cleanup.sh --apply
#   sudo bash /tmp/proton_deploy_twilio_recording_cleanup.sh --backfill-dry-run
#     -> read the counts. not_archived = recordings made before archiving was
#        on; they stay on Twilio. ambiguous = kept on purpose.
#   (edit /opt/platform/deploy/tenants/proton.env:
#      PHONE_RECORDING_TWILIO_DELETE_ENABLED=true)
#   sudo bash /tmp/proton_deploy_twilio_recording_cleanup.sh --recreate
#     -> make ONE test call, then check:
#        docker logs --since 15m proton-backend | grep -E 'twilio_recording_(deleted|delete_skipped)'
#        the CRM player still plays the call; Twilio Console no longer lists it.
#   sudo bash /tmp/proton_deploy_twilio_recording_cleanup.sh --backfill-apply
#   sudo bash /tmp/proton_deploy_twilio_recording_cleanup.sh --rollback   # if needed
# Rollback returns to the image running before --apply; also set the flag back
# to false in proton.env (the old image ignores it either way).
# AFTER rc25 (scripts/ops/proton_deploy_rc25_2026-11-24.sh): rc25 already
# carries this code. Once rc25 is applied, --apply, --recreate and --rollback
# here refuse to run: they would put proton's backend back on a pre-rc25 image.
# Flip PHONE_RECORDING_TWILIO_DELETE_ENABLED, then run rc25's --recreate; undo
# with rc25's --rollback. The backfill modes still work. Override (only if you
# know why): RC25_OVERRIDE=1.
# No secret value is ever printed.
set -euo pipefail
MODE="${1:---dry-run}"
D="${PLATFORM_DEPLOY_DIR:-/opt/platform/deploy}"
BK="${DEPLOY_BACKUP_DIR:-/backups/predeploy-twilio-rec-cleanup-20261206}"
SRC="${DEPLOY_SRC_DIR:-/tmp}"
P=backend-twilio-rec-cleanup.patch
NEW=platform-backend:proton-twilio-rec-cleanup
PRE=platform-backend:pre-twilio-rec-cleanup
# paths below the chatbot package, as in the patch (a/backend/apps/backend/src/chatbot/<rel>)
FILES="features/chat/phone/call_control.py features/chat/phone/ivr_router.py features/chat/phone/recording_archive.py features/chat/phone/recording_transcriber.py features/chat/phone/voicemail_ingest.py features/chat/router.py platform/config.py"
# created by the patch (not in the running image)
NEW_FILES="features/chat/phone/twilio_recording_cleanup.py"
CLEANUP=chatbot.features.chat.phone.twilio_recording_cleanup
C="docker compose -p proton -f docker-compose.tenant.yml --env-file tenants/proton.env"
BK_ROOT="${DEPLOY_BACKUP_ROOT:-/backups}"
cd "$D"

# rc25 owns proton's backend once applied (its image already has this code).
defer_to_rc25() {
  local m
  m=$(ls -1d "$BK_ROOT"/predeploy-rc25-*/applied 2>/dev/null | sort | tail -1 || true)
  [ -n "$m" ] || return 0
  if [ "${RC25_OVERRIDE:-0}" = 1 ]; then
    echo "WARN: rc25 is applied ($m); going on because RC25_OVERRIDE=1"; return 0
  fi
  echo "REFUSED: rc25 is applied ($m). Its image already holds this code, and $MODE here"
  echo "  would put proton's backend back on a pre-rc25 image."
  echo "  To flip PHONE_RECORDING_TWILIO_DELETE_ENABLED: edit proton.env, then run"
  echo "    sudo bash /tmp/proton_deploy_rc25_2026-11-24.sh --recreate"
  echo "  To undo: sudo bash /tmp/proton_deploy_rc25_2026-11-24.sh --rollback"
  echo "  (override only if you know why: RC25_OVERRIDE=1)"
  exit 1
}

backend_healthy() {
  for i in $(seq 1 60); do
    docker exec proton-backend python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)" 2>/dev/null && { echo "ok: backend healthz"; return 0; }
    sleep 5
  done
  echo "FAIL: backend not healthy"; docker logs proton-backend --tail 30 2>&1 | cut -c1-200; return 1
}
pkg_dir() { docker exec proton-backend python -c "import chatbot,os;print(os.path.dirname(chatbot.__file__))"; }
applied_in_container() {
  local n; n=$(docker exec proton-backend sh -c "grep -c remove_twilio_copy $(pkg_dir)/features/chat/phone/recording_transcriber.py" 2>/dev/null || true)
  echo "${n:-0}"
}
# Booleans only -- never a secret.
flags() {
  docker exec proton-backend python -c "from chatbot.platform.config import get_settings as g;s=g();print('archive_enabled=%s bucket_set=%s twilio_delete_enabled=%s twilio_creds_set=%s'%(s.phone_recording_archive_enabled,bool(s.phone_recording_archive_bucket),s.phone_recording_twilio_delete_enabled,bool(s.twilio_account_sid and s.twilio_auth_token)))"
}
# The shared `latest` tag is put back whatever `up` does (review fix): left
# on proton's image, aeon360 would pick it up on its next `up`.
recreate_on() {
  local saved rc=0; saved=$(docker image inspect -f '{{.Id}}' platform-backend:latest)
  docker tag "$1" platform-backend:latest
  $C up -d --no-build --force-recreate backend 2>&1 | tail -1 || rc=$?
  docker tag "$saved" platform-backend:latest
  [ "$rc" -eq 0 ] || { echo "FAIL: compose up (latest restored)"; return "$rc"; }
  docker tag "$1" platform-backend:proton-demo
}
# $1 = workdir, $2 = extra patch flags. Copies each existing file out of the
# running container to $1/backend/apps/backend/src/chatbot/<rel> and applies
# the patch there (which also creates NEW_FILES).
patch_tree() {
  local pk rel; pk=$(pkg_dir)
  for rel in $FILES; do
    mkdir -p "$1/backend/apps/backend/src/chatbot/$(dirname "$rel")"
    docker cp "proton-backend:$pk/$rel" "$1/backend/apps/backend/src/chatbot/$rel"
  done
  (cd "$1" && patch -p1 -F0 $2 < "$SRC/$P")
}
run_backfill() {
  mkdir -p "$BK"
  local out rc=0
  out=$(docker exec proton-backend python -m "$CLEANUP" "$@" 2>&1) || rc=$?
  echo "$out" > "$BK/backfill-$(date +%Y%m%dT%H%M%S)$( [ "${1:-}" = --apply ] && echo -apply || echo -dry).log"
  echo "counts: $(echo "$out" | grep -E '^\{"ambiguous"' | tail -1)"
  return $rc
}

case "$MODE" in
--dry-run)
  echo "==> DRY RUN (nothing changes)"
  [ -s "$SRC/$P" ] || { echo "missing $SRC/$P"; exit 1; }
  [ "$(applied_in_container)" != "0" ] && echo "NOTE: already in the running container"
  W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
  out=$(patch_tree "$W" --dry-run 2>&1) || { echo "FAIL: patch does not apply to the running files:"; echo "$out" | head -20; exit 1; }
  echo "$out" | sed 's/^/  /'
  echo "ok: patch applies to the running files ($(pkg_dir))"
  echo "running proton-backend image: $(docker inspect -f '{{.Image}}' proton-backend | cut -c8-19)"
  echo "latest (kept as is):          $(docker image inspect -f '{{.Id}}' platform-backend:latest | cut -c8-19)"
  echo "flags now: $(flags)"
  [ -e "$BK/applied" ] && echo "NOTE: already applied (marker $BK/applied)"
  echo "==> dry-run complete";;
--apply)
  defer_to_rc25
  [ -e "$BK/applied" ] && { echo "already applied; use --rollback first"; exit 1; }
  [ -s "$SRC/$P" ] || { echo "missing $SRC/$P"; exit 1; }
  mkdir -p "$BK"; cp "$SRC/$P" "$BK/"; cp "$0" "$BK/" 2>/dev/null || true
  PK=$(pkg_dir)
  docker tag "$(docker inspect -f '{{.Image}}' proton-backend)" "$PRE"
  echo "ok: running image tagged $PRE"
  W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
  patch_tree "$W" "" >/dev/null
  { echo "FROM $PRE"; for rel in $FILES $NEW_FILES; do echo "COPY backend/apps/backend/src/chatbot/$rel $PK/$rel"; done; } > "$W/Dockerfile"
  docker build -q -t "$NEW" "$W" >/dev/null || { echo "FAIL: build $NEW (nothing deployed)"; exit 1; }
  echo "ok: built $NEW"
  recreate_on "$NEW" || { echo "run --rollback to return to $PRE"; exit 1; }
  backend_healthy || { echo "run --rollback to return to $PRE"; exit 1; }
  touch "$BK/applied"
  echo "in container: $(applied_in_container) (expect >= 1)"
  docker exec proton-backend python -c "import $CLEANUP" || { echo "FAIL: cleanup module does not import; run --rollback"; exit 1; }
  echo "ok: cleanup module imports"
  echo "flags now: $(flags) (twilio_delete_enabled stays False until you set it)"
  echo "tracebacks: backend=$(docker logs proton-backend 2>&1 | grep -c Traceback || true)"
  echo "==> APPLY DONE — next: --backfill-dry-run";;
--recreate)
  defer_to_rc25
  # After editing proton.env: re-create the backend on the new image so the
  # env is re-read.
  [ -e "$BK/applied" ] || { echo "not applied yet; run --apply first"; exit 1; }
  recreate_on "$NEW" || exit 1
  backend_healthy || exit 1
  echo "flags now: $(flags)"
  echo "==> RECREATED — make one test call, then: docker logs --since 15m proton-backend | grep -E 'twilio_recording_(deleted|delete_skipped)'";;
--backfill-dry-run)
  [ "$(applied_in_container)" != "0" ] || { echo "cleanup not in the running container; run --apply first"; exit 1; }
  echo "==> BACKFILL DRY RUN (deletes nothing)"
  run_backfill
  touch "$BK/backfill-dry-run-seen"
  echo "==> read would_delete / not_archived / ambiguous / failed before --backfill-apply";;
--backfill-apply)
  [ -e "$BK/backfill-dry-run-seen" ] || { echo "run --backfill-dry-run first and read its counts"; exit 1; }
  echo "==> BACKFILL APPLY (deletes Twilio's copy of recordings proven to be archived)"
  run_backfill --apply
  echo "==> done; full output in $BK/backfill-*-apply.log";;
--rollback)
  defer_to_rc25
  docker image inspect "$PRE" >/dev/null 2>&1 || { echo "no $PRE image"; exit 1; }
  recreate_on "$PRE"
  backend_healthy || true
  echo "in container: $(applied_in_container) (expect 0)"
  rm -f "$BK/applied"; echo "==> ROLLBACK DONE (set PHONE_RECORDING_TWILIO_DELETE_ENABLED=false in proton.env too)";;
*) echo "usage: $0 --dry-run|--apply|--backfill-dry-run|--recreate|--backfill-apply|--rollback"; exit 2;;
esac
