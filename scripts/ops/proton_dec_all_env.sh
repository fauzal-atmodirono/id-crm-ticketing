#!/usr/bin/env bash
# dec-all, step 4 + 6 of docs/runbooks/proton-dec-all-deploy.md, for a person
# to run (never an agent: it edits tenants/proton.env).
#   - adds the three Rails passthrough lines under x-chatwoot-env (if missing)
#   - sets the "all on, sending safe" flags: a KEY= line already there for one
#     of these keys is replaced (so an old =false is switched on), others are
#     added; no other line is touched
#   - points CHATWOOT_IMAGE at the rc29 image
# Both files are backed up first and rewritten in place (inode kept).
# Prints key names only, never a value from proton.env.
#   sudo bash /tmp/proton_dec_all_env.sh            # show what would change
#   sudo bash /tmp/proton_dec_all_env.sh --apply
set -euo pipefail
D="${PLATFORM_DEPLOY_DIR:-/opt/platform/deploy}"
BK="${DEPLOY_BACKUP_ROOT:-/backups}/predeploy-env-dec-all"
ENVF="$D/tenants/proton.env"; COMPOSE="$D/docker-compose.tenant.yml"
IMAGE=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:v4.15.1-custom-rc29
APPLY=0; [ "${1:-}" = --apply ] && APPLY=1
RAILS="EMAIL_THREAD_CLEANUP_ENABLED CUSTOMER_EMAIL_CASE_FOOTER_ENABLED CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED"
FLAGS="ESCALATE_DIALOG_ENABLED=true
ESCALATION_HTML_EMAIL_ENABLED=true
TEAM_REPLY_ENABLED=true
SLA_ALERT_CASE_LINK_ENABLED=true
CUSTOMER360_NAME_SEARCH_ENABLED=true
CONTACT_SUMMARY_ENABLED=true
FAQ_TYPING_SUGGESTIONS_ENABLED=true
ALERT_RULES_ENABLED=true
INBOUND_ALERT_DEFAULT_CHANNELS=sound,desktop,toast
DUPLICATE_DETECTION_KEYS=phone,plate
PHONE_TRANSCRIPT_BACKGROUND_TAG_ENABLED=true
PHONE_TRANSCRIPT_TRANSLATE_TO=en
PHONE_KB_SINGLE_CAR_MODEL_ENABLED=true
PHONE_CALLER_ID_DENIAL_ENABLED=true
PHONE_CALLER_CONTEXT_ENABLED=true
AI_ASK_DEALER_ENABLED=true
EMAIL_THREAD_CLEANUP_ENABLED=true
CUSTOMER_EMAIL_CASE_FOOTER_ENABLED=true
CRM_PUBLIC_URL=https://proton.crm.34-50-103-151.nip.io"

say() { printf '%s\n' "$*"; }
grep -q '^x-chatwoot-env:' "$COMPOSE" || { say "FAIL: no x-chatwoot-env: block in $COMPOSE"; exit 1; }

# --- compose: lines to insert right after "x-chatwoot-env: ..."
add_c=""
for n in $RAILS; do
  awk -v n="$n" '/^x-chatwoot-env:/{f=1;next} f&&/^[^ #]/{f=0} f&&$1==n":"{x=1} END{exit !x}' "$COMPOSE" \
    && say "compose: $n already passed through" \
    || { add_c="$add_c  $n: \${$n:-false}
"; say "compose: + $n"; }
done

# --- env: only keys not present yet
add_e=""; keys="CHATWOOT_IMAGE"
while IFS= read -r line; do
  k=${line%%=*}; keys="$keys|$k"; add_e="$add_e$line
"
  if grep -qE "^$k=" "$ENVF"; then say "env: ~ $k (replaced)"; else say "env: + $k"; fi
done <<< "$FLAGS"
grep -qE '^CHATWOOT_IMAGE=' "$ENVF" && say "env: CHATWOOT_IMAGE -> ...:v4.15.1-custom-rc29 (replaced)" \
  || say "env: + CHATWOOT_IMAGE (rc29)"

[ "$APPLY" = 1 ] || { say "==> nothing changed (re-run with --apply)"; exit 0; }

mkdir -p "$BK"; chmod 700 "$BK"
[ -e "$BK/proton.env" ] || cp -p "$ENVF" "$BK/proton.env"
[ -e "$BK/docker-compose.tenant.yml" ] || cp -p "$COMPOSE" "$BK/docker-compose.tenant.yml"
say "backups: $BK (first run's copy is kept)"

tmp=$(mktemp)
if [ -n "$add_c" ]; then
  ADD="$add_c" awk '{print} /^x-chatwoot-env:/{printf "%s", ENVIRON["ADD"]}' "$COMPOSE" > "$tmp"
  cat "$tmp" > "$COMPOSE"
fi
{
  grep -vE "^(# dec-all |($keys)=)" "$ENVF" | cat -s || true
  printf '\n# dec-all %s (all on, sending safe)\n' "$(date +%F)"
  printf '%s' "$add_e"
  printf 'CHATWOOT_IMAGE=%s\n' "$IMAGE"
} > "$tmp"
cat "$tmp" > "$ENVF"; rm -f "$tmp"
docker compose -p proton -f "$COMPOSE" --env-file "$ENVF" config -q && say "ok: compose config parses with the new env"
say "==> done. Rollback: cat $BK/proton.env > $ENVF; cat $BK/docker-compose.tenant.yml > $COMPOSE"
