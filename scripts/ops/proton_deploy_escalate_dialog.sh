#!/usr/bin/env bash
# Proton: the Escalate dialog (escalation rework Phase 1, Tasks 1-10), in
# three layers that ship together, in this order:
#   1. backend  -- backend-escalate-dialog.patch via proton_deploy_backend_patch.sh
#                  (NAME=escalate-dialog): HTML escalation email, notified-targets
#                  record, GET/POST /escalation/dialog/{id}. Flags stay off.
#   2. agent    -- agent-escalate-dialog.patch via proton_deploy_agent_patch.sh
#                  (NAME=escalate-dialog): the label path reads the record, so a
#                  dialog round's own label echoes never email anyone twice
#                  (ruling R25: with today's agent the dialog's FIRST round
#                  re-sends to everyone), and the AI's suggested department is
#                  stored for the dialog's "AI suggests" badge.
#   3. Caddy    -- /escalation/dialog/* (and ONLY that: the rest of /escalation/*
#                  is service-to-service behind the shared key) added to every
#                  @proton_backend matcher in caddy/tenants/proton.caddy, so the
#                  CRM's Escalate button reaches the backend instead of Rails.
# Each layer patches what proton runs TODAY (the VM source lags dev-yuda: hunks
# only, never whole files) and keeps its own backup and rollback.
#
# Copy to the VM /tmp, all five files side by side:
#   proton_deploy_escalate_dialog.sh  proton_deploy_backend_patch.sh
#   proton_deploy_agent_patch.sh      backend-escalate-dialog.patch
#   agent-escalate-dialog.patch
# then (runbook: docs/runbooks/proton-escalate-dialog-deploy.md):
#   sudo bash /tmp/proton_deploy_escalate_dialog.sh --dry-run    # read-only: env report, patch --check x2, Caddy diff
#   sudo bash /tmp/proton_deploy_escalate_dialog.sh --apply      # pre-flight, then backend -> agent -> Caddy, flags still off
#     (stopped part-way? it prints the layers marked applied: --rollback now, or fix and re-run --apply)
#   sudo bash /tmp/proton_deploy_escalate_dialog.sh --verify     # files, imports, route, Caddy, public JSON
#   (you) add the env lines --apply prints to tenants/proton.env (edit in place)
#   sudo bash /tmp/proton_deploy_escalate_dialog.sh --recreate   # backend re-reads proton.env on ITS image
#     (refuses while ESCALATE_DIALOG_ENABLED=true and proton-agent fails the agent check)
#   agent setting changed? sudo NAME=escalate-dialog bash /tmp/proton_deploy_agent_patch.sh --recreate
#     (never `docker compose ... up agent`: that starts platform-agent:latest, default's image)
#   sudo bash /tmp/proton_deploy_escalate_dialog.sh --rollback   # Caddy -> agent -> backend
#
# Backups: /backups/predeploy-backend-escalate-dialog (backend script),
# /backups/predeploy-agent-escalate-dialog (agent script),
# /backups/predeploy-caddy-escalate-dialog (vhost copy + this script).
#
# The vhost is bind-mounted into the Caddy container. `sed -i` would write a
# NEW inode that a single-file bind mount never sees, while `caddy validate`
# and `caddy reload` happily read the stale copy and report success. So the
# new text is built in a temp file and written INTO the same inode
# (`cat tmp > vhost`), and the container's copy is compared byte for byte with
# the host's before validate + reload. A failed validate or reload puts the
# backup back the same way.
#
# Never writes tenants/proton.env (you edit it; this prints the lines). No
# secret value is ever printed: env values are reported as true/false/set/
# unset, except the non-secret ones the runbook asks for (CRM_PUBLIC_URL,
# REPORTING_TIMEZONE, SMTP_FROM, ESCALATION_REPLY_TO_TEMPLATE,
# ESCALATION_ATTACHMENT_BUDGET_BYTES). Vhost diffs are shown with password
# hashes redacted.
#
# Overrides (tests, or a host the script cannot derive): PLATFORM_DEPLOY_DIR,
# DEPLOY_BACKUP_ROOT, DEPLOY_SRC_DIR, BACKEND_SCRIPT, AGENT_SCRIPT,
# CADDY_CONTAINER, CRM_URL (e.g. https://proton.crm.<ip>.nip.io).
set -euo pipefail
NAME=escalate-dialog
D="${PLATFORM_DEPLOY_DIR:-/opt/platform/deploy}"
BK_ROOT="${DEPLOY_BACKUP_ROOT:-/backups}"
SRC="${DEPLOY_SRC_DIR:-/tmp}"
BACKEND_SCRIPT="${BACKEND_SCRIPT:-$SRC/proton_deploy_backend_patch.sh}"
AGENT_SCRIPT="${AGENT_SCRIPT:-$SRC/proton_deploy_agent_patch.sh}"
BK_B="$BK_ROOT/predeploy-backend-$NAME"
BK_A="$BK_ROOT/predeploy-agent-$NAME"
BK_C="$BK_ROOT/predeploy-caddy-$NAME"
VHOST=caddy/tenants/proton.caddy
ROUTE='/escalation/dialog/*'
ENVF=tenants/proton.env
INFRA_PROJECT=platform-infra
DISABLED_DETAIL='Escalate dialog is disabled (ESCALATE_DIALOG_ENABLED=false)'
DIALOG_PATH='/escalation/dialog/{conversation_id}'

say() { printf '%s\n' "$*"; }
# Password hashes (bcrypt, or base64 of one) never reach the terminal.
redact() { sed -E 's/\$2[abxy]?\$[0-9]{2}\$[./A-Za-z0-9]{53}/<redacted>/g; s/[A-Za-z0-9+\/]{40,}={0,2}/<redacted>/g'; }
inode_of() { ls -di "$1" | awk '{print $1}'; }

# ---- Caddy: the vhost edit (pure; sourced by scripts/ops/tests) -------------

# Print $1 with ROUTE appended to every `@proton_backend path ...` line that
# lacks it. Fails (message on stderr, exit 3/4/5) when the file has no such
# line, a @proton_backend matcher in another form (block or multi-line: edit
# by hand), or a matcher that already routes all of /escalation publicly.
caddy_add_route() {
  awk -v route="$ROUTE" '
    function has(tok,   i, n, f) {
      n = split($0, f, /[ \t]+/)
      for (i = 1; i <= n; i++) if (f[i] == tok) return 1
      return 0
    }
    function wide(   i, n, f) {
      n = split($0, f, /[ \t]+/)
      for (i = 1; i <= n; i++) if (f[i] ~ /^\/escalation(\/|\*|\/\*)?$/) return 1
      return 0
    }
    /^[ \t]*@proton_backend([ \t{]|$)/ {
      if ($0 !~ /^[ \t]*@proton_backend[ \t]+path[ \t]+[^{]*$/) {
        bad = bad "  line " NR ": " $0 "\n"
      } else {
        found++
        if (wide()) widen = widen "  line " NR "\n"
        if (!has(route)) {
          line = $0
          c = index(line, " #")
          if (c > 0) {
            $0 = substr(line, 1, c - 1) " " route substr(line, c)
          } else {
            sub(/[ \t\r]+$/, "", line)
            $0 = line " " route
          }
        }
      }
    }
    { print }
    END {
      if (bad != "") { printf "FAIL: @proton_backend in a form this script does not edit (do it by hand):\n%s", bad > "/dev/stderr"; exit 4 }
      if (widen != "") { printf "FAIL: a @proton_backend matcher already routes all of /escalation publicly; that exposes the service-to-service routes, fix it by hand first:\n%s", widen > "/dev/stderr"; exit 5 }
      if (!found) { print "FAIL: no `@proton_backend path ...` line in the vhost" > "/dev/stderr"; exit 3 }
    }
  ' "$1"
}

# Write file $1's bytes INTO target $2 (same inode: what a bind mount sees).
write_in_place() { cat "$1" > "$2"; }

# The Caddy container and where it sees the proton vhost.
caddy_container() {
  if [ -n "${CADDY_CONTAINER:-}" ]; then say "$CADDY_CONTAINER"; return 0; fi
  local n
  n=$(docker ps --filter "label=com.docker.compose.project=$INFRA_PROJECT" \
        --filter label=com.docker.compose.service=caddy --format '{{.Names}}' 2>/dev/null | head -1 || true)
  say "${n:-platform-infra-caddy-1}"
}
caddy_path() {
  local p
  p=$(docker inspect -f '{{range .Mounts}}{{println .Source .Destination}}{{end}}' "$1" 2>/dev/null \
      | awk -v dir="$D/caddy/tenants" -v file="$D/$VHOST" \
          '$1 == file {print $2; exit} $1 == dir {print $2 "/proton.caddy"; exit}' || true)
  say "${p:-/etc/caddy/tenants/proton.caddy}"
}
# Host file and the container's view are the same bytes (retries: a
# directory mount shows a write at once; a detached file mount never does).
caddy_same() {
  local h c i
  h=$(sha256sum < "$D/$VHOST" | cut -d' ' -f1)
  for i in 1 2 3; do
    c=$(docker exec "$1" sha256sum "$2" 2>/dev/null | cut -d' ' -f1 || true)
    [ -n "$c" ] && [ "$h" = "$c" ] && return 0
    [ "$i" = 3 ] || sleep "${CADDY_SAME_SLEEP:-1}"
  done
  return 1
}
caddy_mtimes() {
  say "  host mtime:      $(stat -c %y "$D/$VHOST" 2>/dev/null || echo '?')"
  say "  container mtime: $(docker exec "$1" stat -c %y "$2" 2>/dev/null || echo '?')"
}
caddy_validate() {
  local out
  out=$(docker exec "$1" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile 2>&1) && return 0
  printf '%s\n' "$out" | grep -i 'error' | tail -3 | cut -c1-200 | redact | sed 's/^/  /'
  return 1
}
caddy_reload() {
  local out
  out=$(docker exec "$1" caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile 2>&1) && return 0
  printf '%s\n' "$out" | grep -i 'error' | tail -3 | cut -c1-200 | redact | sed 's/^/  /'
  return 1
}
# Validate the EDITED config without touching the live one: a scratch copy of
# the Caddyfile and every tenant vhost in the container's /tmp (removed after).
# The unchanged copy is validated first; if even that fails, the scratch
# method says nothing and --apply's in-place validate is the real test.
caddy_scratch_validate() {
  local ct="$1" new="$2" dir r=0
  dir=$(docker exec "$ct" mktemp -d 2>/dev/null) || { say "  scratch validate: could not make a temp dir in $ct (skipped)"; return 0; }
  if ! docker exec "$ct" sh -c "mkdir -p '$dir/tenants' && cp /etc/caddy/Caddyfile '$dir/' && cp /etc/caddy/tenants/*.caddy '$dir/tenants/'" 2>/dev/null; then
    say "  scratch validate: could not copy the config (skipped)"
  elif ! docker exec "$ct" caddy validate --config "$dir/Caddyfile" --adapter caddyfile >/dev/null 2>&1; then
    say "  scratch validate: inconclusive (the UNCHANGED scratch copy does not validate); --apply validates in place"
  elif docker exec -i "$ct" sh -c "cat > '$dir/tenants/proton.caddy'" < "$new" \
       && docker exec "$ct" caddy validate --config "$dir/Caddyfile" --adapter caddyfile >/dev/null 2>&1; then
    say "ok: the edited config validates (scratch copy in $ct:$dir, removed)"
  else
    say "FAIL: the edited config does NOT validate (scratch copy)"; r=1
  fi
  docker exec "$ct" rm -rf "$dir" >/dev/null 2>&1 || true
  return $r
}

caddy_dry_run() {
  local ct cp new rc=0
  say "-- Caddy ($VHOST)"
  [ -f "$D/$VHOST" ] || { say "FAIL: $D/$VHOST not found"; return 1; }
  ct=$(caddy_container); cp=$(caddy_path "$ct")
  say "  container $ct sees it at $cp"
  if caddy_same "$ct" "$cp"; then say "ok: host and container copies are identical"
  else say "FAIL: the container's copy differs from the host's (bind mount detached?)"; caddy_mtimes "$ct" "$cp"; rc=1; fi
  new=$(mktemp)
  if ! caddy_add_route "$D/$VHOST" > "$new"; then rm -f "$new"; return 1; fi
  if cmp -s "$new" "$D/$VHOST"; then
    say "ok: every @proton_backend matcher already routes $ROUTE (nothing to change)"
  else
    say "  would change (password hashes redacted):"
    diff -U0 "$D/$VHOST" "$new" | grep -E '^[-+][^-+]' | redact | sed 's/^/    /' || true
    caddy_scratch_validate "$ct" "$new" || rc=1
  fi
  rm -f "$new"
  return $rc
}

# --apply's pre-flight for the Caddy step, run BEFORE any layer changes: the
# container sees the host's vhost, the edit is one this script makes (exit
# 3/4/5 otherwise) and, when there is an edit, a scratch copy validates. A
# refusal here must not happen after the backend is already live.
caddy_preflight() {
  local ct cp new rc=0
  [ -f "$D/$VHOST" ] || { say "FAIL: $D/$VHOST not found"; return 1; }
  ct=$(caddy_container); cp=$(caddy_path "$ct")
  if ! caddy_same "$ct" "$cp"; then
    say "FAIL: $ct does not see $D/$VHOST as it is on the host (bind mount detached?)"
    caddy_mtimes "$ct" "$cp"
    say "  fix: docker restart $ct (re-resolves the mount), then re-run --apply"
    return 1
  fi
  new=$(mktemp)
  if ! caddy_add_route "$D/$VHOST" > "$new"; then rm -f "$new"; return 1; fi
  if cmp -s "$new" "$D/$VHOST"; then say "ok: Caddy already routes $ROUTE"
  else caddy_scratch_validate "$ct" "$new" || rc=1; fi
  rm -f "$new"
  [ "$rc" = 0 ] && say "ok: the Caddy edit can be made (vhost unchanged so far)"
  return $rc
}

caddy_apply() {
  local ct cp new ino
  say "-- 3/3 Caddy ($VHOST)"
  [ -f "$D/$VHOST" ] || { say "FAIL: $D/$VHOST not found"; return 1; }
  ct=$(caddy_container); cp=$(caddy_path "$ct")
  if ! caddy_same "$ct" "$cp"; then
    say "FAIL: $ct does not see $D/$VHOST as it is on the host (bind mount detached?); nothing changed"
    caddy_mtimes "$ct" "$cp"
    say "  fix: docker restart $ct (re-resolves the mount), then re-run --apply"
    return 1
  fi
  new=$(mktemp)
  if ! caddy_add_route "$D/$VHOST" > "$new"; then rm -f "$new"; return 1; fi
  if cmp -s "$new" "$D/$VHOST"; then
    rm -f "$new"; say "ok: Caddy already routes $ROUTE (nothing to change)"; return 0
  fi
  mkdir -p "$BK_C"
  cp -p "$D/$VHOST" "$BK_C/proton.caddy"
  cp "$0" "$BK_C/" 2>/dev/null || true
  say "ok: vhost backed up to $BK_C/proton.caddy"
  ino=$(inode_of "$D/$VHOST")
  write_in_place "$new" "$D/$VHOST"; rm -f "$new"
  [ "$(inode_of "$D/$VHOST")" = "$ino" ] && say "ok: written in place (inode $ino kept)" \
    || say "WARN: the vhost's inode changed; the container check below decides"
  diff -U0 "$BK_C/proton.caddy" "$D/$VHOST" | grep -E '^[-+][^-+]' | redact | sed 's/^/    /' || true
  if ! caddy_same "$ct" "$cp"; then
    say "FAIL: $ct still sees the old vhost; restoring the backup in place"
    caddy_mtimes "$ct" "$cp"
    write_in_place "$BK_C/proton.caddy" "$D/$VHOST"; return 1
  fi
  say "ok: $ct sees the new vhost (same bytes as the host)"
  caddy_mtimes "$ct" "$cp"
  if ! caddy_validate "$ct"; then
    say "FAIL: caddy validate rejected the edit; backup restored in place (live config never changed)"
    write_in_place "$BK_C/proton.caddy" "$D/$VHOST"; return 1
  fi
  say "ok: caddy validate"
  if ! caddy_reload "$ct"; then
    say "FAIL: caddy reload failed; restoring the backup and reloading it"
    write_in_place "$BK_C/proton.caddy" "$D/$VHOST"; caddy_reload "$ct" || true; return 1
  fi
  touch "$BK_C/applied"
  say "ok: caddy reloaded with $ROUTE routed to proton-backend"
}

# Make the LIVE config the one on disk: the container must see the host's
# bytes, then validate, then reload (idempotent). $3 names what is loaded.
caddy_load_disk() {
  caddy_same "$1" "$2" || { say "FAIL: $1 does not see the restored vhost"; caddy_mtimes "$1" "$2"; return 1; }
  caddy_validate "$1" || { say "FAIL: caddy validate rejected the restored vhost"; return 1; }
  caddy_reload "$1" || { say "FAIL: caddy reload"; return 1; }
  say "ok: $3"
}

caddy_rollback() {
  local ct cp expected
  say "-- Caddy rollback"
  [ -f "$BK_C/proton.caddy" ] || { say "ok: no Caddy backup in $BK_C (never edited, or already rolled back)"; return 0; }
  ct=$(caddy_container); cp=$(caddy_path "$ct")
  if cmp -s "$BK_C/proton.caddy" "$D/$VHOST"; then
    if [ -e "$BK_C/applied" ]; then
      # The edit was live (marker) and the file is already back: an earlier
      # rollback wrote the backup and then failed at compare, validate or
      # reload, so the LIVE config may still route $ROUTE. Load it again;
      # never retire the backup or the marker until that succeeds.
      say "  the vhost already equals the backup, but the edit was applied: loading it again"
      caddy_load_disk "$ct" "$cp" "vhost validated and reloaded ($ROUTE no longer routed)" \
        || { say "  the backup and the marker are kept: fix the cause, then re-run --rollback"; return 1; }
    else
      # No marker: --apply restored the file itself before any successful
      # reload, so the live config never carried the edit.
      say "ok: the vhost already equals the backup (the edit never went live)"
    fi
  else
    expected=$(mktemp)
    caddy_add_route "$BK_C/proton.caddy" > "$expected" || true
    if ! cmp -s "$expected" "$D/$VHOST"; then
      rm -f "$expected"
      say "FAIL: the vhost changed since --apply (more than the $ROUTE edit); not overwriting it."
      say "  remove ' $ROUTE' from its @proton_backend lines by hand (write in place, not sed -i), then validate + reload."
      say "  backup of the pre-edit vhost: $BK_C/proton.caddy"
      return 1
    fi
    rm -f "$expected"
    write_in_place "$BK_C/proton.caddy" "$D/$VHOST"
    caddy_load_disk "$ct" "$cp" "vhost restored in place, validated and reloaded ($ROUTE no longer routed)" \
      || { say "  the backup and the marker are kept: fix the cause, then re-run --rollback (it loads the restored vhost again)"; return 1; }
  fi
  mv "$BK_C/proton.caddy" "$BK_C/proton.caddy.rolled-back-$(date -u +%Y%m%d-%H%M%S)"
  rm -f "$BK_C/applied"
}

caddy_state() {
  local ct cp n
  ct=$(caddy_container); cp=$(caddy_path "$ct")
  n=$(grep -cE '^[[:space:]]*@proton_backend[[:space:]]+path[[:space:]].*[[:space:]]/escalation/dialog/\*([[:space:]]|$)' "$D/$VHOST" || true)
  say "  @proton_backend matchers routing $ROUTE: $n of $(grep -cE '^[[:space:]]*@proton_backend[[:space:]]' "$D/$VHOST" || true)"
  caddy_same "$ct" "$cp" && say "ok: $ct sees the host's vhost" || { say "FAIL: $ct sees a different vhost"; caddy_mtimes "$ct" "$cp"; return 1; }
  [ "$n" -gt 0 ]
}

# ---- env: report, never write ------------------------------------------------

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
running_value() { docker exec "$1" printenv "$2" 2>/dev/null || true; }
is_true() { [ "$(classify bool "$(env_value "$1")")" = true ]; }

B_BOOL="ESCALATE_DIALOG_ENABLED ESCALATION_HTML_EMAIL_ENABLED RBAC_ENABLED ESCALATION_EMAIL_ENABLED EMAIL_ESCALATION_ACK_ENABLED ESCALATION_FAILURE_NOTE_ENABLED ESCALATION_CC_PIC ESCALATION_CC_DEALER ESCALATION_PRESENCE_CHECK_ENABLED DATA_SCOPED_RBAC_ENABLED PII_MASKING_ENABLED"
B_VAL="SMTP_HOST"
# Not secrets, and the runbook asks for their values.
B_SHOW="CRM_PUBLIC_URL REPORTING_TIMEZONE SMTP_FROM ESCALATION_REPLY_TO_TEMPLATE ESCALATION_ATTACHMENT_BUDGET_BYTES"
A_BOOL="EMAIL_ESCALATION_ENABLED ESCALATION_ALL_CHANNELS_ENABLED ESCALATION_REPLY_LINKING_ENABLED DEPT_SUGGESTION_ENABLED"

env_report() {
  local n kind svc v
  say "-- env (tenants/proton.env file / running container; unset = code default)"
  for n in $B_BOOL $B_VAL $A_BOOL; do
    case " $B_VAL " in *" $n "*) kind=val;; *) kind=bool;; esac
    case " $A_BOOL " in *" $n "*) svc=agent;; *) svc=backend;; esac
    printf '  %-36s [%-7s] file=%-13s running=%s\n' "$n" "$svc" \
      "$(classify "$kind" "$(env_value "$n")")" "$(classify "$kind" "$(running_value "proton-$svc" "$n")")"
  done
  for n in $B_SHOW; do
    v=$(env_value "$n")
    printf '  %-36s [backend] file=%s\n' "$n" "${v:-<unset>}"
  done
}
env_warnings() {
  local w=0 v
  warn() { say "  WARN: $*"; w=$((w + 1)); }
  note() { say "  NOTE: $*"; }
  [ -n "$(env_value CRM_PUBLIC_URL)" ] || warn "CRM_PUBLIC_URL is unset: escalation emails carry no 'Open case' link (add it with the flags)"
  v=$(env_value REPORTING_TIMEZONE)
  [ "$v" = Asia/Kuala_Lumpur ] || warn "REPORTING_TIMEZONE is '${v:-unset (UTC)}', not Asia/Kuala_Lumpur: email times are not Malaysian time. Changing it also re-buckets every report chart: run scripts/compare-reporting-timezone.py first (runbook: pre-flight)"
  is_true RBAC_ENABLED || warn "RBAC_ENABLED is not true: every /escalation/dialog call answers 401, so the Escalate button never shows"
  is_true ESCALATION_EMAIL_ENABLED || warn "ESCALATION_EMAIL_ENABLED is not true: every department (PIC) leg fails ('PIC escalation email is switched off'); dealer legs still send"
  is_true ESCALATION_FAILURE_NOTE_ENABLED || warn "ESCALATION_FAILURE_NOTE_ENABLED is not true: a failed leg leaves no extra private note (the dialog's own note still names it)"
  is_true EMAIL_ESCALATION_ACK_ENABLED || note "EMAIL_ESCALATION_ACK_ENABLED is not true: Email-channel customers get no acknowledgement email (WhatsApp/web get the in-thread one)"
  [ -n "$(env_value SMTP_HOST)" ] || warn "SMTP_HOST is unset: nothing can be emailed"
  v=$(env_value ESCALATION_ATTACHMENT_BUDGET_BYTES)
  case "$v" in ''|0) warn "ESCALATION_ATTACHMENT_BUDGET_BYTES is ${v:-unset} (0): no customer photo is offered or attached (e.g. 10000000 for 10 MB)";; esac
  if [ -z "$(env_value ESCALATION_REPLY_TO_TEMPLATE)" ]; then
    note "ESCALATION_REPLY_TO_TEMPLATE is unset: a dealer/PIC reply goes to SMTP_FROM ($(env_value SMTP_FROM | sed 's/^$/<unset>/'))."
    note "  The HTML email's footer says 'Your reply is added to case #n'; that is true only if SMTP_FROM's mailbox is the Chatwoot email inbox AND the agent's ESCALATION_REPLY_LINKING_ENABLED is on (runbook: 'Reply footer')."
  fi
  is_true ESCALATION_REPLY_LINKING_ENABLED || note "agent ESCALATION_REPLY_LINKING_ENABLED is not true: emailed replies are not linked back onto the case"
  is_true ESCALATION_PRESENCE_CHECK_ENABLED && note "ESCALATION_PRESENCE_CHECK_ENABLED is on: a department leg may also mail that PIC's online colleagues"
  say "  env warnings: $w"
}
env_lines() {
  say "-- env lines for YOU to add to $D/$ENVF (edit in place, keep the file's inode):"
  say "     ESCALATE_DIALOG_ENABLED=true"
  say "     ESCALATION_HTML_EMAIL_ENABLED=true"
  if [ -z "$(env_value CRM_PUBLIC_URL)" ]; then
    say "     CRM_PUBLIC_URL=$(crm_url 2>/dev/null || say 'https://<proton CRM host>')"
  fi
  say "   then: sudo bash $SRC/proton_deploy_escalate_dialog.sh --recreate"
}

# ---- the public check -----------------------------------------------------------

# The CRM's public origin: CRM_URL, else CRM_PUBLIC_URL, else the vhost's first
# crm site address (as https://).
crm_url() {
  local v host
  if [ -n "${CRM_URL:-}" ]; then say "${CRM_URL%/}"; return 0; fi
  v=$(env_value CRM_PUBLIC_URL)
  if [ -n "$v" ]; then say "${v%/}"; return 0; fi
  host=$(awk '/^[^ \t#].*crm\.[^ \t]*[ \t]*\{/ {print $1; exit}' "$D/$VHOST" 2>/dev/null \
         | sed -E 's#^https?://##; s#:[0-9]+$##; s#,$##')
  [ -n "$host" ] || { say "FAIL: cannot derive the proton CRM host; set CRM_URL=https://<host>" >&2; return 1; }
  say "https://$host"
}
# Extract "detail" from a JSON body file, or print nothing when it is not JSON.
json_detail() {
  python3 - "$1" <<'PY' 2>/dev/null || true
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
v = d.get("detail") if isinstance(d, dict) else None
print(("JSON:" + (v if isinstance(v, str) else json.dumps(v)))[:200])
PY
}
# GET <CRM>/escalation/dialog/1 must be answered by the BACKEND (JSON), never
# by Rails (HTML 404). $1 = disabled (flag off: 404 + the disabled detail),
# enabled (flag on, no session: 401/403 JSON) or info (report only, never
# fails: the dry run's "who answers today").
public_check() {
  local expect="$1" base url body code det via=public
  base=$(crm_url) || return 1
  url="$base/escalation/dialog/1"
  body=$(mktemp)
  code=$(curl -sS -m 20 -o "$body" -w '%{http_code}' "$url" 2>/dev/null || true)
  if [ -z "$code" ] || [ "$code" = 000 ]; then
    # The tenant vhosts are plain http:// sites (add-tenant.sh); TLS ends at
    # the load balancer. So the VM reaches its own Caddy on port 80 with the
    # vhost's Host header -- an https/443 try would never answer and would
    # fail a good --apply.
    local host; host=$(printf '%s' "$base" | sed -E 's#^https?://##; s#/.*$##; s#:[0-9]+$##')
    say "  NOTE: $url unreachable from the VM; trying the local Caddy (http://127.0.0.1, Host: $host)"
    code=$(curl -sS -m 20 -H "Host: $host" -o "$body" -w '%{http_code}' "http://127.0.0.1/escalation/dialog/1" 2>/dev/null || true)
    via="local Caddy over http (re-run the curl from your Mac to cover the load balancer)"
  fi
  det=$(json_detail "$body")
  if [ "$expect" = info ]; then
    if [ -n "$det" ]; then say "  today: GET $url -> HTTP $code JSON from the backend (${det#JSON:})"
    elif head -c 200 "$body" | grep -q '<'; then say "  today: GET $url -> HTTP ${code:-?} HTML from Rails (expected until the Caddy step)"
    else say "  today: GET $url -> HTTP ${code:-?}, no JSON body"; fi
    rm -f "$body"; return 0
  fi
  if [ -z "$det" ]; then
    if head -c 200 "$body" | grep -q '<'; then
      say "FAIL: GET $url -> HTTP ${code:-?} HTML: Rails answered, the vhost does not route $ROUTE to the backend"
    else
      say "FAIL: GET $url -> HTTP ${code:-?}, not a JSON body"
    fi
    rm -f "$body"; return 1
  fi
  rm -f "$body"
  det=${det#JSON:}
  say "  GET $url -> HTTP $code, detail: $det (via $via)"
  case "$expect" in
    disabled)
      [ "$code" = 404 ] && [ "$det" = "$DISABLED_DETAIL" ] \
        && { say "ok: the backend answers and the dialog is off"; return 0; }
      say "FAIL: expected 404 '$DISABLED_DETAIL'"; return 1;;
    enabled)
      case "$code" in 401|403) [ "$det" != "$DISABLED_DETAIL" ] \
        && { say "ok: the backend answers, the dialog is on (no session -> $code)"; return 0; };; esac
      say "FAIL: expected 401/403 JSON with the flag on"; return 1;;
  esac
}
# What the running backend has, to know which answer to expect.
expect_now() {
  [ "$(classify bool "$(running_value proton-backend ESCALATE_DIALOG_ENABLED)")" = true ] && say enabled || say disabled
}

# ---- layer-specific checks ---------------------------------------------------------

backend_route() {
  local r=0
  docker exec proton-backend python -c "
import json, sys, urllib.request
try:
    d = json.load(urllib.request.urlopen('http://127.0.0.1:8080/openapi.json', timeout=10))
except Exception:
    sys.exit(2)
sys.exit(0 if '$DIALOG_PATH' in d.get('paths', {}) else 1)" 2>/dev/null || r=$?
  case $r in
    0) say "ok: backend serves $DIALOG_PATH";;
    1) say "FAIL: backend has no $DIALOG_PATH route"; return 1;;
    *) say "NOTE: backend openapi.json unreadable; route not checked";;
  esac
}
agent_check() {
  docker exec -i proton-agent python - <<'PY'
import inspect, sys
from app.clients import proton
from app.services import dept_suggestion, sync
checks = [
    (getattr(sync, "_TARGETS_ATTR", None) == "escalation_notified_targets",
     "sync reads escalation_notified_targets (label echoes never re-send)"),
    (hasattr(sync, "_labels_added"), "sync acts only on labels THIS event added"),
    (getattr(dept_suggestion, "_SUGGESTED_DEPT_ATTR", None) == "suggested_department",
     "dept_suggestion stores suggested_department"),
    ("departments" in inspect.signature(proton.ProtonConfigClient.notify_email_escalation).parameters,
     "notify_email_escalation sends departments/dealers lists"),
    (hasattr(proton, "EscalationNotifyResult"),
     "no stamp write over a round the backend recorded (R30)"),
]
for ok, what in checks:
    print("  ok :" if ok else "  MISSING:", what)
sys.exit(0 if all(ok for ok, _ in checks) else 1)
PY
}

need_files() {
  local f ok=0
  for f in "$BACKEND_SCRIPT" "$AGENT_SCRIPT" "$SRC/backend-$NAME.patch" "$SRC/agent-$NAME.patch"; do
    [ -s "$f" ] || { say "missing $f"; ok=1; }
  done
  return $ok
}
backend() { NAME=$NAME bash "$BACKEND_SCRIPT" "$@"; }
agent() { NAME=$NAME bash "$AGENT_SCRIPT" "$@"; }

# EXIT trap of --apply. A layer script writes its `applied` marker BEFORE it
# re-creates the container and does not undo a failed health check or verify
# (it only puts the shared `latest` tag back), so a run that stops part-way
# can leave a container on its new image -- worst, the backend without the
# agent. Say which layers are marked and what to do next.
apply_exit_report() {
  local rc=$1 any=0 m name dir img
  [ "$rc" = 0 ] && return 0
  say ""
  say "==> APPLY FAILED (exit $rc)"
  for m in "backend:$BK_B:proton-backend" "agent:$BK_A:proton-agent" "caddy:$BK_C:"; do
    name=${m%%:*}; dir=${m#*:}; dir=${dir%:*}
    [ -e "$dir/applied" ] || continue
    if [ "$name" = caddy ]; then
      say "  caddy: $dir/applied ($ROUTE is routed)"
    else
      img=$(docker inspect -f '{{.Config.Image}}' "${m##*:}" 2>/dev/null || true)
      say "  $name: $dir/applied (${m##*:} runs ${img:-?})"
    fi
    any=1
  done
  [ "$any" = 1 ] || say "  marked applied: none (no layer went live in this state)"
  say "  next: run --rollback now (backend must not run without the agent), or fix and re-run --apply"
  say "        sudo bash $0 --rollback    # follows the markers: Caddy -> agent -> backend"
}

main() {
  local mode="${1:---dry-run}" fails=0
  cd "$D"
  case "$mode" in
  --dry-run)
    say "==> DRY RUN (nothing changes; scratch files in the Caddy container's /tmp are removed)"
    need_files || exit 1
    env_report; env_warnings
    say "-- backend (NAME=$NAME)"; backend --dry-run || fails=$((fails + 1))
    say "-- agent (NAME=$NAME)"; agent --dry-run || fails=$((fails + 1))
    caddy_dry_run || fails=$((fails + 1))
    say "-- public route (informational)"
    public_check info
    [ -e "$BK_C/applied" ] && say "NOTE: Caddy step already applied (marker $BK_C/applied)"
    env_lines
    [ "$fails" = 0 ] && say "==> dry-run complete: all three layers would apply" \
      || { say "==> dry-run found $fails problem(s); fix before --apply"; exit 1; };;
  --apply)
    trap 'apply_exit_report $?' EXIT
    need_files || exit 1
    for c in proton-backend proton-agent "$(caddy_container)"; do
      [ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" = true ] || { say "FAIL: $c is not running; nothing changed"; exit 1; }
    done
    # Pre-flight, before the backend goes live: whatever could refuse later
    # (an agent hunk, the vhost's shape, a detached mount) refuses now, while
    # nothing has changed. The backend's own --apply checks its patch before
    # it touches the container.
    say "-- pre-flight (nothing changes)"
    if [ -e "$BK_A/applied" ]; then say "ok: agent already applied, no dry run"
    else agent --dry-run; fi
    caddy_preflight
    say "-- 1/3 backend (NAME=$NAME)"
    if [ -e "$BK_B/applied" ]; then say "ok: backend already applied (marker $BK_B/applied), skipping"; else backend --apply; fi
    say "-- 2/3 agent (NAME=$NAME)"
    if [ -e "$BK_A/applied" ]; then say "ok: agent already applied (marker $BK_A/applied), skipping"; else agent --apply; fi
    agent_check
    caddy_apply
    say "-- check: the public route reaches the backend"
    public_check "$(expect_now)"
    env_lines
    say "==> APPLY DONE (backend $BK_B, agent $BK_A, Caddy $BK_C; rollback: --rollback)";;
  --verify)
    say "-- backend"; if [ -e "$BK_B/applied" ]; then backend --verify || fails=$((fails + 1)); else say "  (not applied)"; fails=$((fails + 1)); fi
    backend_route || fails=$((fails + 1))
    say "-- agent"; if [ -e "$BK_A/applied" ]; then agent --verify || fails=$((fails + 1)); else say "  (not applied)"; fails=$((fails + 1)); fi
    agent_check || fails=$((fails + 1))
    say "-- Caddy"; caddy_state || fails=$((fails + 1))
    say "-- running flags: ESCALATE_DIALOG_ENABLED=$(classify bool "$(running_value proton-backend ESCALATE_DIALOG_ENABLED)") ESCALATION_HTML_EMAIL_ENABLED=$(classify bool "$(running_value proton-backend ESCALATION_HTML_EMAIL_ENABLED)") CRM_PUBLIC_URL=$(classify val "$(running_value proton-backend CRM_PUBLIC_URL)")"
    say "-- public route"; public_check "$(expect_now)" || fails=$((fails + 1))
    [ "$fails" = 0 ] && say "==> VERIFY OK" || { say "==> VERIFY: $fails problem(s)"; exit 1; };;
  --recreate)
    # Re-creating the backend is what turns the dialog on (it re-reads
    # proton.env), so never beside an agent without this patch (R25: its
    # label echo emails every dialog round a second time). That happens when
    # proton-agent is re-created by a plain `compose up agent`, which starts
    # platform-agent:latest -- default's image. Only the flag is read from
    # the env file, never printed with any other value.
    say "-- agent check (the dialog must never run beside an unpatched agent)"
    if ! agent_check; then
      if is_true ESCALATE_DIALOG_ENABLED; then
        say "FAIL: ESCALATE_DIALOG_ENABLED is true in $ENVF, but proton-agent does not run the escalate-dialog agent. Nothing changed."
        say "  It was probably re-created with a plain compose up (never use compose up for the agent). Put it back, then re-run --recreate:"
        say "    sudo NAME=$NAME bash $AGENT_SCRIPT --rollback && sudo NAME=$NAME bash $AGENT_SCRIPT --apply"
        say "  Or set ESCALATE_DIALOG_ENABLED=false in $ENVF and re-run --recreate."
        exit 1
      fi
      say "NOTE: proton-agent lacks the escalate-dialog agent; fine only while ESCALATE_DIALOG_ENABLED stays off"
    fi
    say "-- backend re-created on its running image (re-reads $ENVF)"
    backend --recreate
    env_report
    say "-- public route"; public_check "$(expect_now)"
    say "==> RECREATE DONE (backend only. After an AGENT setting change: sudo NAME=$NAME bash $AGENT_SCRIPT --recreate -- never compose up agent)";;
  --rollback)
    say "==> ROLLBACK (Caddy -> agent -> backend)"
    # Caddy first: once /escalation/dialog/* is not routed, no new dialog
    # round can start while the agent and backend go back. A failed Caddy
    # rollback stops here (set -e) rather than leave the dialog reachable
    # with an agent that re-sends its rounds (R25).
    caddy_rollback
    # Only a layer whose `applied` marker is present: pre-<name> may be older
    # than a patch deployed since, which a blind re-create would drop.
    say "-- agent"
    if [ -e "$BK_A/applied" ]; then agent --rollback; else say "ok: agent not applied (no $BK_A/applied), nothing to roll back"; fi
    say "-- backend"
    if [ -e "$BK_B/applied" ]; then backend --rollback; else say "ok: backend not applied (no $BK_B/applied), nothing to roll back"; fi
    say "NOTE: the old images ignore ESCALATE_DIALOG_ENABLED / ESCALATION_HTML_EMAIL_ENABLED; set them to false in $ENVF anyway so a later re-deploy starts off."
    say "==> ROLLBACK DONE";;
  *) say "usage: $0 --dry-run|--apply|--verify|--recreate|--rollback"; exit 2;;
  esac
}

# Sourced (scripts/ops/tests): define the functions only.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then main "$@"; fi
