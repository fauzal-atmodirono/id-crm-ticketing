#!/usr/bin/env bash
# proton_deploy_dec_all.sh: sourced as a library (no main), both Caddy routes
# added once each and idempotent, per-route backups, the env report never
# prints a secret and flags a WhatsApp template SID, and the layer order of
# --rollback. No real docker, curl or network.
set -euo pipefail
OPS="$(cd "$(dirname "$0")/.." && pwd)"
W="$OPS/proton_deploy_dec_all.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $1"; exit 1; }
pass() { echo "ok - $1"; }
bash -n "$W"

D="$T/opt/platform/deploy"; mkdir -p "$D/caddy/tenants" "$D/tenants" "$T/bin" "$T/bk" "$T/src"
cp "$OPS/proton_deploy_reply_modes.sh" "$T/src/"
cat > "$D/caddy/tenants/proton.caddy" <<'EOF'
http://proton.crm.example.test {
	@proton_backend path /metrics/* /kb/* /assist/* /admin/*
	reverse_proxy @proton_backend proton-backend:8080
	reverse_proxy proton-chatwoot-rails:3000
}
EOF
cat > "$D/tenants/proton.env" <<'EOF'
SMTP_PASSWORD=sup3r-secret-pw
CHATWOOT_API_TOKEN=tok3n-value-xyz
RBAC_ENABLED=true
DUPLICATE_DETECTION_KEYS=phone,plate
WHATSAPP_TEMPLATE_SIDS_JSON={"pic_alert":"HXsecretsid"}
EOF
# docker: every exec/inspect answers empty (no container); logs every call.
cat > "$T/bin/docker" <<'SH'
#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_T/docker.log"
exit 0
SH
chmod +x "$T/bin/docker"
export FAKE_T="$T" PATH="$T/bin:$PATH" PLATFORM_DEPLOY_DIR="$D" DEPLOY_BACKUP_ROOT="$T/bk" DEPLOY_SRC_DIR="$T/src"

# --- sourcing defines the functions and runs nothing
: > "$T/docker.log"
# shellcheck source=/dev/null
. "$W"
[ "$NAME" = dec-all ] || fail "NAME is $NAME, not dec-all"
declare -F dec_main >/dev/null || fail "dec_main not defined"
[ ! -s "$T/docker.log" ] || fail "sourcing ran docker"
pass "sourcing the wrapper (and its library) defines functions and runs nothing"

# --- per-route backups
use_route '/escalation/dialog/*'; [ "$BK_C" = "$T/bk/predeploy-caddy-dec-all-dialog" ] || fail "dialog backup dir: $BK_C"
use_route '/escalation/team-reply/*'; [ "$BK_C" = "$T/bk/predeploy-caddy-dec-all-team-reply" ] || fail "team-reply backup dir: $BK_C"
pass "each route keeps its own Caddy backup dir"

# --- both routes, once each, idempotent, nothing broader
V="$D/caddy/tenants/proton.caddy"
use_route '/escalation/dialog/*'; caddy_add_route "$V" > "$T/a"
use_route '/escalation/team-reply/*'; caddy_add_route "$T/a" > "$T/b"
grep -q '/admin/\* /escalation/dialog/\* /escalation/team-reply/\*$' "$T/b" || fail "routes not appended: $(grep proton_backend "$T/b")"
use_route '/escalation/dialog/*'; caddy_add_route "$T/b" > "$T/c"
use_route '/escalation/team-reply/*'; caddy_add_route "$T/c" > "$T/d"
cmp -s "$T/b" "$T/d" || fail "second pass changed the vhost"
grep -Eq '(^|[[:space:]])/escalation(/|\*|/\*)?([[:space:]]|$)|forward-reply' "$T/b" && fail "a broader /escalation route was added"
pass "dialog and team-reply routes added once each, idempotent, never /escalation/* or forward-reply"

# --- globbing is off: a file named like the route never replaces the word
mkdir -p "$T/glob/escalation/dialog"; touch "$T/glob/escalation/dialog/x"
( cd "$T/glob" && for r in $ROUTES; do printf '%s\n' "$r"; done ) | grep -qx '/escalation/dialog/\*' || fail "route word was globbed"
pass "route patterns are never expanded as file globs"

# --- env report: never a secret value; warns on an escalation template SID
cd "$D"
out=$(dec_env_report 2>&1)
echo "$out" | grep -qE 'sup3r-secret-pw|tok3n-value-xyz|HXsecretsid' && fail "env report printed a secret"
echo "$out" | grep -q 'DUPLICATE_DETECTION_KEYS *phone,plate' || fail "env report hides a non-secret value it should show"
echo "$out" | grep -q 'WARN: WHATSAPP_TEMPLATE_SIDS_JSON has a pic_alert' || fail "no warning for a pic_alert SID"
echo "$out" | grep -q 'AI_ASK_DEALER_ENABLED' || fail "AI_ASK_DEALER_ENABLED not reported"
pass "env report shows flags as true/false/unset, never a secret, and warns on a WhatsApp template SID"

# --- env lines: sending-safe defaults
lines=$(dec_env_lines)
echo "$lines" | grep -q '^     AI_ASK_DEALER_ENABLED=true' || fail "AI_ASK_DEALER_ENABLED line missing"
echo "$lines" | grep -q '^     ESCALATION_WHATSAPP_ENABLED=true' && fail "WhatsApp escalation switched on"
echo "$lines" | grep -q '^     TEAM_REPLY_FORWARD_ENABLED=true' && fail "reply-all forward switched on before a round trip"
echo "$lines" | grep -q '^     CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED=true' && fail "subject tag switched on before the threading test"
pass "env lines: everything on except WhatsApp sends, reply-all forward and the subject tag"

# --- rollback order: Caddy (team-reply, dialog) before agent before backend
backend() { echo "backend $*" >> "$T/order"; }
agent() { echo "agent $*" >> "$T/order"; }
caddy_rollback() { echo "caddy $ROUTE" >> "$T/order"; }
mkdir -p "$T/bk/predeploy-backend-dec-all" "$T/bk/predeploy-agent-dec-all"
touch "$T/bk/predeploy-backend-dec-all/applied" "$T/bk/predeploy-agent-dec-all/applied"
: > "$T/order"
dec_main --rollback > /dev/null
[ "$(cat "$T/order")" = "caddy /escalation/team-reply/*
caddy /escalation/dialog/*
agent --rollback
backend --rollback" ] || fail "rollback order: $(cat "$T/order")"
pass "--rollback goes Caddy -> agent -> backend"

echo "all dec-all wrapper tests passed"
