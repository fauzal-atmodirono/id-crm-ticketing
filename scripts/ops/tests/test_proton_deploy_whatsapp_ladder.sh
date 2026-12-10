#!/usr/bin/env bash
# proton_deploy_whatsapp_ladder.sh: env report, warnings, delegation to the
# backend patch script, and (through a path-rewritten copy of the real
# proton_deploy_backend_patch.sh) dry-run, apply and rollback against a fake
# proton-backend. No real docker or network; patch(1) is real.
set -euo pipefail
OPS="$(cd "$(dirname "$0")/.." && pwd)"
W="$OPS/proton_deploy_whatsapp_ladder.sh"
BP="$OPS/proton_deploy_backend_patch.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $1"; exit 1; }
pass() { echo "ok - $1"; }
bash -n "$W"

D="$T/deploy"; SRC="$T/src"; BKR="$T/bk"; CT="$T/ct"
mkdir -p "$D/tenants" "$SRC" "$BKR" "$T/bin"
ROOT=backend/apps/backend/src/chatbot
PK=/pkg
mkdir -p "$CT$PK/features/chat" "$CT$PK/platform"
printf 'A = 1\nB = 2\nC = 3\n' > "$CT$PK/features/chat/escalation_policy.py"

# A small git-style patch with the same shape as the real one: one changed
# file, two new modules (no test files).
cat > "$SRC/backend-whatsapp-ladder.patch" <<EOF
diff --git a/$ROOT/features/chat/escalation_policy.py b/$ROOT/features/chat/escalation_policy.py
index 2222222..3333333 100644
--- a/$ROOT/features/chat/escalation_policy.py
+++ b/$ROOT/features/chat/escalation_policy.py
@@ -1,3 +1,3 @@
 A = 1
-B = 2
+B = 22
 C = 3
diff --git a/$ROOT/features/chat/escalation_whatsapp.py b/$ROOT/features/chat/escalation_whatsapp.py
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/$ROOT/features/chat/escalation_whatsapp.py
@@ -0,0 +1 @@
+NEW = 1
diff --git a/$ROOT/features/chat/whatsapp_numbers.py b/$ROOT/features/chat/whatsapp_numbers.py
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/$ROOT/features/chat/whatsapp_numbers.py
@@ -0,0 +1 @@
+NEW = 2
EOF

# The real backend patch script with its three fixed paths pointed into $T.
sed -e "s#^D=/opt/platform/deploy#D=$D#" -e "s#^BK=/backups/#BK=$BKR/#" -e "s#^SRC=/tmp#SRC=$SRC#" "$BP" > "$SRC/proton_deploy_backend_patch.sh"
grep -q "^D=$D\$" "$SRC/proton_deploy_backend_patch.sh" && grep -q "^BK=$BKR/" "$SRC/proton_deploy_backend_patch.sh" \
  && grep -q "^SRC=$SRC\$" "$SRC/proton_deploy_backend_patch.sh" || fail "could not re-point the backend script paths"

# fake docker: a proton-backend container whose tree is $CT.
cat > "$T/bin/docker" <<'SH'
#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_T/docker.log"
CT="$FAKE_CT"
case "$1" in
  inspect) case "$*" in *State.Running*) echo true ;; *) echo sha256:running0000000000 ;; esac ;;
  image) case "$*" in *'{{.Id}}'*) echo sha256:latest00000000000 ;; esac; exit 0 ;;
  tag) exit 0 ;;
  cp) src="${2#proton-backend:}"; cp "$CT$src" "$3" ;;
  build) for ctx; do :; done
    grep '^COPY ' "$ctx/Dockerfile" | while read -r _ from to; do mkdir -p "$CT$(dirname "$to")"; cp "$ctx/$from" "$CT$to"; done ;;
  compose) exit 0 ;;
  logs) exit 0 ;;
  exec) shift; ct="$1"; shift
    case "$*" in
      *"import chatbot,os"*) echo /pkg ;;
      sha256sum*) sha256sum "$CT$2" ;;
      test\ -f*) [ -f "$CT$3" ] && exit 0 || exit 1 ;;
      *) exit 0 ;;
    esac ;;
esac
exit 0
SH
chmod +x "$T/bin/docker"
export FAKE_T="$T" FAKE_CT="$CT" PATH="$T/bin:$PATH" \
  PLATFORM_DEPLOY_DIR="$D" DEPLOY_BACKUP_ROOT="$BKR" DEPLOY_SRC_DIR="$SRC" BACKEND_SCRIPT="$SRC/proton_deploy_backend_patch.sh"
SECRET_SID=HXdeadbeef0123456789
write_env() { printf '%s\n' "$@" > "$D/tenants/proton.env"; }
run() { bash "$W" "$@" 2>&1; }

# --- 1. dry run on a clean fake tree: patch --check passes, nothing changes
write_env "TENANT=proton"
cp "$CT$PK/features/chat/escalation_policy.py" "$T/policy.before"
out=$(run --dry-run) || { echo "$out"; fail "dry run"; }
echo "$out" | grep -q 'ok: patch applies to the running files' || fail "dry run did not run patch --check: $out"
echo "$out" | grep -q 'dry-run complete' || fail "dry run did not complete"
echo "$out" | grep -q '^FAIL' && fail "FAIL on a clean tree"
cmp -s "$CT$PK/features/chat/escalation_policy.py" "$T/policy.before" || fail "dry run changed the container"
[ ! -e "$BKR/predeploy-backend-whatsapp-ladder/applied" ] || fail "dry run wrote the marker"
pass "dry run on a clean tree passes --check and changes nothing"

printf 'A = 1\nB = 9\nC = 3\n' > "$CT$PK/features/chat/escalation_policy.py"
run --dry-run >/dev/null && fail "a patch that does not fit the running file passed"
cp "$T/policy.before" "$CT$PK/features/chat/escalation_policy.py"
pass "dry run fails when the running file differs from the patch context"

# --- 2. env report: presence only, never a value
write_env "ESCALATION_WHATSAPP_ENABLED=true" "ESCALATION_POLICY_ENABLED=true" "ESCALATION_POLICY_DRY_RUN=true" \
  "TWILIO_ACCOUNT_SID=AC_secret_sid_value" "TWILIO_AUTH_TOKEN=tok-secret-value" "TWILIO_WHATSAPP_NUMBER=whatsapp:+10000000000" \
  "WHATSAPP_TEMPLATE_SIDS_JSON={\"pic_alert\": \"$SECRET_SID\"}" \
  'ESCALATION_POLICY_STEPS_JSON=[{"step_no":3,"channels":["email","whatsapp"]}]'
out=$(run --dry-run) || fail "dry run with env"
echo "$out" | grep -qF 'WHATSAPP_TEMPLATE_SIDS_JSON: pic_alert=present ladder_reminder=missing' || fail "template key report: $out"
echo "$out" | grep -q 'ESCALATION_WHATSAPP_ENABLED  *true' || fail "flag not reported true"
echo "$out" | grep -q 'ESCALATION_POLICY_DRY_RUN  *true' || fail "dry-run flag not reported"
echo "$out" | grep -q 'TWILIO_AUTH_TOKEN  *set' || fail "token not reported as set"
echo "$out" | grep -q 'ESCALATION_POLICY_STEPS_JSON  *set' || fail "steps not reported as set"
echo "$out" | grep -q 'HX' && fail "an HX string reached the output"
for s in AC_secret_sid_value tok-secret-value 10000000000 deadbeef; do echo "$out" | grep -qF "$s" && fail "secret '$s' printed"; done
pass "env report: key presence only, no HX string, no secret value"

# --- 3. warnings: each fires on its case and not otherwise
BASE=("ESCALATION_WHATSAPP_ENABLED=true" "ESCALATE_DIALOG_ENABLED=true" "ESCALATION_POLICY_DRY_RUN=true" "TWILIO_ACCOUNT_SID=AC1" "TWILIO_AUTH_TOKEN=t" "TWILIO_WHATSAPP_NUMBER=whatsapp:+1"
  "WHATSAPP_TEMPLATE_SIDS_JSON={\"pic_alert\":\"$SECRET_SID\",\"ladder_reminder\":\"HXother\"}" 'ESCALATION_POLICY_STEPS_JSON=[{"channels":["whatsapp"]}]')
write_env "${BASE[@]}"
out=$(run --dry-run) || fail "healthy env dry run"
echo "$out" | grep -q 'WARN' && fail "a warning fired on a healthy env: $out"
# a) key missing
write_env "${BASE[@]/ladder_reminder/other_key}"
out=$(run --dry-run); echo "$out" | grep -q 'WhatsApp legs will log no_template and skip' || fail "missing-key warning"
# b) a Twilio value unset
write_env "${BASE[@]/TWILIO_AUTH_TOKEN=t/TWILIO_AUTH_TOKEN=}"
out=$(run --dry-run); echo "$out" | grep -q 'TWILIO_AUTH_TOKEN is unset' || fail "twilio-unset warning"
echo "$out" | grep -q 'WARN.*TWILIO_ACCOUNT_SID' && fail "warned about a Twilio value that is set"
# c) dry run false
write_env "${BASE[@]/ESCALATION_POLICY_DRY_RUN=true/ESCALATION_POLICY_DRY_RUN=false}"
out=$(run --dry-run); echo "$out" | grep -q 'PIC WhatsApp sends live now' || fail "live warning"
# d) steps without "whatsapp" (also fires with the flag off)
write_env "${BASE[@]/\"whatsapp\"/\"email\"}"
out=$(run --dry-run); echo "$out" | grep -q 'ladder sends none' || fail "no-whatsapp-steps warning"
write_env "ESCALATION_WHATSAPP_ENABLED=false" 'ESCALATION_POLICY_STEPS_JSON=[{"channels":["email"]}]'
out=$(run --dry-run); echo "$out" | grep -q 'ladder sends none' || fail "no-whatsapp-steps warning with the flag off"
echo "$out" | grep -q 'no_template\|is unset\|sends live now' && fail "a flag-on warning fired with the flag off"
# f) flag on, dialog flag off or unset: the PIC leg never runs
write_env "${BASE[@]/ESCALATE_DIALOG_ENABLED=true/ESCALATE_DIALOG_ENABLED=false}"
out=$(run --dry-run); echo "$out" | grep -q 'ESCALATE_DIALOG_ENABLED is false: the PIC leg never runs' || fail "dialog-flag warning"
echo "$out" | grep -q 'ESCALATE_DIALOG_ENABLED  *false' || fail "dialog flag not in the env report"
write_env "${BASE[@]/ESCALATE_DIALOG_ENABLED=true/UNRELATED=1}"
out=$(run --dry-run); echo "$out" | grep -q 'the PIC leg never runs' || fail "dialog-flag warning when unset"
# g) email ladder on with the env dry run true/unset: stored page state is unknown
write_env "${BASE[@]}" "ESCALATION_POLICY_ENABLED=true"
out=$(run --dry-run); echo "$out" | grep -q "Ladder page's stored dry-run state is unknown" || fail "stored-state warning"
write_env "${BASE[@]/ESCALATION_POLICY_DRY_RUN=true/ESCALATION_POLICY_DRY_RUN=false}" "ESCALATION_POLICY_ENABLED=true"
out=$(run --dry-run); echo "$out" | grep -q "stored dry-run state is unknown" && fail "stored-state warning fired with dry run false"
# h) pic_alert may be absent during the dry-run week, but not once the dry run is off
write_env "${BASE[@]/pic_alert/other_key}"
out=$(run --dry-run); echo "$out" | grep -q 'WARN' && fail "pic_alert missing warned during the dry-run week: $out"
write_env "${BASE[@]/pic_alert/other_key}"  "ESCALATION_POLICY_DRY_RUN=false"
out=$(run --dry-run); echo "$out" | grep -q 'pic_alert is missing' || fail "pic_alert missing not warned with dry run off"
# e) flag off, nothing else set: silent
write_env "TENANT=proton"
out=$(run --dry-run); echo "$out" | grep -q 'WARN' && fail "warning on an untouched env"
pass "the warnings fire on their case only"

# --- 4. delegation: stub backend script records its arguments and NAME
cat > "$T/stub-backend.sh" <<SH
#!/usr/bin/env bash
echo "NAME=\${NAME:-} \$*" >> "$T/layers.log"
exit 0
SH
write_env "TENANT=proton"; : > "$T/layers.log"
BACKEND_SCRIPT="$T/stub-backend.sh" run --recreate >/dev/null || fail "--recreate"
[ "$(cat "$T/layers.log")" = "NAME=whatsapp-ladder --recreate" ] || fail "recreate delegation: $(cat "$T/layers.log")"
: > "$T/docker.log"; BACKEND_SCRIPT="$T/stub-backend.sh" run --recreate >/dev/null
grep -q 'compose.* up ' "$T/docker.log" && fail "--recreate ran a compose up itself"
mkdir -p "$BKR/predeploy-backend-whatsapp-ladder"; touch "$BKR/predeploy-backend-whatsapp-ladder/applied"
: > "$T/layers.log"; BACKEND_SCRIPT="$T/stub-backend.sh" run --rollback >/dev/null || fail "--rollback"
[ "$(cat "$T/layers.log")" = "NAME=whatsapp-ladder --rollback" ] || fail "rollback delegation: $(cat "$T/layers.log")"
rm -rf "$BKR/predeploy-backend-whatsapp-ladder"
: > "$T/layers.log"; BACKEND_SCRIPT="$T/stub-backend.sh" run --rollback >/dev/null || fail "--rollback when not applied"
[ ! -s "$T/layers.log" ] || fail "rollback without a marker called the layer"
pass "--recreate and --rollback delegate with NAME=whatsapp-ladder; no plain compose up; rollback skips an unapplied layer"

# --- 5. real backend script: apply, verify, recreate, rollback
write_env "TENANT=proton"
: > "$T/docker.log"
out=$(run --apply) || { echo "$out"; fail "--apply"; }
grep -qx 'B = 22' "$CT$PK/features/chat/escalation_policy.py" || fail "apply did not layer the patched file"
[ -f "$CT$PK/features/chat/escalation_whatsapp.py" ] && [ -f "$CT$PK/features/chat/whatsapp_numbers.py" ] || fail "new modules not layered"
[ -e "$BKR/predeploy-backend-whatsapp-ladder/applied" ] && [ -f "$BKR/predeploy-backend-whatsapp-ladder/patched.tgz" ] || fail "backup/marker"
grep -q 'docker tag sha256:running0000000000 platform-backend:pre-whatsapp-ladder' "$T/docker.log" || fail "pre tag not from the running image"
echo "$out" | grep -q 'flags still off' || fail "apply did not say flags stay off"
out=$(run --verify) || { echo "$out"; fail "--verify"; }
echo "$out" | grep -q 'imports: escalation_whatsapp, whatsapp_numbers' || fail "verify did not import the new modules"
echo "$out" | grep -q 'VERIFY OK' || fail "verify not OK"
rm "$CT$PK/features/chat/whatsapp_numbers.py"
run --verify >/dev/null && fail "verify passed with a module missing"
: > "$T/docker.log"
out=$(run --recreate) || { echo "$out"; fail "real --recreate"; }
grep -q 'up -d --no-build --force-recreate backend' "$T/docker.log" || fail "recreate did not force-recreate the backend"
grep -q 'tag sha256:running0000000000 platform-backend:latest' "$T/docker.log" || fail "recreate did not run on the running image"
pass "--apply layers the patch, --verify imports the new modules, --recreate keeps proton's image"

: > "$T/docker.log"
run --rollback >/dev/null || fail "real --rollback"
grep -q 'docker tag platform-backend:pre-whatsapp-ladder platform-backend:latest' "$T/docker.log" || fail "rollback not on the backup image"
[ ! -e "$BKR/predeploy-backend-whatsapp-ladder/applied" ] || fail "marker kept after rollback"
[ -f "$BKR/predeploy-backend-whatsapp-ladder/backend-whatsapp-ladder.patch" ] || fail "backup patch missing"
pass "--rollback re-creates on pre-whatsapp-ladder and clears the marker"

# --- 6. the wrapper never writes proton.env
write_env "TENANT=proton" "ESCALATION_WHATSAPP_ENABLED=false"
cp "$D/tenants/proton.env" "$T/env.before"
run --dry-run >/dev/null || true
cmp -s "$D/tenants/proton.env" "$T/env.before" || fail "proton.env changed"
pass "proton.env untouched"

echo "ALL PASS"
