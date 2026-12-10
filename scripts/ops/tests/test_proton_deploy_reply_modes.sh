#!/usr/bin/env bash
# proton_deploy_reply_modes.sh (Caddy edit, env report, public check,
# layer order) and proton_deploy_agent_patch.sh (patch guards, dry-run,
# apply, rollback) against fake trees with shims for docker and curl. No
# real docker, curl or network; patch(1) is real.
set -euo pipefail
OPS="$(cd "$(dirname "$0")/.." && pwd)"
W="$OPS/proton_deploy_reply_modes.sh"
A="$OPS/proton_deploy_agent_patch.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $1"; exit 1; }
pass() { echo "ok - $1"; }
bash -n "$W"; bash -n "$A"

# ============================================================================
# 1. Caddy vhost edit (functions sourced from the wrapper)
# ============================================================================
D="$T/opt/platform/deploy"; mkdir -p "$D/caddy/tenants" "$D/tenants" "$T/bin" "$T/bk" "$T/src"
HASH='$2a$14$abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0'
cat > "$D/caddy/tenants/proton.caddy" <<EOF
http://proton.crm.34-50-103-151.nip.io {
	import strip_underscore_forwarding
	basic_auth /apps/test-console/* {
		devoteam $HASH
	}
	@proton_backend path /metrics/* /kb/* /assist/* /routing/* /authz/* /admin/* /rsa/* /voice/* /alerts/* /calls/* /escalation/dialog/*
	reverse_proxy @proton_backend proton-backend:8080
	reverse_proxy proton-chatwoot-rails:3000
}

https://proton.crm.example.test {
	@proton_backend path /metrics/* /kb/* # backend prefixes
	reverse_proxy @proton_backend proton-backend:8080
	reverse_proxy proton-chatwoot-rails:3000
}
EOF
cp "$D/caddy/tenants/proton.caddy" "$T/vhost.orig"
cat > "$D/tenants/proton.env" <<'EOF'
TENANT=proton
SMTP_HOST=smtp.hidden-host.example
SMTP_PASSWORD=sup3r-secret-pw
SMTP_FROM=care@example.test
CHATWOOT_API_TOKEN=tok3n-value-xyz
REPORTING_TIMEZONE=UTC
RBAC_ENABLED=true
ESCALATION_EMAIL_ENABLED=true
CASE_NOTE_MARKER=first_line
ESCALATION_REPLY_TO_TEMPLATE=cases+case{conv_id}@reply.example.test
EOF
# The VM's compose file: x-chatwoot-env carries two of the three Rails lines
# (CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED is missing), and a decoy line outside
# the block must not count.
cat > "$D/docker-compose.tenant.yml" <<'EOF'
x-chatwoot-env: &chatwoot-env
  RAILS_ENV: production
  EMAIL_THREAD_CLEANUP_ENABLED: ${EMAIL_THREAD_CLEANUP_ENABLED:-false}
  # comment
  CUSTOMER_EMAIL_CASE_FOOTER_ENABLED: ${CUSTOMER_EMAIL_CASE_FOOTER_ENABLED:-false}
networks:
  default: {}
services:
  other:
    environment:
      CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED: decoy
EOF

# fake docker: the Caddy container sees caddy/tenants as a DIRECTORY mount
# (same bytes as the host) unless FAKE_DETACHED is set.
cat > "$T/bin/docker" <<'SH'
#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_T/docker.log"
D="$FAKE_D"
case "$1" in
  ps) echo platform-infra-caddy-1 ;;
  inspect)
    case "$*" in
      *Mounts*) echo "$D/caddy/Caddyfile /etc/caddy/Caddyfile"; echo "$D/caddy/tenants /etc/caddy/tenants" ;;
      *State.Running*) echo true ;;
      *'{{.Image}}'*) echo sha256:running0000000000 ;;
    esac ;;
  image) exit 0 ;;
  exec)
    shift; [ "$1" = -i ] && shift; ct="$1"; shift
    case "$*" in
      "sha256sum /etc/caddy/tenants/proton.caddy")
        if [ -n "${FAKE_DETACHED:-}" ]; then echo "0000  /etc/caddy/tenants/proton.caddy"
        else sha256sum "$D/caddy/tenants/proton.caddy"; fi ;;
      stat*) echo "2026-12-10 00:00:00" ;;
      "caddy validate --config /etc/caddy/Caddyfile"*) exit "${FAKE_VALIDATE_RC:-0}" ;;
      "caddy reload"*) exit "${FAKE_RELOAD_RC:-0}" ;;
      mktemp*) echo /tmp/scratch.x ;;
      "caddy validate --config /tmp/scratch.x/Caddyfile"*) exit "${FAKE_SCRATCH_RC:-0}" ;;
      printenv*) case "$2" in SMTP_HOST) echo smtp.hidden-host.example ;; TEAM_REPLY_ENABLED) echo "${FAKE_FLAG:-}" ;; esac ;;
      # agent_check (docker exec -i proton-agent python -): FAKE_AGENT_CHECK_RC
      # makes it fail, as it does on an agent without this patch.
      python*) cat >/dev/null 2>&1 || true
        [ "$ct" = proton-agent ] && exit "${FAKE_AGENT_CHECK_RC:-0}"; exit 0 ;;
      *) exit 0 ;;
    esac ;;
esac
exit 0
SH
# fake curl: -o <file> gets the body, stdout gets the status code.
cat > "$T/bin/curl" <<'SH'
#!/usr/bin/env bash
echo "curl $*" >> "$FAKE_T/curl.log"
all="$*"
out=""; while [ $# -gt 0 ]; do [ "$1" = -o ] && { out="$2"; shift; }; shift; done
mode="${FAKE_CURL:-html}"
# The forward-reply probe has its own answer: html (Rails 404, correct) or json (the backend, wrong).
case "$all" in *forward-reply*)
  case "${FAKE_FWD:-html}" in
    json) printf '{"detail":"Method Not Allowed"}' > "$out"; printf 405 ;;
    *) printf '<!DOCTYPE html><html>404</html>' > "$out"; printf 404 ;;
  esac
  exit 0 ;;
esac
# lbdown: the public URL is unreachable from the VM, the local Caddy answers
# plain http (the vhosts are http:// sites) and nothing on 443.
if [ "$mode" = lbdown ]; then
  case "$all" in *"http://127.0.0.1/"*) mode=disabled ;; *) mode=down ;; esac
fi
case "$mode" in
  html) printf '<!DOCTYPE html><html>404</html>' > "$out"; printf 404 ;;
  disabled) printf '{"detail":"Team reply is disabled (TEAM_REPLY_ENABLED=false)"}' > "$out"; printf 404 ;;
  enabled) printf '{"detail":"Not authenticated"}' > "$out"; printf 401 ;;
  down) printf 000; exit 7 ;;
esac
SH
chmod +x "$T/bin/docker" "$T/bin/curl"
export FAKE_T="$T" FAKE_D="$D" PATH="$T/bin:$PATH" CADDY_SAME_SLEEP=0 \
  PLATFORM_DEPLOY_DIR="$D" DEPLOY_BACKUP_ROOT="$T/bk" DEPLOY_SRC_DIR="$T/src"
V="$D/caddy/tenants/proton.caddy"
# shellcheck source=/dev/null
. "$W"

# --- caddy_add_route: once per matcher, before an inline comment, idempotent
caddy_add_route "$V" > "$T/new1"
[ "$(grep -c '/escalation/team-reply/\*' "$T/new1")" = 2 ] || fail "route not added to both matchers"
grep -q '/calls/\* /escalation/dialog/\* /escalation/team-reply/\*$' "$T/new1" || fail "route not appended after /escalation/dialog/* on matcher 1"
grep -q '/escalation/forward-reply' "$T/new1" && fail "/escalation/forward-reply was routed publicly"
grep -q '/kb/\* /escalation/team-reply/\* # backend prefixes$' "$T/new1" || fail "route not inserted before the inline comment"
diff "$V" "$T/new1" | grep -E '^[<>]' | grep -v '@proton_backend' && fail "a line other than a matcher changed"
caddy_add_route "$T/new1" > "$T/new2"
cmp -s "$T/new1" "$T/new2" || fail "second run changed the vhost (not idempotent)"
grep -Eq '(^|[[:space:]])/escalation(/|\*|/\*)?([[:space:]]|$)' "$T/new1" && fail "a bare /escalation route was added"
pass "caddy_add_route appends /escalation/team-reply/* to a matcher holding /escalation/dialog/*, once per matcher, idempotent, never forward-reply or a bare /escalation/*"

# --- refusals
printf 'x {\n\t@proton_backend path /kb/* /escalation/*\n}\n' > "$T/wide.caddy"
rc=0; caddy_add_route "$T/wide.caddy" >/dev/null 2>&1 || rc=$?; [ "$rc" = 5 ] || fail "wide /escalation/* not refused (rc $rc)"
printf 'x {\n\treverse_proxy y:1\n}\n' > "$T/none.caddy"
rc=0; caddy_add_route "$T/none.caddy" >/dev/null 2>&1 || rc=$?; [ "$rc" = 3 ] || fail "vhost without a matcher not refused (rc $rc)"
printf 'x {\n\t@proton_backend {\n\t\tpath /kb/*\n\t}\n}\n' > "$T/block.caddy"
rc=0; caddy_add_route "$T/block.caddy" >/dev/null 2>&1 || rc=$?; [ "$rc" = 4 ] || fail "block-form matcher not refused (rc $rc)"
pass "refuses a public /escalation/*, a missing matcher and a block-form matcher"

# --- dry run: shows the diff, redacts hashes, changes nothing
out=$(caddy_dry_run 2>&1) || { echo "$out"; fail "caddy_dry_run"; }
cmp -s "$V" "$T/vhost.orig" || fail "dry run changed the vhost"
echo "$out" | grep -q '+	@proton_backend path .*/escalation/team-reply/\*' || fail "dry run shows no diff"
echo "$out" | grep -q 'edited config validates' || fail "dry run did not validate a scratch copy"
echo "$out" | grep -qF '$2a$14$' && fail "dry run printed a password hash"
pass "caddy_dry_run shows the edit, validates a scratch copy, changes nothing"

# --- detached bind mount: refuses before writing
ino=$(ls -di "$V" | awk '{print $1}')
FAKE_DETACHED=1 caddy_apply >/dev/null 2>&1 && fail "apply went ahead on a detached mount"
cmp -s "$V" "$T/vhost.orig" || fail "detached-mount apply changed the vhost"
pass "a detached mount (container bytes differ) stops caddy_apply before any write"

# --- validate fails: backup restored in place, never reloaded
: > "$T/docker.log"
FAKE_VALIDATE_RC=1 caddy_apply >/dev/null 2>&1 && fail "apply passed a failing validate"
cmp -s "$V" "$T/vhost.orig" || fail "failed validate did not restore the vhost"
[ "$(ls -di "$V" | awk '{print $1}')" = "$ino" ] || fail "restore changed the inode"
grep -q 'caddy reload' "$T/docker.log" && fail "reloaded after a failed validate"
[ ! -e "$T/bk/predeploy-caddy-reply-modes/applied" ] || fail "applied marker after a failed validate"
pass "a failed validate restores the backup in place and never reloads"

# --- apply: same inode, backup, container compared, validate before reload
: > "$T/docker.log"
out=$(caddy_apply 2>&1) || { echo "$out"; fail "caddy_apply"; }
cmp -s "$V" "$T/new1" || fail "applied vhost is not the expected edit"
[ "$(ls -di "$V" | awk '{print $1}')" = "$ino" ] || fail "apply changed the vhost inode"
cmp -s "$T/bk/predeploy-caddy-reply-modes/proton.caddy" "$T/vhost.orig" || fail "backup is not the pre-edit vhost"
[ -e "$T/bk/predeploy-caddy-reply-modes/applied" ] || fail "no applied marker"
grep -n 'sha256sum /etc/caddy/tenants/proton.caddy\|caddy validate\|caddy reload' "$T/docker.log" | awk -F: '{print $2}' | tr '\n' ' ' > "$T/order"
grep -q 'sha256sum.*caddy validate.*caddy reload' "$T/order" || fail "order is not compare -> validate -> reload: $(cat "$T/order")"
echo "$out" | grep -qF '$2a$14$' && fail "apply printed a password hash"
pass "caddy_apply writes in place (inode kept), backs up, compares the container copy, validates, reloads"

: > "$T/docker.log"
out=$(caddy_apply 2>&1)
echo "$out" | grep -q 'nothing to change' || fail "second apply not a no-op"
grep -q 'caddy reload' "$T/docker.log" && fail "second apply reloaded"
pass "a second caddy_apply is a no-op"

# --- rollback refuses when the vhost changed beyond the edit
cp "$V" "$T/applied.copy"; printf '# hand edit\n' >> "$V"
caddy_rollback >/dev/null 2>&1 && fail "rollback overwrote a hand-edited vhost"
grep -q '# hand edit' "$V" || fail "rollback touched a hand-edited vhost"
cat "$T/applied.copy" > "$V"
pass "caddy_rollback refuses to overwrite a vhost changed since --apply"

# --- rollback restores in place
: > "$T/docker.log"
caddy_rollback >/dev/null 2>&1 || fail "caddy_rollback"
cmp -s "$V" "$T/vhost.orig" || fail "rollback did not restore the vhost"
[ "$(ls -di "$V" | awk '{print $1}')" = "$ino" ] || fail "rollback changed the inode"
grep -q 'caddy reload' "$T/docker.log" || fail "rollback did not reload"
[ ! -e "$T/bk/predeploy-caddy-reply-modes/proton.caddy" ] || fail "backup not retired after rollback"
caddy_rollback >/dev/null 2>&1 || fail "second rollback not a no-op"
pass "caddy_rollback restores the backup in place and reloads; a second one is a no-op"

# --- a rollback whose reload failed: the re-run must still validate + reload
# (the vhost on disk already equals the backup, but the LIVE config may still
# route the dialog), and the backup and marker stay until that succeeds.
BKC="$T/bk/predeploy-caddy-reply-modes"
caddy_apply >/dev/null 2>&1 || fail "re-apply for the failed-rollback test"
FAKE_RELOAD_RC=1 caddy_rollback >/dev/null 2>&1 && fail "rollback passed a failing reload"
cmp -s "$V" "$T/vhost.orig" || fail "failed rollback did not write the backup back"
[ -e "$BKC/applied" ] && [ -e "$BKC/proton.caddy" ] || fail "failed rollback retired the backup or the marker"
FAKE_DETACHED=1 caddy_rollback >/dev/null 2>&1 && fail "re-run rollback passed while the container sees other bytes"
[ -e "$BKC/applied" ] || fail "re-run rollback on a detached mount retired the marker"
: > "$T/docker.log"
out=$(caddy_rollback 2>&1) || { echo "$out"; fail "re-run caddy_rollback"; }
grep -n 'sha256sum /etc/caddy/tenants/proton.caddy\|caddy validate\|caddy reload' "$T/docker.log" | awk -F: '{print $2}' | tr '\n' ' ' > "$T/order"
grep -q 'sha256sum.*caddy validate.*caddy reload' "$T/order" || fail "re-run rollback did not compare -> validate -> reload: $(cat "$T/order")"
[ ! -e "$BKC/applied" ] && [ ! -e "$BKC/proton.caddy" ] || fail "re-run rollback did not retire the backup and marker"
cmp -s "$V" "$T/vhost.orig" || fail "re-run rollback changed the vhost"
pass "a rollback whose reload failed is re-run with compare -> validate -> reload before the backup retires"

# ============================================================================
# 2. env report, crm url, public check
# ============================================================================
out=$( (env_report; env_warnings; env_lines) 2>&1 )
for s in sup3r-secret-pw tok3n-value-xyz smtp.hidden-host.example; do
  echo "$out" | grep -qF "$s" && fail "env report printed a secret ($s)"
done
echo "$out" | grep -q 'CASE_NOTE_MARKER=first_line' || fail "CASE_NOTE_MARKER value not reported"
echo "$out" | grep -qF 'ESCALATION_REPLY_TO_TEMPLATE=cases+case{conv_id}@reply.example.test' || fail "reply-to template value not reported"
echo "$out" | grep -q 'TEAM_REPLY_ENABLED .*file=unset' || fail "TEAM_REPLY_ENABLED not reported as unset"
echo "$out" | grep -q 'RBAC_ENABLED .*file=true' || fail "RBAC_ENABLED not reported as true"
for n in TEAM_REPLY_FORWARD_ENABLED ESCALATION_REPLY_LINKING_ENABLED EMAIL_THREAD_CLEANUP_ENABLED CUSTOMER_EMAIL_CASE_FOOTER_ENABLED CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED; do
  echo "$out" | grep -q "$n " || fail "$n missing from the env report"
done
echo "$out" | grep -qE 'SMTP_FROM|SMTP_HOST|SMTP_PASSWORD' && fail "the env report mentions SMTP settings"
echo "$out" | grep -q '^     TEAM_REPLY_ENABLED=true$' || fail "env line TEAM_REPLY_ENABLED missing"
echo "$out" | grep -q '^     ESCALATION_REPLY_LINKING_ENABLED=true' || fail "env line ESCALATION_REPLY_LINKING_ENABLED missing"
echo "$out" | grep -q 'TEAM_REPLY_FORWARD_ENABLED=true   only after the first round trip' || fail "forward flag not held back"
echo "$out" | grep -q 'env warnings: 0' || fail "a healthy flag-off env should warn about nothing: $out"
cmp -s "$D/tenants/proton.env" <(printf '%s\n' TENANT=proton SMTP_HOST=smtp.hidden-host.example SMTP_PASSWORD=sup3r-secret-pw SMTP_FROM=care@example.test CHATWOOT_API_TOKEN=tok3n-value-xyz REPORTING_TIMEZONE=UTC RBAC_ENABLED=true ESCALATION_EMAIL_ENABLED=true CASE_NOTE_MARKER=first_line 'ESCALATION_REPLY_TO_TEMPLATE=cases+case{conv_id}@reply.example.test') \
  || fail "env report wrote proton.env"
for v in 1 yes on True; do
  printf 'CUSTOMER_EMAIL_CASE_FOOTER_ENABLED=%s\n' "$v" >> "$D/tenants/proton.env"
  out=$(env_report 2>&1)
  echo "$out" | grep -q 'CUSTOMER_EMAIL_CASE_FOOTER_ENABLED .*file=false' || fail "CASE_FOOTER=$v reported as true (Rails is strict == 'true'): $out"
  grep -v '^CUSTOMER_EMAIL_CASE_FOOTER_ENABLED=' "$D/tenants/proton.env" > "$T/env.strict"; cp "$T/env.strict" "$D/tenants/proton.env"
done
printf 'CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED=true\n' >> "$D/tenants/proton.env"
out=$(env_report 2>&1)
echo "$out" | grep -q 'CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED .*file=true' || fail "exactly true not reported as true"
grep -v '^CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED=' "$D/tenants/proton.env" > "$T/env.strict"; cp "$T/env.strict" "$D/tenants/proton.env"
pass "env report: marker and reply-to template values shown, no secret printed, the env lines shown, proton.env untouched"

# --- the three TEAM_REPLY_ENABLED warnings (each alone), and the forward flag
cp "$D/tenants/proton.env" "$T/env.w"
printf 'TEAM_REPLY_ENABLED=true\n' >> "$D/tenants/proton.env"
out=$(env_warnings 2>&1)
echo "$out" | grep -q 'ESCALATION_REPLY_LINKING_ENABLED is not' || fail "no warning for team reply without reply linking"
echo "$out" | grep -q 'ESCALATION_REPLY_TO_TEMPLATE is unset' && fail "warned about the template although it is set"
echo "$out" | grep -q 'RBAC_ENABLED is not' && fail "warned about RBAC although it is on"
grep -v '^ESCALATION_REPLY_TO_TEMPLATE=' "$T/env.w" > "$D/tenants/proton.env"; printf 'TEAM_REPLY_ENABLED=true\nESCALATION_REPLY_LINKING_ENABLED=true\n' >> "$D/tenants/proton.env"
out=$(env_warnings 2>&1)
echo "$out" | grep -q 'ESCALATION_REPLY_TO_TEMPLATE is unset: every team-reply call answers 409' || fail "no 409 warning without the template"
grep -v '^RBAC_ENABLED=' "$T/env.w" > "$D/tenants/proton.env"; printf 'TEAM_REPLY_ENABLED=true\nESCALATION_REPLY_LINKING_ENABLED=true\n' >> "$D/tenants/proton.env"
out=$(env_warnings 2>&1)
echo "$out" | grep -q 'but RBAC_ENABLED is not' || fail "no 401 warning without RBAC: $out"
echo "$out" | grep -q 'env warnings: 1' || fail "expected exactly one warning: $out"
cp "$T/env.w" "$D/tenants/proton.env"
printf 'TEAM_REPLY_FORWARD_ENABLED=true\n' >> "$D/tenants/proton.env"
out=$(env_warnings 2>&1); echo "$out" | grep -q "FORWARD_ENABLED is true without TEAM_REPLY_ENABLED" || fail "no warning for the forward flag alone"
cp "$T/env.w" "$D/tenants/proton.env"
pass "warnings: team reply without the reply-to template (409), without reply linking, without RBAC (401); forward flag alone"

# --- the compose passthrough: read-only, names the missing line for Yuda
cp "$D/docker-compose.tenant.yml" "$T/compose.before"
out=$(compose_check 2>&1)
echo "$out" | grep -q 'ok: EMAIL_THREAD_CLEANUP_ENABLED' || fail "a present passthrough line not recognised: $out"
echo "$out" | grep -q 'ok: CUSTOMER_EMAIL_CASE_FOOTER_ENABLED' || fail "the footer line not recognised: $out"
echo "$out" | grep -q 'MISSING: CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED' || fail "the missing subject line (decoy outside x-chatwoot-env counted?): $out"
echo "$out" | grep -qF 'CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED: ${CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED:-false}' || fail "the line to add is not printed: $out"
echo "$out" | grep -q 'MISSING: EMAIL_THREAD\|MISSING: CUSTOMER_EMAIL_CASE_FOOTER' && fail "reported a present line as missing"
cmp -s "$D/docker-compose.tenant.yml" "$T/compose.before" || fail "compose_check edited the compose file"
pass "compose_check reports the missing Rails passthrough line with the line to add, ignores a decoy outside x-chatwoot-env, never edits"

[ "$(crm_url)" = https://proton.crm.34-50-103-151.nip.io ] || fail "crm_url from the vhost: $(crm_url)"
[ "$(CRM_URL=https://x.example/ crm_url)" = https://x.example ] || fail "CRM_URL override"
FAKE_CURL=html public_check disabled >/dev/null 2>&1 && fail "HTML (Rails) answer passed"
out=$(FAKE_CURL=html public_check disabled 2>&1 || true); echo "$out" | grep -q 'Rails answered' || fail "HTML not diagnosed"
FAKE_CURL=disabled public_check disabled >/dev/null 2>&1 || fail "the disabled JSON detail did not pass"
FAKE_CURL=enabled public_check disabled >/dev/null 2>&1 && fail "a 401 passed as 'disabled'"
FAKE_CURL=enabled public_check enabled >/dev/null 2>&1 || fail "401 JSON did not pass as 'enabled'"
FAKE_CURL=disabled public_check enabled >/dev/null 2>&1 && fail "the disabled detail passed as 'enabled'"
pass "public_check: only the backend's JSON passes (HTML 404 fails), and the detail must match the flag"

# --- the local fallback: the vhosts are plain http:// sites (TLS ends at the
# load balancer), so the VM reaches its own Caddy on http://127.0.0.1 with the
# vhost's Host header -- never https/443, which would fail a good deploy.
: > "$T/curl.log"
out=$(FAKE_CURL=lbdown public_check disabled 2>&1) || { echo "$out"; fail "the local fallback did not pass a good deploy"; }
fb=$(sed -n 2p "$T/curl.log")
echo "$fb" | grep -qF -e '-H Host: proton.crm.34-50-103-151.nip.io ' || fail "fallback does not send the vhost's Host header: $fb"
echo "$fb" | grep -qF 'http://127.0.0.1/escalation/team-reply/1/recipients' || fail "fallback is not plain http to the local Caddy: $fb"
grep -qE -e '--resolve|:443|https://127' "$T/curl.log" && fail "fallback still tries https/443: $(cat "$T/curl.log")"
echo "$out" | grep -q 'via local Caddy' || fail "fallback not named in the output"
echo "$out" | grep -q 'ok: the backend answers and team reply is off' || fail "fallback did not run the JSON-detail check"
FAKE_CURL=down public_check disabled >/dev/null 2>&1 && fail "nothing answering at all passed"
pass "public_check falls back to http://127.0.0.1 with the vhost's Host header, JSON detail still asserted"

# --- /escalation/forward-reply must NOT be answered by the backend
FAKE_FWD=html forward_check >/dev/null 2>&1 || fail "Rails' HTML 404 on forward-reply did not pass"
out=$(FAKE_FWD=json forward_check 2>&1) && fail "a backend JSON answer on forward-reply passed"
echo "$out" | grep -q 'publicly routed' || fail "forward-reply exposure not diagnosed: $out"
: > "$T/curl.log"; FAKE_CURL=lbdown FAKE_FWD=html forward_check >/dev/null 2>&1 || fail "forward_check failed on the local fallback"
pass "forward_check: forward-reply answered by Rails passes, answered by the backend fails"

# ============================================================================
# 3. wrapper end to end with stub layer scripts: order and dry run
# ============================================================================
for f in backend agent; do
  : > "$T/src/$f-reply-modes.patch"; echo x > "$T/src/$f-reply-modes.patch"
  cat > "$T/src/stub-$f.sh" <<SH
#!/usr/bin/env bash
echo "$f \$1" >> "$T/layers.log"
# Like the real scripts: --apply writes its marker BEFORE re-creating, so a
# failure after that (healthz, verify) leaves the marker behind.
case "\$1" in --apply) mkdir -p "$T/bk/predeploy-$f-reply-modes"; touch "$T/bk/predeploy-$f-reply-modes/applied";;
  --rollback) rm -f "$T/bk/predeploy-$f-reply-modes/applied";; esac
[ "\${FAKE_FAIL:-}" = "$f \$1" ] && { echo "$f: simulated failure"; exit 1; }
exit 0
SH
done
export BACKEND_SCRIPT="$T/src/stub-backend.sh" AGENT_SCRIPT="$T/src/stub-agent.sh"
cp "$D/tenants/proton.env" "$T/env.before"
out=$(FAKE_CURL=html bash "$W" --dry-run 2>&1) || { echo "$out"; fail "wrapper --dry-run"; }
cmp -s "$V" "$T/vhost.orig" || fail "wrapper dry run changed the vhost"
cmp -s "$D/tenants/proton.env" "$T/env.before" || fail "wrapper dry run changed proton.env"
[ "$(tr '\n' ' ' < "$T/layers.log")" = "backend --dry-run agent --dry-run " ] || fail "dry run layer calls: $(cat "$T/layers.log")"
echo "$out" | grep -q 'dry-run complete' || fail "dry run did not complete"
echo "$out" | grep -q 'HTML from Rails (expected until the Caddy step)' || fail "dry run did not report who answers today"
echo "$out" | grep -q 'MISSING: CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED' || fail "dry run did not report the missing compose line"
echo "$out" | grep -q 'is not answered by the backend' || fail "dry run did not check forward-reply"
echo "$out" | grep -q '^FAIL' && fail "dry run printed a FAIL on a healthy tree"
FAKE_FWD=json bash "$W" --dry-run >/dev/null 2>&1 && fail "dry run passed with forward-reply answered by the backend"
echo "$out" | grep -qF 'sup3r-secret-pw' && fail "dry run printed a secret"
cmp -s "$D/docker-compose.tenant.yml" "$T/compose.before" || fail "wrapper dry run edited the compose file"
pass "wrapper --dry-run: both layers dry-run, compose and forward-reply checked, vhost, compose and proton.env untouched"

# --- --apply pre-flight: an agent hunk failure or a Caddy refusal stops
# BEFORE the backend goes live (the backend must never run without the agent)
RERUN='run --rollback now (backend must not run without the agent), or fix and re-run --apply'
: > "$T/layers.log"
rc=0; out=$(FAKE_FAIL="agent --dry-run" FAKE_CURL=disabled bash "$W" --apply 2>&1) || rc=$?
[ "$rc" != 0 ] || fail "--apply passed with a failing agent dry run"
[ "$(tr '\n' ' ' < "$T/layers.log")" = "agent --dry-run " ] || fail "agent pre-flight failure still ran: $(cat "$T/layers.log")"
cmp -s "$V" "$T/vhost.orig" || fail "agent pre-flight failure changed the vhost"
echo "$out" | grep -q 'APPLY FAILED' || fail "no failure report on exit: $out"
echo "$out" | grep -qF "$RERUN" || fail "failure report does not say what to do next"
echo "$out" | grep -q 'marked applied: none' || fail "failure report does not list the (absent) markers"
pass "--apply pre-flight: a failing agent dry run stops before the backend, and the exit report says what to do"

cp "$V" "$T/vhost.keep"
printf 'x {\n\t@proton_backend {\n\t\tpath /kb/*\n\t}\n}\n' > "$T/block.vhost"; cat "$T/block.vhost" > "$V"
: > "$T/layers.log"
rc=0; out=$(FAKE_CURL=disabled bash "$W" --apply 2>&1) || rc=$?
[ "$rc" != 0 ] || fail "--apply passed with a block-form matcher"
grep -q 'backend --apply' "$T/layers.log" && fail "a Caddy refusal still applied the backend: $(cat "$T/layers.log")"
cmp -s "$V" "$T/block.vhost" || fail "a refused vhost was changed"
echo "$out" | grep -qF "$RERUN" || fail "Caddy refusal: no exit report"
cat "$T/vhost.keep" > "$V"
: > "$T/layers.log"
rc=0; out=$(FAKE_DETACHED=1 FAKE_CURL=disabled bash "$W" --apply 2>&1) || rc=$?
[ "$rc" != 0 ] || fail "--apply passed with a detached Caddy mount"
grep -q 'backend --apply' "$T/layers.log" && fail "a detached mount still applied the backend"
cmp -s "$V" "$T/vhost.orig" || fail "detached mount: vhost changed"
pass "--apply pre-flight: a Caddy refusal or a detached mount stops before the backend"

# --- a layer failing AFTER its marker (healthz/verify): the report lists the
# markers present, and --rollback recovers by them
: > "$T/layers.log"
rc=0; out=$(FAKE_FAIL="agent --apply" FAKE_CURL=disabled bash "$W" --apply 2>&1) || rc=$?
[ "$rc" != 0 ] || fail "--apply passed with a failing agent apply"
[ "$(tr '\n' ' ' < "$T/layers.log")" = "agent --dry-run backend --apply agent --apply " ] || fail "half-apply calls: $(cat "$T/layers.log")"
cmp -s "$V" "$T/vhost.orig" || fail "Caddy edited after an agent failure"
echo "$out" | grep -q "backend: $T/bk/predeploy-backend-reply-modes/applied" || fail "report does not list the backend marker: $out"
echo "$out" | grep -q "agent: $T/bk/predeploy-agent-reply-modes/applied" || fail "report does not list the agent marker"
echo "$out" | grep -qF "$RERUN" || fail "half-apply: no instruction"
: > "$T/layers.log"
bash "$W" --rollback >/dev/null 2>&1 || fail "--rollback after a half apply"
[ "$(tr '\n' ' ' < "$T/layers.log")" = "agent --rollback backend --rollback " ] || fail "half-apply rollback: $(cat "$T/layers.log")"
pass "a layer failing after its marker: the exit report lists the markers, --rollback recovers by them"

: > "$T/layers.log"
out=$(FAKE_CURL=disabled bash "$W" --apply 2>&1) || { echo "$out"; fail "wrapper --apply"; }
[ "$(tr '\n' ' ' < "$T/layers.log")" = "agent --dry-run backend --apply agent --apply " ] || fail "apply order: $(cat "$T/layers.log")"
echo "$out" | grep -q 'APPLY FAILED' && fail "a clean apply printed the failure report"
cmp -s "$V" "$T/new1" || fail "wrapper apply did not edit the vhost"
cmp -s "$D/tenants/proton.env" "$T/env.before" || fail "wrapper apply wrote proton.env"
echo "$out" | grep -q 'ok: the backend answers and team reply is off' || fail "apply did not check the public route"
echo "$out" | grep -qF 'sup3r-secret-pw' && fail "apply printed a secret"
pass "wrapper --apply: backend -> agent -> Caddy, public JSON checked, proton.env untouched"

: > "$T/layers.log"
FAKE_CURL=disabled bash "$W" --apply >/dev/null 2>&1 || fail "re-run of --apply"
[ ! -s "$T/layers.log" ] || fail "re-run re-applied a layer: $(cat "$T/layers.log")"
pass "a re-run of --apply skips layers already applied"

: > "$T/layers.log"; : > "$T/docker.log"
bash "$W" --rollback >/dev/null 2>&1 || fail "wrapper --rollback"
cmp -s "$V" "$T/vhost.orig" || fail "wrapper rollback did not restore the vhost"
[ "$(tr '\n' ' ' < "$T/layers.log")" = "agent --rollback backend --rollback " ] || fail "rollback order: $(cat "$T/layers.log")"
grep -q 'caddy reload' "$T/docker.log" || fail "Caddy not reloaded before the layers rolled back"
pass "wrapper --rollback: Caddy, then agent, then backend"

# --- --recreate (the backend's forward route assumes the agent): it is what turns team reply on, so
# it refuses while TEAM_REPLY_ENABLED=true sits beside an agent that
# fails agent_check (the two layers ship together).
cp "$D/tenants/proton.env" "$T/env.keep"
printf 'TEAM_REPLY_ENABLED=true\n' >> "$D/tenants/proton.env"
: > "$T/layers.log"
rc=0; out=$(FAKE_AGENT_CHECK_RC=1 FAKE_CURL=disabled bash "$W" --recreate 2>&1) || rc=$?
[ "$rc" != 0 ] || fail "--recreate turned team reply on beside an agent that fails the check"
grep -q 'backend --recreate' "$T/layers.log" && fail "--recreate re-created the backend despite the failed agent check"
echo "$out" | grep -q 'TEAM_REPLY_ENABLED is true' || fail "the refusal does not name the flag: $out"
echo "$out" | grep -qF 'NAME=reply-modes bash' || fail "the refusal does not say how to put the agent back: $out"
echo "$out" | grep -q 'never .*compose up' || fail "the refusal does not warn off a plain compose up: $out"
for s in sup3r-secret-pw tok3n-value-xyz smtp.hidden-host.example; do
  echo "$out" | grep -qF "$s" && fail "--recreate printed a secret ($s)"
done
: > "$T/layers.log"
out=$(FAKE_FLAG=true FAKE_CURL=enabled bash "$W" --recreate 2>&1) || { echo "$out"; fail "--recreate beside a patched agent"; }
[ "$(tr '\n' ' ' < "$T/layers.log")" = "backend --recreate " ] || fail "--recreate with a patched agent: $(cat "$T/layers.log")"
cat "$T/env.keep" > "$D/tenants/proton.env"
: > "$T/layers.log"
out=$(FAKE_AGENT_CHECK_RC=1 FAKE_CURL=disabled bash "$W" --recreate 2>&1) || { echo "$out"; fail "--recreate with the flag off refused"; }
grep -q 'backend --recreate' "$T/layers.log" || fail "--recreate with the flag off did not re-create the backend"
echo "$out" | grep -q 'NOTE: proton-agent' || fail "no note about the unpatched agent with the flag off: $out"
cmp -s "$D/tenants/proton.env" "$T/env.before" || fail "--recreate tests left proton.env changed"
pass "--recreate refuses TEAM_REPLY_ENABLED=true beside an agent failing agent_check; flag off it re-creates with a note"
unset BACKEND_SCRIPT AGENT_SCRIPT

# ============================================================================
# 4. proton_deploy_agent_patch.sh against a fake proton-agent
# ============================================================================
CT="$T/ct"; mkdir -p "$CT/app/app/services" "$CT/app/app/clients"
printf 'A = 1\nB = 2\nC = 3\n' > "$CT/app/app/services/sync.py"
printf 'X = 1\n' > "$CT/app/app/clients/proton.py"
# A git-style patch (what `git diff` writes): one changed file, one new file.
cat > "$T/good.patch" <<'EOF'
diff --git a/agent/app/services/fresh.py b/agent/app/services/fresh.py
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/agent/app/services/fresh.py
@@ -0,0 +1 @@
+NEW = 1
diff --git a/agent/app/services/sync.py b/agent/app/services/sync.py
index 2222222..3333333 100644
--- a/agent/app/services/sync.py
+++ b/agent/app/services/sync.py
@@ -1,3 +1,3 @@
 A = 1
-B = 2
+B = 22
 C = 3
EOF
AB="$T/abin"; mkdir -p "$AB"
cat > "$AB/docker" <<'SH'
#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_T/agent-docker.log"
CT="$FAKE_CT"
case "$1" in
  inspect) echo sha256:running0000000000 ;;
  image) [ "$2" = inspect ] && case "$*" in *'{{.Id}}'*) echo sha256:latest00000000000 ;; esac; exit 0 ;;
  tag) exit 0 ;;
  cp) src="${2#proton-agent:}"; cp "$CT$src" "$3" ;;
  build) for ctx; do :; done   # last arg = context; COPY <ctx path> <container path> -> the fake container
    grep '^COPY ' "$ctx/Dockerfile" | while read -r _ from to; do mkdir -p "$CT$(dirname "$to")"; cp "$ctx/$from" "$CT$to"; done ;;
  compose) exit 0 ;;
  logs) exit 0 ;;
  exec) shift; ct="$1"; shift
    case "$*" in
      *"import app,os"*) echo /app/app ;;
      sha256sum*) sha256sum "$CT$2" ;;
      *) exit 0 ;;
    esac ;;
esac
exit 0
SH
chmod +x "$AB/docker"
AT="$T/agent"; mkdir -p "$AT/deploy" "$AT/src" "$AT/bk"
run_agent() { PATH="$AB:$PATH" FAKE_CT="$CT" NAME=t PLATFORM_DEPLOY_DIR="$AT/deploy" DEPLOY_BACKUP_ROOT="$AT/bk" \
  DEPLOY_SRC_DIR="$AT/src" HEALTH_SLEEP=0 SETTLE_SECONDS=0 bash "$A" "$@"; }

cp "$T/good.patch" "$AT/src/agent-t.patch"
out=$(run_agent --dry-run 2>&1) || { echo "$out"; fail "agent --dry-run"; }
echo "$out" | grep -q 'files: services/fresh.py services/sync.py' || fail "FILES not derived from the patch: $out"
echo "$out" | grep -q 'new files: services/fresh.py' || fail "new file not detected"
echo "$out" | grep -q 'ok: patch applies to the running files' || fail "dry run did not apply"
grep -qx 'B = 2' "$CT/app/app/services/sync.py" || fail "dry run changed the container"
pass "agent --dry-run derives the files from the patch and changes nothing"

printf 'A = 1\nB = 9\nC = 3\n' > "$CT/app/app/services/sync.py"
run_agent --dry-run >/dev/null 2>&1 && fail "a patch that does not fit the running file passed"
printf 'A = 1\nB = 2\nC = 3\n' > "$CT/app/app/services/sync.py"
pass "agent --dry-run fails when the running file differs from the patch context (-F0)"

sed 's#services/fresh.py#tests/test_fresh.py#' "$T/good.patch" > "$AT/src/agent-t.patch"
out=$(run_agent --dry-run 2>&1) && fail "a patch with a test file passed"; echo "$out" | grep -q 'carries test files' || fail "test-file refusal: $out"
sed 's#agent/app/services/fresh.py#backend/apps/backend/src/x.py#' "$T/good.patch" > "$AT/src/agent-t.patch"
out=$(run_agent --dry-run 2>&1) && fail "a patch outside agent/app passed"; echo "$out" | grep -q 'outside agent/app' || fail "outside refusal: $out"
pass "agent patch guards: no test files, nothing outside agent/app"

cp "$T/good.patch" "$AT/src/agent-t.patch"; : > "$T/agent-docker.log"
out=$(run_agent --apply 2>&1) || { echo "$out"; fail "agent --apply"; }
grep -qx 'B = 22' "$CT/app/app/services/sync.py" || fail "apply did not layer the patched file"
[ -f "$CT/app/app/services/fresh.py" ] || fail "apply did not layer the new file"
echo "$out" | grep -q '  ok : services/sync.py' || fail "verify did not compare files: $out"
[ -e "$AT/bk/predeploy-agent-t/applied" ] && [ -f "$AT/bk/predeploy-agent-t/patched.tgz" ] || fail "backup/marker"
grep -q 'docker tag sha256:running0000000000 platform-agent:pre-t' "$T/agent-docker.log" || fail "pre tag not from the running image"
awk '/compose .*up -d --no-build --force-recreate agent/{u=NR} /tag sha256:latest00000000000 platform-agent:latest/{if(u&&NR>u)r=1} END{exit !r}' "$T/agent-docker.log" \
  || fail "latest not restored after the agent up"
run_agent --apply >/dev/null 2>&1 && fail "double apply allowed"
pass "agent --apply layers the patched files, tags pre-<name>, restores latest, verifies"

: > "$T/agent-docker.log"
run_agent --rollback >/dev/null 2>&1 || fail "agent --rollback"
grep -q 'docker tag platform-agent:pre-t platform-agent:latest' "$T/agent-docker.log" || fail "rollback not on pre-<name>"
[ ! -e "$AT/bk/predeploy-agent-t/applied" ] || fail "marker kept after rollback"
pass "agent --rollback re-creates on pre-<name> and clears the marker"

echo "ALL PASS"
