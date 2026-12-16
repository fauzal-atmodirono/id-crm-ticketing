#!/usr/bin/env bash
# Proton: WhatsApp ladder reminders (E1). One backend layer, flags off:
#   backend -- backend-whatsapp-ladder.patch via proton_deploy_backend_patch.sh
#              (NAME=whatsapp-ladder): ladder steps with a "channels" list, the
#              guarded WhatsApp template sender, several WhatsApp numbers per PIC
#              and per dealer role, the PIC round WhatsApp. The E1 legs send
#              nothing until ESCALATION_WHATSAPP_ENABLED=true and their template
#              key is set. EXCEPTION: the AI escalation path sends the pic_alert
#              template as soon as that key is set, flag and dry run aside.
# The other half is the Chatwoot image (fork patch 0129, the Escalation Routing
# drawers): a Cloud Build + pull, see docs/runbooks/proton-whatsapp-ladder-deploy.md.
# No agent change and no Caddy route (/admin/escalation/* is already routed).
# The layer patches what proton runs TODAY (the VM source lags dev-yuda: hunks
# only, never whole files).
#
# Copy to the VM /tmp, all three files side by side:
#   proton_deploy_whatsapp_ladder.sh  proton_deploy_backend_patch.sh
#   backend-whatsapp-ladder.patch
# then, in this order:
#   sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --dry-run    # read-only: env report + patch --check
#   sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --apply      # backend layer, flags still off
#   sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --verify     # files present, modules import
#   (you) edit the env lines into tenants/proton.env (in place)
#   sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --recreate   # backend re-reads proton.env ON ITS image
#   sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --rollback   # back to the pre-whatsapp-ladder image
#
# Backup: /backups/predeploy-backend-whatsapp-ladder (patch, script, applied
# marker, patched.tgz); image platform-backend:pre-whatsapp-ladder.
#
# Never writes tenants/proton.env (you edit it). No secret value is ever
# printed: flags are reported as true/false, Twilio values and the steps JSON
# as set/unset, and WHATSAPP_TEMPLATE_SIDS_JSON only as whether the keys
# pic_alert and ladder_reminder are present (parsed inside python3, values
# never printed).
#
# Overrides (tests, or a host the script cannot derive): PLATFORM_DEPLOY_DIR,
# DEPLOY_BACKUP_ROOT, DEPLOY_SRC_DIR, BACKEND_SCRIPT.
set -euo pipefail
NAME=whatsapp-ladder
D="${PLATFORM_DEPLOY_DIR:-/opt/platform/deploy}"
BK_ROOT="${DEPLOY_BACKUP_ROOT:-/backups}"
SRC="${DEPLOY_SRC_DIR:-/tmp}"
BACKEND_SCRIPT="${BACKEND_SCRIPT:-$SRC/proton_deploy_backend_patch.sh}"
BK_B="$BK_ROOT/predeploy-backend-$NAME"
ENVF=tenants/proton.env
# Modules the patch adds; --verify checks the files and imports them.
NEW_MODULES="escalation_whatsapp whatsapp_numbers"

say() { printf '%s\n' "$*"; }
env_value() {
  local line; line=$(grep -E "^$1=" "$D/$ENVF" 2>/dev/null | tail -1 || true)
  line=${line#*=}; line=${line%\"}; line=${line#\"}; line=${line%\'}; line=${line#\'}
  printf '%s' "$line"
}
classify() {  # $1 = bool|val, $2 = value -> true|false|set|unset|not-a-boolean
  local v; v=$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')
  [ -n "$v" ] || { say unset; return; }
  [ "$1" = val ] && { say set; return; }
  case "$v" in true|1|yes|on) say true;; false|0|no|off) say false;; *) say not-a-boolean;; esac
}
is_true() { [ "$(classify bool "$(env_value "$1")")" = true ]; }
is_set() { [ -n "$(env_value "$1")" ]; }
# present|missing for one key of the template map. The value goes in through
# the environment and only presence is printed.
sid_key() {
  SIDS="$(env_value WHATSAPP_TEMPLATE_SIDS_JSON)" python3 -c '
import json, os, sys
try:
    m = json.loads(os.environ.get("SIDS") or "{}")
except Exception:
    m = {}
k = sys.argv[1]
print("present" if isinstance(m, dict) and m.get(k) else "missing")' "$1"
}

env_report() {
  local n
  say "-- env (tenants/proton.env; unset = code default)"
  for n in ESCALATION_WHATSAPP_ENABLED ESCALATE_DIALOG_ENABLED ESCALATION_POLICY_ENABLED ESCALATION_POLICY_DRY_RUN; do
    printf '  %-34s %s\n' "$n" "$(classify bool "$(env_value "$n")")"
  done
  for n in ESCALATION_POLICY_STEPS_JSON TWILIO_ACCOUNT_SID TWILIO_AUTH_TOKEN TWILIO_WHATSAPP_NUMBER; do
    printf '  %-34s %s\n' "$n" "$(classify val "$(env_value "$n")")"
  done
  say "  WHATSAPP_TEMPLATE_SIDS_JSON: pic_alert=$(sid_key pic_alert) ladder_reminder=$(sid_key ladder_reminder)"
}
env_warnings() {
  local n
  warn() { say "  WARN: $*"; }
  if is_true ESCALATION_WHATSAPP_ENABLED; then
    if [ "$(sid_key ladder_reminder)" = missing ]; then
      warn "ESCALATION_WHATSAPP_ENABLED is true but ladder_reminder is missing from WHATSAPP_TEMPLATE_SIDS_JSON: WhatsApp legs will log no_template and skip"
    fi
    # pic_alert is added only when the PIC leg goes live (it also switches the AI path on at once).
    if [ "$(sid_key pic_alert)" = missing ] && [ "$(classify bool "$(env_value ESCALATION_POLICY_DRY_RUN)")" = false ]; then
      warn "ESCALATION_POLICY_DRY_RUN is false but pic_alert is missing from WHATSAPP_TEMPLATE_SIDS_JSON: WhatsApp legs will log no_template and skip"
    fi
    for n in TWILIO_ACCOUNT_SID TWILIO_AUTH_TOKEN TWILIO_WHATSAPP_NUMBER; do
      is_set "$n" || warn "ESCALATION_WHATSAPP_ENABLED is true but $n is unset: nothing can be sent"
    done
    if ! is_true ESCALATE_DIALOG_ENABLED; then
      warn "ESCALATION_WHATSAPP_ENABLED is true but ESCALATE_DIALOG_ENABLED is false: the PIC leg never runs"
    fi
    if [ "$(classify bool "$(env_value ESCALATION_POLICY_DRY_RUN)")" = false ]; then
      warn "ESCALATION_POLICY_DRY_RUN=false with WhatsApp on: PIC WhatsApp sends live now"
    fi
  fi
  # The kit cannot read the Ladder page's stored dry-run state; the env value
  # is only the fallback when the page has none, so say what is unknown.
  if is_true ESCALATION_POLICY_ENABLED && [ "$(classify bool "$(env_value ESCALATION_POLICY_DRY_RUN)")" != false ]; then
    warn "ESCALATION_POLICY_DRY_RUN is true (or unset) and the Ladder page's stored dry-run state is unknown to this report: if the email ladder is live today, set the Ladder page to Live BEFORE relying on this env value, or the email reminders pause too (runbook step 0)"
  fi
  if is_set ESCALATION_POLICY_STEPS_JSON && ! env_value ESCALATION_POLICY_STEPS_JSON | grep -q '"whatsapp"'; then
    warn 'ESCALATION_POLICY_STEPS_JSON is set but has no "whatsapp" channel: the ladder sends none'
  fi
  return 0
}
env_lines() {
  say "-- you: set these in $ENVF (edit in place, sudo nano; never sed -i), then --recreate. Placeholders only:"
  say '     WHATSAPP_TEMPLATE_SIDS_JSON gains "ladder_reminder": "<content SID>" (keep the keys already there)'
  say '       "pic_alert" is added LATER, when the PIC leg goes live: it also turns on the AI escalation path WhatsApp at once, flag and dry run aside'
  say "     ESCALATE_DIALOG_ENABLED=true          (the PIC leg runs only with it)"
  say "     ESCALATION_WHATSAPP_ENABLED=true"
  say "     ESCALATION_POLICY_DRY_RUN=true        (stays true first; false only after the dry-run week)"
  say "     ESCALATION_POLICY_STEPS_JSON=<one line of contracts/ladder_steps_whatsapp.json>"
}

need_files() {
  local f ok=0
  for f in "$BACKEND_SCRIPT" "$SRC/backend-$NAME.patch"; do
    [ -s "$f" ] || { say "missing $f"; ok=1; }
  done
  return $ok
}
backend() { NAME=$NAME bash "$BACKEND_SCRIPT" "$@"; }
pkg_dir() { docker exec proton-backend python -c "import chatbot,os;print(os.path.dirname(chatbot.__file__))"; }
verify_modules() {
  local pk m ok=0; pk=$(pkg_dir)
  for m in $NEW_MODULES; do
    if docker exec proton-backend test -f "$pk/features/chat/$m.py"; then say "  ok : features/chat/$m.py"
    else say "  MISSING: features/chat/$m.py"; ok=1; fi
  done
  docker exec proton-backend python -c "import chatbot.features.chat.escalation_whatsapp, chatbot.features.chat.whatsapp_numbers" \
    && say "  imports: escalation_whatsapp, whatsapp_numbers" || { say "  IMPORT FAIL: new modules"; ok=1; }
  return $ok
}

main() {
  local mode="${1:---dry-run}" fails=0
  cd "$D"
  case "$mode" in
  --dry-run)
    say "==> DRY RUN (nothing changes)"
    need_files || exit 1
    env_report; env_warnings
    say "-- backend (NAME=$NAME)"; backend --dry-run || fails=$((fails + 1))
    [ -e "$BK_B/applied" ] && say "NOTE: backend already applied (marker $BK_B/applied)"
    env_lines
    [ "$fails" = 0 ] && say "==> dry-run complete: the backend layer would apply" \
      || { say "==> dry-run found $fails problem(s); fix before --apply"; exit 1; };;
  --apply)
    need_files || exit 1
    [ "$(docker inspect -f '{{.State.Running}}' proton-backend 2>/dev/null)" = true ] || { say "FAIL: proton-backend is not running; nothing changed"; exit 1; }
    say "-- backend (NAME=$NAME)"
    if [ -e "$BK_B/applied" ]; then say "ok: backend already applied (marker $BK_B/applied), skipping"; else backend --apply; fi
    env_report; env_warnings; env_lines
    say "==> APPLY DONE (backend $BK_B; flags still off; rollback: --rollback)";;
  --verify)
    say "-- backend"
    if [ -e "$BK_B/applied" ]; then backend --verify || fails=$((fails + 1)); else say "  (not applied)"; fails=$((fails + 1)); fi
    verify_modules || fails=$((fails + 1))
    [ "$fails" = 0 ] && say "==> VERIFY OK" || { say "==> VERIFY: $fails problem(s)"; exit 1; };;
  --recreate)
    # The backend script's --recreate keeps proton's own image; a plain
    # `compose up backend` would start platform-backend:latest (default's).
    say "-- backend re-created on its running image (re-reads $ENVF)"
    backend --recreate
    env_report; env_warnings
    say "==> RECREATE DONE";;
  --rollback)
    say "==> ROLLBACK"
    if [ -e "$BK_B/applied" ]; then backend --rollback; else say "ok: backend not applied (no $BK_B/applied), nothing to roll back"; fi
    say "NOTE: the old image ignores these flags; set ESCALATION_WHATSAPP_ENABLED=false in $ENVF anyway so a later re-deploy starts off."
    say "==> ROLLBACK DONE";;
  *) say "usage: $0 --dry-run|--apply|--verify|--recreate|--rollback"; exit 2;;
  esac
}
# Sourced by the test: define the functions, run nothing.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then main "$@"; fi
