#!/usr/bin/env bash
# Proton: everything built for the PRONET feedback (MOM 10 Dec) in one go --
# Phases 1-5, the WhatsApp ladder code (E1), phone caller-ID denial, SLA as an
# Escalation Routing tab, the ladder duration input (#18) and the AI asking
# for the dealer (#20). One combined backend patch and one combined agent
# patch, both made from proton's base d2c668e2 to the dec-next tip, so no
# phase kit has to assume another phase's base:
#   rtk proxy git diff d2c668e2 <tip> -- backend/apps/backend/src \
#     ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > backend-dec-all.patch
#   rtk proxy git diff d2c668e2 <tip> -- agent/app \
#     ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > agent-dec-all.patch
#
# Layers, in this order (the Chatwoot image is a separate Cloud Build + pull,
# see docs/runbooks/proton-dec-all-deploy.md):
#   1. backend -- backend-dec-all.patch via proton_deploy_backend_patch.sh
#   2. agent   -- agent-dec-all.patch via proton_deploy_agent_patch.sh. The
#                 two never run apart (ruling R25: an old agent re-sends the
#                 dialog's first email round; the forward route assumes the
#                 reply-modes agent).
#   3. Caddy   -- /escalation/dialog/* and /escalation/team-reply/* (ONLY
#                 those: the rest of /escalation/* is service-to-service
#                 behind the shared key) on every @proton_backend matcher.
# Flags stay as they are; --apply prints the env lines for YOU to add.
#
# The Caddy, env and public-check helpers are the reviewed ones from
# proton_deploy_reply_modes.sh, sourced as a library (its `main` only runs
# when executed). That file must sit beside this one; it is not run.
#
# Copy to the VM /tmp, side by side:
#   proton_deploy_dec_all.sh  proton_deploy_reply_modes.sh
#   proton_deploy_backend_patch.sh  proton_deploy_agent_patch.sh
#   backend-dec-all.patch  agent-dec-all.patch
# then:
#   sudo bash /tmp/proton_deploy_dec_all.sh --dry-run     # read-only
#   sudo bash /tmp/proton_deploy_dec_all.sh --apply       # backend -> agent -> Caddy
#   sudo bash /tmp/proton_deploy_dec_all.sh --verify
#   (you) add the env lines to tenants/proton.env (edit in place)
#   sudo bash /tmp/proton_deploy_dec_all.sh --recreate    # backend + agent re-read proton.env
#   sudo bash /tmp/proton_deploy_dec_all.sh --rollback    # Caddy -> agent -> backend
#
# Backups: /backups/predeploy-{backend,agent}-dec-all,
# /backups/predeploy-caddy-dec-all-{dialog,team-reply}.
# Never writes tenants/proton.env or the compose file; never prints a secret.
set -euo pipefail
SRC="${DEPLOY_SRC_DIR:-/tmp}"
LIB="${REPLY_MODES_SCRIPT:-$SRC/proton_deploy_reply_modes.sh}"
[ -s "$LIB" ] || { echo "missing $LIB (the helper library; it sits beside this script)"; exit 1; }
# shellcheck source=/dev/null
. "$LIB"
# The route patterns (/escalation/dialog/*) are words, never file globs.
set -f

NAME=dec-all
BACKEND_SCRIPT="${BACKEND_SCRIPT:-$SRC/proton_deploy_backend_patch.sh}"
AGENT_SCRIPT="${AGENT_SCRIPT:-$SRC/proton_deploy_agent_patch.sh}"
BK_B="$BK_ROOT/predeploy-backend-$NAME"
BK_A="$BK_ROOT/predeploy-agent-$NAME"
ROUTES='/escalation/dialog/* /escalation/team-reply/*'
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"

# Point the library's single-route Caddy helpers at one route + its backup dir.
use_route() {
  local slug=${1#/escalation/}; slug=${slug%%/*}
  ROUTE=$1
  BK_C="$BK_ROOT/predeploy-caddy-$NAME-$slug"
}

# Flags this deploy adds or relies on, with the services that read them.
FLAGS_BACKEND="RBAC_ENABLED ESCALATE_DIALOG_ENABLED ESCALATION_HTML_EMAIL_ENABLED TEAM_REPLY_ENABLED TEAM_REPLY_FORWARD_ENABLED SLA_ALERT_CASE_LINK_ENABLED CUSTOMER360_NAME_SEARCH_ENABLED CONTACT_SUMMARY_ENABLED FAQ_TYPING_SUGGESTIONS_ENABLED ALERT_RULES_ENABLED PHONE_RECORDING_TRANSCRIPTION_ENABLED PHONE_TRANSCRIPT_BACKGROUND_TAG_ENABLED PHONE_KB_SINGLE_CAR_MODEL_ENABLED PHONE_KB_MERGED_ENABLED PHONE_CALLER_ID_DENIAL_ENABLED ESCALATION_WHATSAPP_ENABLED AI_ASK_DEALER_ENABLED"
FLAGS_AGENT="ESCALATION_REPLY_LINKING_ENABLED TEAM_REPLY_ENABLED TEAM_REPLY_FORWARD_ENABLED"
FLAGS_RAILS="EMAIL_THREAD_CLEANUP_ENABLED CUSTOMER_EMAIL_CASE_FOOTER_ENABLED CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED"
# Not secrets; their values decide what a tester sees.
SHOW_VALUES="DUPLICATE_DETECTION_KEYS INBOUND_ALERT_DEFAULT_CHANNELS PHONE_TRANSCRIPT_TRANSLATE_TO CASE_NOTE_MARKER CRM_PUBLIC_URL ESCALATION_REPLY_TO_TEMPLATE"

dec_env_report() {
  local n v
  say "-- env (tenants/proton.env file / running container; unset = code default)"
  for n in $FLAGS_BACKEND; do
    printf '  %-40s file=%-13s backend=%s\n' "$n" "$(flag_class "$n" "$(env_value "$n")")" \
      "$(flag_class "$n" "$(running_value proton-backend "$n")")"
  done
  for n in $FLAGS_AGENT; do
    printf '  %-40s file=%-13s agent=%s\n' "$n" "$(flag_class "$n" "$(env_value "$n")")" \
      "$(flag_class "$n" "$(running_value proton-agent "$n")")"
  done
  for n in $FLAGS_RAILS; do
    printf '  %-40s file=%-13s rails=%s\n' "$n" "$(flag_class "$n" "$(env_value "$n")")" \
      "$(flag_class "$n" "$(running_value proton-chatwoot-rails "$n")")"
  done
  for n in $SHOW_VALUES; do
    v=$(env_value "$n")
    printf '  %-40s %s\n' "$n" "${v:-<unset>}"
  done
  v=$(env_value WHATSAPP_TEMPLATE_SIDS_JSON)
  case "$v" in
    *pic_alert*|*ladder_reminder*) say "  WARN: WHATSAPP_TEMPLATE_SIDS_JSON has a pic_alert or ladder_reminder key: real WhatsApp templates go to PICs/dealers (pic_alert even with ESCALATION_WHATSAPP_ENABLED off). Remove those keys for safe testing.";;
    *) say "  ok: no pic_alert / ladder_reminder template SID set (no escalation WhatsApp can be sent)";;
  esac
}

dec_env_lines() {
  say "-- env lines for YOU to add to $D/$ENVF (edit in place, keep the file's inode)."
  say "   'All on, sending safe': every feature on; the ladder stays in dry run (Ladder tab);"
  say "   no WhatsApp template SID for pic_alert / ladder_reminder; reply-all forwarding waits"
  say "   for a first round trip (runbook)."
  cat <<'EOF'
     RBAC_ENABLED=true                            # skip if already true
     ESCALATE_DIALOG_ENABLED=true
     ESCALATION_HTML_EMAIL_ENABLED=true
     ESCALATION_REPLY_LINKING_ENABLED=true        # skip if already true
     ESCALATION_REPLY_TO_TEMPLATE=<your choice>   # skip if already set (team reply 409s without it)
     TEAM_REPLY_ENABLED=true
     # TEAM_REPLY_FORWARD_ENABLED=true            only after the first dealer round trip works
     SLA_ALERT_CASE_LINK_ENABLED=true
     CUSTOMER360_NAME_SEARCH_ENABLED=true
     CONTACT_SUMMARY_ENABLED=true
     FAQ_TYPING_SUGGESTIONS_ENABLED=true          # then toggle it on in Custom features
     ALERT_RULES_ENABLED=true
     INBOUND_ALERT_DEFAULT_CHANNELS=sound,desktop,toast
     DUPLICATE_DETECTION_KEYS=phone,plate
     PHONE_RECORDING_TRANSCRIPTION_ENABLED=true   # skip if already true
     PHONE_TRANSCRIPT_BACKGROUND_TAG_ENABLED=true
     PHONE_TRANSCRIPT_TRANSLATE_TO=en
     PHONE_KB_SINGLE_CAR_MODEL_ENABLED=true
     PHONE_CALLER_ID_DENIAL_ENABLED=true
     AI_ASK_DEALER_ENABLED=true
     EMAIL_THREAD_CLEANUP_ENABLED=true            # Rails: needs the compose line, then the rc29 image
     CUSTOMER_EMAIL_CASE_FOOTER_ENABLED=true      # Rails: exactly `true`
     # CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED=true   only after Gmail + Outlook keep the thread together
     # PHONE_KB_MERGED_ENABLED stays off (latency not measured)
     # ESCALATION_WHATSAPP_ENABLED stays off until Meta approves the templates
EOF
  say "   then: sudo bash $SELF --recreate"
}

backend_routes() {
  local r=0
  docker exec proton-backend python -c "
import json, sys, urllib.request
try:
    d = json.load(urllib.request.urlopen('http://127.0.0.1:8080/openapi.json', timeout=10))
except Exception:
    sys.exit(2)
paths = d.get('paths', {})
need = ['/escalation/dialog/{conversation_id}', '/escalation/team-reply/{conversation_id}']
missing = [p for p in need if p not in paths]
print('  missing: ' + ', '.join(missing) if missing else '  ok: dialog and team-reply routes served')
sys.exit(1 if missing else 0)" 2>/dev/null || r=$?
  case $r in
    0) return 0;;
    1) say "FAIL: backend is missing a route"; return 1;;
    *) say "NOTE: backend openapi.json unreadable; routes not checked"; return 0;;
  esac
}

# Each public route must be answered by the backend (JSON), never by Rails.
dec_public_check() {
  local p base url body code det host via fails=0
  base=$(crm_url) || return 1
  for p in /escalation/dialog/1 /escalation/team-reply/1/recipients; do
    url="$base$p"; body=$(mktemp); via=public
    code=$(curl -sS -m 20 -o "$body" -w '%{http_code}' "$url" 2>/dev/null || true)
    if [ -z "$code" ] || [ "$code" = 000 ]; then
      host=$(printf '%s' "$base" | sed -E 's#^https?://##; s#/.*$##; s#:[0-9]+$##')
      code=$(curl -sS -m 20 -H "Host: $host" -o "$body" -w '%{http_code}' "http://127.0.0.1$p" 2>/dev/null || true)
      via="local Caddy over http"
    fi
    det=$(json_detail "$body"); rm -f "$body"
    if [ -n "$det" ]; then say "ok: GET $p -> HTTP $code JSON from the backend (${det#JSON:}) via $via"
    else say "FAIL: GET $p -> HTTP ${code:-?} without JSON: Rails answered, the route is not reaching the backend"; fails=$((fails + 1)); fi
  done
  [ "$fails" = 0 ]
}

dec_caddy_state() {
  local r n fails=0 ct cp
  ct=$(caddy_container); cp=$(caddy_path "$ct")
  for r in $ROUTES; do
    n=$(grep -cE "^[[:space:]]*@proton_backend[[:space:]]+path[[:space:]].*[[:space:]]${r//\*/\\*}([[:space:]]|\$)" "$D/$VHOST" || true)
    say "  @proton_backend matchers routing $r: $n of $(grep -cE '^[[:space:]]*@proton_backend[[:space:]]' "$D/$VHOST" || true)"
    [ "$n" -gt 0 ] || fails=$((fails + 1))
  done
  caddy_same "$ct" "$cp" && say "ok: $ct sees the host's vhost" || { say "FAIL: $ct sees a different vhost"; fails=$((fails + 1)); }
  [ "$fails" = 0 ]
}

dec_apply_exit_report() {
  local rc=$1 r any=0
  [ "$rc" = 0 ] && return 0
  say ""; say "==> APPLY FAILED (exit $rc)"
  [ -e "$BK_B/applied" ] && { say "  backend: applied ($(docker inspect -f '{{.Config.Image}}' proton-backend 2>/dev/null || echo ?))"; any=1; }
  [ -e "$BK_A/applied" ] && { say "  agent: applied ($(docker inspect -f '{{.Config.Image}}' proton-agent 2>/dev/null || echo ?))"; any=1; }
  for r in $ROUTES; do use_route "$r"; [ -e "$BK_C/applied" ] && { say "  caddy: $r routed"; any=1; }; done
  [ "$any" = 1 ] || say "  marked applied: none"
  say "  next: sudo bash $SELF --rollback (the backend must not run without the agent), or fix and re-run --apply"
}

dec_main() {
  local mode="${1:---dry-run}" fails=0 r
  cd "$D"
  RAILS_VARS="$FLAGS_RAILS"
  case "$mode" in
  --dry-run)
    say "==> DRY RUN (nothing changes)"
    need_files || exit 1
    dec_env_report; compose_check
    say "-- backend (NAME=$NAME)"; backend --dry-run || fails=$((fails + 1))
    say "-- agent (NAME=$NAME)"; agent --dry-run || fails=$((fails + 1))
    for r in $ROUTES; do use_route "$r"; caddy_dry_run || fails=$((fails + 1)); done
    forward_check || fails=$((fails + 1))
    dec_env_lines
    [ "$fails" = 0 ] && say "==> dry-run complete: all three layers would apply" \
      || { say "==> dry-run found $fails problem(s); fix before --apply"; exit 1; };;
  --apply)
    trap 'dec_apply_exit_report $?' EXIT
    need_files || exit 1
    for c in proton-backend proton-agent "$(caddy_container)"; do
      [ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" = true ] || { say "FAIL: $c is not running; nothing changed"; exit 1; }
    done
    say "-- pre-flight (nothing changes)"
    if [ -e "$BK_A/applied" ]; then say "ok: agent already applied"; else agent --dry-run; fi
    for r in $ROUTES; do use_route "$r"; caddy_preflight; done
    say "-- 1/3 backend (NAME=$NAME)"
    if [ -e "$BK_B/applied" ]; then say "ok: backend already applied, skipping"; else backend --apply; fi
    say "-- 2/3 agent (NAME=$NAME)"
    if [ -e "$BK_A/applied" ]; then say "ok: agent already applied, skipping"; else agent --apply; fi
    agent_check
    for r in $ROUTES; do use_route "$r"; caddy_apply; done
    say "-- check: both public routes reach the backend"
    dec_public_check
    forward_check
    compose_check
    dec_env_lines
    say "==> APPLY DONE (rollback: sudo bash $SELF --rollback)";;
  --verify)
    say "-- backend"; if [ -e "$BK_B/applied" ]; then backend --verify || fails=$((fails + 1)); else say "  (not applied)"; fails=$((fails + 1)); fi
    backend_routes || fails=$((fails + 1))
    say "-- agent"; if [ -e "$BK_A/applied" ]; then agent --verify || fails=$((fails + 1)); else say "  (not applied)"; fails=$((fails + 1)); fi
    agent_check || fails=$((fails + 1))
    say "-- Caddy"; dec_caddy_state || fails=$((fails + 1))
    say "-- public routes"; dec_public_check || fails=$((fails + 1))
    forward_check || fails=$((fails + 1))
    dec_env_report; compose_check
    [ "$fails" = 0 ] && say "==> VERIFY OK" || { say "==> VERIFY: $fails problem(s)"; exit 1; };;
  --recreate)
    say "-- agent check (the backend must never run beside an unpatched agent)"
    agent_check || { say "FAIL: proton-agent does not run the dec-all agent; nothing changed."
                     say "  put it back: sudo NAME=$NAME bash $AGENT_SCRIPT --rollback && sudo NAME=$NAME bash $AGENT_SCRIPT --apply"; exit 1; }
    say "-- backend re-created on its running image (re-reads $ENVF)"; backend --recreate
    say "-- agent re-created on its running image (re-reads $ENVF)"; agent --recreate
    dec_env_report
    say "==> RECREATE DONE (never 'compose up agent': that starts default's image)";;
  --rollback)
    say "==> ROLLBACK (Caddy -> agent -> backend)"
    for r in /escalation/team-reply/* /escalation/dialog/*; do use_route "$r"; caddy_rollback; done
    say "-- agent"
    if [ -e "$BK_A/applied" ]; then agent --rollback; else say "ok: agent not applied, nothing to roll back"; fi
    say "-- backend"
    if [ -e "$BK_B/applied" ]; then backend --rollback; else say "ok: backend not applied, nothing to roll back"; fi
    say "NOTE: the old images ignore the new flags; set them to false in $ENVF anyway so a later re-deploy starts off."
    say "==> ROLLBACK DONE";;
  *) say "usage: $0 --dry-run|--apply|--verify|--recreate|--rollback"; exit 2;;
  esac
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then dec_main "$@"; fi
