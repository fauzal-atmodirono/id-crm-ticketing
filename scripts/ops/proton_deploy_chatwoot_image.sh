#!/usr/bin/env bash
# Swap ONLY proton's Chatwoot image (chatwoot-rails + chatwoot-sidekiq).
#
# Why a separate script: the rc26/rc27 scripts also re-create proton's backend
# and agent from their own image tags. Running one of them now would undo every
# backend layer deployed after it (the 10 Dec retest batches). This script never
# touches backend, agent, aeon360 or default, and never writes proton.env.
#
# Usage (on the VM, from anywhere):
#   sudo TAG=v4.15.1-custom-rc28 bash /tmp/proton_deploy_chatwoot_image.sh --dry-run
#   (you) set CHATWOOT_IMAGE=<registry>/proton-chatwoot:$TAG in tenants/proton.env
#   sudo TAG=v4.15.1-custom-rc28 bash /tmp/proton_deploy_chatwoot_image.sh --apply
#   sudo TAG=v4.15.1-custom-rc28 bash /tmp/proton_deploy_chatwoot_image.sh --verify
#
# Rollback: put CHATWOOT_IMAGE back to the line --apply printed (also saved in
# the backup dir as rails-image), then
#   sudo TAG=v4.15.1-custom-rc28 bash /tmp/proton_deploy_chatwoot_image.sh --rollback
#
# Chatwoot is down for about a minute while rails restarts. No secret value is
# ever printed: only image refs, which are not secrets.
set -euo pipefail
MODE="${1:---dry-run}"
: "${TAG:?set TAG, e.g. TAG=v4.15.1-custom-rc28}"
D="${PLATFORM_DEPLOY_DIR:-/opt/platform/deploy}"
BK_ROOT="${DEPLOY_BACKUP_ROOT:-/backups}"
REG=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot
IMG="$REG:$TAG"
ENVF=tenants/proton.env
C="docker compose -p proton -f docker-compose.tenant.yml --env-file $ENVF"
OTHERS="proton-backend proton-agent aeon360-backend aeon360-agent aeon360-chatwoot-rails aeon360-chatwoot-sidekiq default-backend default-agent default-chatwoot-rails default-chatwoot-sidekiq"
cd "$D"

say() { printf '%s\n' "$*"; }
img_id() { docker inspect -f '{{.Image}}' "$1" 2>/dev/null || echo none; }
img_ref() { docker inspect -f '{{.Config.Image}}' "$1" 2>/dev/null || echo none; }
tag_of() { printf '%s' "$1" | sed 's#.*:##'; }
env_value() {
  local line; line=$(grep -E "^$1=" "$ENVF" | tail -1 || true)
  line=${line#*=}; line=${line%\"}; line=${line#\"}; line=${line%\'}; line=${line#\'}
  printf '%s' "$line"
}
others_snapshot() { local c; for c in $OTHERS; do printf '%s %s\n' "$c" "$(img_id "$c")"; done; }
latest_bk() { ls -1d "$BK_ROOT"/predeploy-chatwoot-"$TAG"-* 2>/dev/null | sort -r | head -1 || true; }
rails_healthy() {
  for _ in $(seq 1 60); do
    docker exec proton-chatwoot-rails wget -qO- http://127.0.0.1:3000/api 2>/dev/null \
      | grep -q '"data_services":"ok"' && { say "ok: rails /api data_services ok"; return 0; }
    sleep 5
  done
  say "FAIL: rails not healthy after 5 min"; docker logs proton-chatwoot-rails --tail 30 2>&1 | cut -c1-200; return 1
}
sidekiq_running() {
  for _ in $(seq 1 24); do
    [ "$(docker inspect -f '{{.State.Running}}' proton-chatwoot-sidekiq 2>/dev/null)" = true ] \
      && { say "ok: sidekiq running"; return 0; }
    sleep 5
  done
  say "FAIL: sidekiq not running"; return 1
}
state() {
  say "proton rails:   $(tag_of "$(img_ref proton-chatwoot-rails)")"
  say "proton sidekiq: $(tag_of "$(img_ref proton-chatwoot-sidekiq)")"
  say "proton.env CHATWOOT_IMAGE tag: $(tag_of "$(env_value CHATWOOT_IMAGE)")"
}
recreate() { $C up -d --no-build --no-deps --force-recreate chatwoot-rails chatwoot-sidekiq 2>&1 | tail -3; }
others_unchanged() {
  local before="$1"
  [ "$(others_snapshot)" = "$before" ] && { say "ok: backend, agent, aeon360 and default untouched"; return 0; }
  say "FAIL: another container changed image:"; diff <(printf '%s\n' "$before") <(others_snapshot) || true; return 1
}

case "$MODE" in
--dry-run)
  say "== dry run: target $IMG"; state
  docker pull -q "$IMG" >/dev/null && say "ok: target image pulls" || { say "FAIL: cannot pull $IMG"; exit 1; }
  [ "$(env_value CHATWOOT_IMAGE)" = "$IMG" ] && say "ok: proton.env already pins the target" \
    || say "TODO (you): set CHATWOOT_IMAGE=$IMG in $D/$ENVF, then --apply"
  say "rollback line to keep: CHATWOOT_IMAGE=$(img_ref proton-chatwoot-rails)"
  ;;
--apply)
  [ "$(env_value CHATWOOT_IMAGE)" = "$IMG" ] || { say "FAIL: set CHATWOOT_IMAGE=$IMG in $D/$ENVF first (you edit it)"; exit 1; }
  docker pull -q "$IMG" >/dev/null || { say "FAIL: cannot pull $IMG; nothing changed"; exit 1; }
  BK="$BK_ROOT/predeploy-chatwoot-$TAG-$(date -u +%Y%m%d-%H%M%S)"; mkdir -p "$BK"
  img_ref proton-chatwoot-rails > "$BK/rails-image"; img_ref proton-chatwoot-sidekiq > "$BK/sidekiq-image"
  BEFORE=$(others_snapshot); printf '%s\n' "$BEFORE" > "$BK/others"
  say "ok: backup in $BK (previous image $(tag_of "$(cat "$BK/rails-image")"))"
  say "ROLLBACK LINE: CHATWOOT_IMAGE=$(cat "$BK/rails-image")"
  recreate || { say "FAIL: compose up; see --rollback"; exit 1; }
  rails_healthy || { say "see --rollback"; exit 1; }
  sidekiq_running || { say "see --rollback"; exit 1; }
  [ "$(img_ref proton-chatwoot-rails)" = "$IMG" ] && [ "$(img_ref proton-chatwoot-sidekiq)" = "$IMG" ] \
    || { say "FAIL: rails/sidekiq not on $TAG"; state; exit 1; }
  others_unchanged "$BEFORE"
  state; say "DONE: proton Chatwoot on $TAG"
  ;;
--verify)
  state
  [ "$(img_ref proton-chatwoot-rails)" = "$IMG" ] && [ "$(img_ref proton-chatwoot-sidekiq)" = "$IMG" ] \
    && say "ok: rails + sidekiq on $TAG" || { say "FAIL: not on $TAG"; exit 1; }
  rails_healthy
  ;;
--rollback)
  BK=$(latest_bk); [ -n "$BK" ] || { say "FAIL: no backup for $TAG under $BK_ROOT"; exit 1; }
  PREV=$(cat "$BK/rails-image")
  [ "$(env_value CHATWOOT_IMAGE)" = "$PREV" ] || { say "FAIL: put CHATWOOT_IMAGE=$PREV back in $D/$ENVF first (you edit it)"; exit 1; }
  BEFORE=$(others_snapshot)
  recreate; rails_healthy; sidekiq_running
  [ "$(img_ref proton-chatwoot-rails)" = "$PREV" ] || { say "FAIL: rails not back on $(tag_of "$PREV")"; exit 1; }
  others_unchanged "$BEFORE"
  state; say "DONE: proton Chatwoot back on $(tag_of "$PREV")"
  ;;
*) say "usage: TAG=<tag> $0 --dry-run|--apply|--verify|--rollback"; exit 2 ;;
esac
