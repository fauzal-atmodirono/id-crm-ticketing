#!/usr/bin/env bash
# Proton: reply modes (escalation rework Phase 2, Tasks 1-12), in three layers
# that ship together, in this order (the fourth layer, the Chatwoot image with
# fork patches 0120-0123, is a Cloud Build + pull, see the runbook):
#   1. backend  -- backend-reply-modes.patch via proton_deploy_backend_patch.sh
#                  (NAME=reply-modes): marked case notes, the recipients and send
#                  routes /escalation/team-reply/{id}[/recipients], the forward
#                  route /escalation/forward-reply/{id}, the quoted-trail
#                  helper. Flags stay off.
#   2. agent    -- agent-reply-modes.patch via proton_deploy_agent_patch.sh
#                  (NAME=reply-modes): every internal reply is linked and posted
#                  as a marked note, and a reply that left people out is sent to
#                  the backend's forward route. The backend's forward route and
#                  markers assume this agent, so the two layers never run apart.
#   3. Caddy    -- /escalation/team-reply/* (and ONLY that: the rest of
#                  /escalation/*, forward-reply included, is service-to-service
#                  behind the shared key) added to every @proton_backend matcher
#                  in caddy/tenants/proton.caddy, so the CRM's "Reply to dealer &
#                  team" composer reaches the backend instead of Rails.
# Each layer patches what proton runs TODAY (the VM source lags dev-yuda: hunks
# only, never whole files) and keeps its own backup and rollback.
#
# Copy to the VM /tmp, all five files side by side:
#   proton_deploy_reply_modes.sh  proton_deploy_backend_patch.sh
#   proton_deploy_agent_patch.sh  backend-reply-modes.patch
#   agent-reply-modes.patch
# then (runbook: docs/runbooks/proton-reply-modes-deploy.md):
#   sudo bash /tmp/proton_deploy_reply_modes.sh --dry-run    # read-only: env report, compose check, patch --check x2, Caddy diff
#   sudo bash /tmp/proton_deploy_reply_modes.sh --apply      # pre-flight, then backend -> agent -> Caddy, flags still off
#     (stopped part-way? it prints the layers marked applied: --rollback now, or fix and re-run --apply)
#   sudo bash /tmp/proton_deploy_reply_modes.sh --verify     # files, imports, route, Caddy, public JSON
#   (you) add the env lines --apply prints to tenants/proton.env (edit in place)
#   sudo bash /tmp/proton_deploy_reply_modes.sh --recreate   # backend re-reads proton.env on ITS image
#     (refuses while TEAM_REPLY_ENABLED=true and proton-agent fails the agent check)
#   agent setting changed? sudo NAME=reply-modes bash /tmp/proton_deploy_agent_patch.sh --recreate
#     (never `docker compose ... up agent`: that starts platform-agent:latest, default's image)
#   sudo bash /tmp/proton_deploy_reply_modes.sh --rollback   # Caddy -> agent -> backend
#
# Backups: /backups/predeploy-backend-reply-modes (backend script),
# /backups/predeploy-agent-reply-modes (agent script),
# /backups/predeploy-caddy-reply-modes (vhost copy + this script).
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
# unset, except the non-secret ones the runbook asks for (CASE_NOTE_MARKER,
# ESCALATION_REPLY_TO_TEMPLATE). Vhost diffs are shown with password
# hashes redacted.
#
# Overrides (tests, or a host the script cannot derive): PLATFORM_DEPLOY_DIR,
# DEPLOY_BACKUP_ROOT, DEPLOY_SRC_DIR, BACKEND_SCRIPT, AGENT_SCRIPT,
# CADDY_CONTAINER, CRM_URL (e.g. https://proton.crm.<ip>.nip.io).
set -euo pipefail
NAME=reply-modes
D="${PLATFORM_DEPLOY_DIR:-/opt/platform/deploy}"
BK_ROOT="${DEPLOY_BACKUP_ROOT:-/backups}"
SRC="${DEPLOY_SRC_DIR:-/tmp}"
BACKEND_SCRIPT="${BACKEND_SCRIPT:-$SRC/proton_deploy_backend_patch.sh}"
AGENT_SCRIPT="${AGENT_SCRIPT:-$SRC/proton_deploy_agent_patch.sh}"
BK_B="$BK_ROOT/predeploy-backend-$NAME"
BK_A="$BK_ROOT/predeploy-agent-$NAME"
BK_C="$BK_ROOT/predeploy-caddy-$NAME"
VHOST=caddy/tenants/proton.caddy
ROUTE='/escalation/team-reply/*'
ENVF=tenants/proton.env
INFRA_PROJECT=platform-infra
DISABLED_DETAIL='Team reply is disabled (TEAM_REPLY_ENABLED=false)'
TEAM_PATH='/escalation/team-reply/{conversation_id}'
COMPOSE=docker-compose.tenant.yml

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
  n=$(grep -cE '^[[:space:]]*@proton_backend[[:space:]]+path[[:space:]].*[[:space:]]/escalation/team-reply/\*([[:space:]]|$)' "$D/$VHOST" || true)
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
# Patch 0123 reads its two flags with a strict `== 'true'` (Rails side), so for
# them only exactly `true` counts: `1`/`yes`/`on` would otherwise show as true
# here while Rails does nothing.
STRICT_BOOL="CUSTOMER_EMAIL_CASE_FOOTER_ENABLED CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED"
flag_class() {  # $1 = name, $2 = value
  case " $STRICT_BOOL " in
    *" $1 "*) case "$2" in true) say true;; "") say unset;; *) say false;; esac;;
    *) classify bool "$2";;
  esac
}
is_true() { [ "$(classify bool "$(env_value "$1")")" = true ]; }

B_BOOL="TEAM_REPLY_ENABLED TEAM_REPLY_FORWARD_ENABLED RBAC_ENABLED EMAIL_THREAD_CLEANUP_ENABLED CUSTOMER_EMAIL_CASE_FOOTER_ENABLED CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED"
# Not secrets, and the runbook asks for their values.
B_SHOW="CASE_NOTE_MARKER ESCALATION_REPLY_TO_TEMPLATE"
A_BOOL="ESCALATION_REPLY_LINKING_ENABLED"
# The agent reads these two as well (same tenant env file).
AB_BOOL="TEAM_REPLY_ENABLED TEAM_REPLY_FORWARD_ENABLED"
# The Rails passthrough lines the VM's docker-compose.tenant.yml x-chatwoot-env
# must carry (the stale-compose trap: a flag in proton.env never reaches Rails
# without its line). Printed for Yuda when missing, never edited here.
RAILS_VARS="EMAIL_THREAD_CLEANUP_ENABLED CUSTOMER_EMAIL_CASE_FOOTER_ENABLED CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED"

env_report() {
  local n svc v
  say "-- env (tenants/proton.env file / running container; unset = code default)"
  for n in $B_BOOL $A_BOOL; do
    case " $A_BOOL " in *" $n "*) svc=agent;; *) svc=backend;; esac
    printf '  %-36s [%-7s] file=%-13s running=%s\n' "$n" "$svc" \
      "$(flag_class "$n" "$(env_value "$n")")" "$(flag_class "$n" "$(running_value "proton-$svc" "$n")")"
  done
  for n in $AB_BOOL; do
    printf '  %-36s [agent  ] file=%-13s running=%s\n' "$n" \
      "$(classify bool "$(env_value "$n")")" "$(classify bool "$(running_value proton-agent "$n")")"
  done
  for n in $B_SHOW; do
    v=$(env_value "$n")
    printf '  %-36s [both   ] %s=%s\n' "$n" "$n" "${v:-<unset>}"
  done
}
# The Rails passthrough lines in x-chatwoot-env of the VM's compose file.
# Read-only: prints what is missing for YOU to add; never edits the file.
compose_check() {
  local f="$D/$COMPOSE" n missing=0
  say "-- compose passthrough ($COMPOSE, x-chatwoot-env; read-only)"
  [ -f "$f" ] || { say "  WARN: $f not found, Rails passthrough not checked"; return 0; }
  for n in $RAILS_VARS; do
    if awk -v n="$n" '
        /^x-chatwoot-env:/ {inb=1; next}
        inb && /^[^ \t#]/ {inb=0}
        inb && $0 ~ "^[ \t]+" n ":[ \t]" {found=1}
        END {exit !found}' "$f"; then
      say "  ok: $n"
    else
      say "  MISSING: $n -> add under x-chatwoot-env in $f (this script never edits it):"
      say "       $n: \${$n:-false}"
      missing=$((missing + 1))
    fi
  done
  [ "$missing" = 0 ] || say "  WARN: $missing Rails passthrough line(s) missing: the Rails flags would never reach chatwoot-rails/sidekiq (add them BEFORE the image swap)"
  return 0
}
env_warnings() {
  local w=0 v
  warn() { say "  WARN: $*"; w=$((w + 1)); }
  note() { say "  NOTE: $*"; }
  if is_true TEAM_REPLY_ENABLED; then
    [ -n "$(env_value ESCALATION_REPLY_TO_TEMPLATE)" ] || warn "TEAM_REPLY_ENABLED is true but ESCALATION_REPLY_TO_TEMPLATE is unset: every team-reply call answers 409 (no Reply-To to tag the mail with)"
    is_true ESCALATION_REPLY_LINKING_ENABLED || warn "TEAM_REPLY_ENABLED is true but ESCALATION_REPLY_LINKING_ENABLED is not: dealer replies never come back onto the case"
    is_true RBAC_ENABLED || warn "TEAM_REPLY_ENABLED is true but RBAC_ENABLED is not: every /escalation/team-reply call answers 401"
  else
    is_true RBAC_ENABLED || note "RBAC_ENABLED is not true: the team-reply routes will answer 401 once TEAM_REPLY_ENABLED is on"
  fi
  if is_true TEAM_REPLY_FORWARD_ENABLED && ! is_true TEAM_REPLY_ENABLED; then
    warn "TEAM_REPLY_FORWARD_ENABLED is true without TEAM_REPLY_ENABLED: the forward is inert"
  fi
  v=$(env_value CASE_NOTE_MARKER)
  case "$v" in
    ''|first_line) ;;
    content_attributes) note "CASE_NOTE_MARKER=content_attributes: set it on BOTH services and recreate both, and only after the runbook's R2 probe kept the attribute";;
    *) warn "CASE_NOTE_MARKER is '$v': only first_line or content_attributes are read (anything else behaves as first_line)";;
  esac
  say "  env warnings: $w"
}
env_lines() {
  say "-- env lines for YOU to add to $D/$ENVF (edit in place, keep the file's inode):"
  say "     ESCALATION_REPLY_TO_TEMPLATE=<local>+case{conv_id}@<domain>   # the inbox address you chose (R1); skip if already set"
  say "     ESCALATION_REPLY_LINKING_ENABLED=true                          # skip if already true"
  say "     TEAM_REPLY_ENABLED=true"
  say "     # TEAM_REPLY_FORWARD_ENABLED=true   only after the first round trip works"
  say "   then: sudo bash $SRC/proton_deploy_reply_modes.sh --recreate   (backend)"
  say "         sudo NAME=$NAME bash $SRC/proton_deploy_agent_patch.sh --recreate   (agent)"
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
# GET <CRM>/escalation/team-reply/1/recipients must be answered by the BACKEND (JSON), never
# by Rails (HTML 404). $1 = disabled (flag off: 404 + the disabled detail),
# enabled (flag on, no session: 401/403 JSON) or info (report only, never
# fails: the dry run's "who answers today").
public_check() {
  local expect="$1" base url body code det via=public
  base=$(crm_url) || return 1
  url="$base${PROBE_PATH:-/escalation/team-reply/1/recipients}"
  body=$(mktemp)
  code=$(curl -sS -m 20 -o "$body" -w '%{http_code}' "$url" 2>/dev/null || true)
  if [ -z "$code" ] || [ "$code" = 000 ]; then
    # The tenant vhosts are plain http:// sites (add-tenant.sh); TLS ends at
    # the load balancer. So the VM reaches its own Caddy on port 80 with the
    # vhost's Host header -- an https/443 try would never answer and would
    # fail a good --apply.
    local host; host=$(printf '%s' "$base" | sed -E 's#^https?://##; s#/.*$##; s#:[0-9]+$##')
    say "  NOTE: $url unreachable from the VM; trying the local Caddy (http://127.0.0.1, Host: $host)"
    code=$(curl -sS -m 20 -H "Host: $host" -o "$body" -w '%{http_code}' "http://127.0.0.1${PROBE_PATH:-/escalation/team-reply/1/recipients}" 2>/dev/null || true)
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
        && { say "ok: the backend answers and team reply is off"; return 0; }
      say "FAIL: expected 404 '$DISABLED_DETAIL'"; return 1;;
    enabled)
      case "$code" in 401|403) [ "$det" != "$DISABLED_DETAIL" ] \
        && { say "ok: the backend answers, team reply is on (no session -> $code)"; return 0; };; esac
      say "FAIL: expected 401/403 JSON with the flag on"; return 1;;
  esac
}
# <CRM>/escalation/forward-reply/1 is the agent's service-to-service route
# (shared key): it must NOT be answered by the backend through Caddy. Rails'
# HTML 404 is the right answer; any JSON body means a matcher exposes it.
forward_check() {
  local base url body code via=public host det
  base=$(crm_url) || return 1
  url="$base/escalation/forward-reply/1"
  body=$(mktemp)
  code=$(curl -sS -m 20 -o "$body" -w '%{http_code}' "$url" 2>/dev/null || true)
  if [ -z "$code" ] || [ "$code" = 000 ]; then
    host=$(printf '%s' "$base" | sed -E 's#^https?://##; s#/.*$##; s#:[0-9]+$##')
    code=$(curl -sS -m 20 -H "Host: $host" -o "$body" -w '%{http_code}' "http://127.0.0.1/escalation/forward-reply/1" 2>/dev/null || true)
    via="local Caddy over http"
  fi
  det=$(json_detail "$body")
  rm -f "$body"
  if [ -n "$det" ]; then
    say "FAIL: GET $url -> HTTP ${code:-?} JSON from the backend (${det#JSON:}): /escalation/forward-reply is publicly routed; it must stay behind the shared key"
    return 1
  fi
  say "ok: $url is not answered by the backend (HTTP ${code:-?}, no JSON; via $via)"
}
# What the running backend has, to know which answer to expect.
expect_now() {
  [ "$(classify bool "$(running_value proton-backend TEAM_REPLY_ENABLED)")" = true ] && say enabled || say disabled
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
sys.exit(0 if '$TEAM_PATH' in d.get('paths', {}) else 1)" 2>/dev/null || r=$?
  case $r in
    0) say "ok: backend serves $TEAM_PATH";;
    1) say "FAIL: backend has no $TEAM_PATH route"; return 1;;
    *) say "NOTE: backend openapi.json unreadable; route not checked";;
  esac
}
agent_check() {
  docker exec -i proton-agent python - <<'PY'
import inspect, sys
from app.clients import proton
from app.config import Settings
from app.services import case_notes, escalation_replies
checks = [
    (hasattr(case_notes, "build_note") and getattr(case_notes, "KIND_ATTR", None) == "proton_kind",
     "case_notes builds the marked notes"),
    ("team_reply_enabled" in Settings.model_fields and "case_note_marker" in Settings.model_fields
     and "team_reply_forward_enabled" in Settings.model_fields,
     "Settings carries team_reply_enabled, case_note_marker and team_reply_forward_enabled"),
    (hasattr(proton.ProtonConfigClient, "forward_reply"),
     "ProtonConfigClient.forward_reply asks the backend to forward a reply that left people out"),
    (hasattr(escalation_replies, "_maybe_forward"),
     "escalation_replies forwards a reply that left people out"),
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
    env_report; env_warnings; compose_check
    say "-- backend (NAME=$NAME)"; backend --dry-run || fails=$((fails + 1))
    say "-- agent (NAME=$NAME)"; agent --dry-run || fails=$((fails + 1))
    caddy_dry_run || fails=$((fails + 1))
    say "-- public route (informational)"
    public_check info
    forward_check || fails=$((fails + 1))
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
    forward_check
    compose_check
    env_lines
    say "==> APPLY DONE (backend $BK_B, agent $BK_A, Caddy $BK_C; rollback: --rollback)";;
  --verify)
    say "-- backend"; if [ -e "$BK_B/applied" ]; then backend --verify || fails=$((fails + 1)); else say "  (not applied)"; fails=$((fails + 1)); fi
    backend_route || fails=$((fails + 1))
    say "-- agent"; if [ -e "$BK_A/applied" ]; then agent --verify || fails=$((fails + 1)); else say "  (not applied)"; fails=$((fails + 1)); fi
    agent_check || fails=$((fails + 1))
    say "-- Caddy"; caddy_state || fails=$((fails + 1))
    say "-- running flags: TEAM_REPLY_ENABLED=$(classify bool "$(running_value proton-backend TEAM_REPLY_ENABLED)") TEAM_REPLY_FORWARD_ENABLED=$(classify bool "$(running_value proton-backend TEAM_REPLY_FORWARD_ENABLED)")"
    say "-- public route"; public_check "$(expect_now)" || fails=$((fails + 1))
    forward_check || fails=$((fails + 1))
    compose_check
    [ "$fails" = 0 ] && say "==> VERIFY OK" || { say "==> VERIFY: $fails problem(s)"; exit 1; };;
  --recreate)
    # Re-creating the backend is what turns team reply on (it re-reads
    # proton.env), so never beside an agent without this patch: the backend's
    # forward route and markers assume the agent that links every reply. That
    # happens when proton-agent is re-created by a plain `compose up agent`, which starts
    # platform-agent:latest -- default's image. Only the flag is read from
    # the env file, never printed with any other value.
    say "-- agent check (team reply must never run beside an unpatched agent)"
    if ! agent_check; then
      if is_true TEAM_REPLY_ENABLED; then
        say "FAIL: TEAM_REPLY_ENABLED is true in $ENVF, but proton-agent does not run the reply-modes agent. Nothing changed."
        say "  It was probably re-created with a plain compose up (never use compose up for the agent). Put it back, then re-run --recreate:"
        say "    sudo NAME=$NAME bash $AGENT_SCRIPT --rollback && sudo NAME=$NAME bash $AGENT_SCRIPT --apply"
        say "  Or set TEAM_REPLY_ENABLED=false in $ENVF and re-run --recreate."
        exit 1
      fi
      say "NOTE: proton-agent lacks the reply-modes agent; fine only while TEAM_REPLY_ENABLED stays off"
    fi
    say "-- backend re-created on its running image (re-reads $ENVF)"
    backend --recreate
    env_report
    say "-- public route"; public_check "$(expect_now)"
    say "==> RECREATE DONE (backend only. After an AGENT setting change: sudo NAME=$NAME bash $AGENT_SCRIPT --recreate -- never compose up agent)";;
  --rollback)
    say "==> ROLLBACK (Caddy -> agent -> backend)"
    # Caddy first: once /escalation/team-reply/* is not routed, no new team
    # reply can start while the agent and backend go back. A failed Caddy
    # rollback stops here (set -e) rather than leave the route reachable
    # with an agent that no longer links every reply.
    caddy_rollback
    # Only a layer whose `applied` marker is present: pre-<name> may be older
    # than a patch deployed since, which a blind re-create would drop.
    say "-- agent"
    if [ -e "$BK_A/applied" ]; then agent --rollback; else say "ok: agent not applied (no $BK_A/applied), nothing to roll back"; fi
    say "-- backend"
    if [ -e "$BK_B/applied" ]; then backend --rollback; else say "ok: backend not applied (no $BK_B/applied), nothing to roll back"; fi
    say "NOTE: the old images ignore TEAM_REPLY_ENABLED / TEAM_REPLY_FORWARD_ENABLED; set them to false in $ENVF anyway so a later re-deploy starts off."
    say "==> ROLLBACK DONE";;
  *) say "usage: $0 --dry-run|--apply|--verify|--recreate|--rollback"; exit 2;;
  esac
}

# Sourced (scripts/ops/tests): define the functions only.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then main "$@"; fi
