#!/usr/bin/env bash
# Stubbed unit tests for deploy/scripts/auto-upgrade-chatwoot.sh:
#   1. Semantic tag discovery picks highest vX.Y.Z-custom[-rcN].
#   2. Canary auto-upgrades immediately and defers non-canary until bake window passes.
#   3. Full-auto promotes non-canary once bake + maintenance window conditions hold.
#   4. Failed upgrade automatically triggers rollback and poisons the broken tag.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
AUTO_SCRIPT="${ROOT}/deploy/scripts/auto-upgrade-chatwoot.sh"
UPGRADE_SCRIPT="${ROOT}/deploy/scripts/upgrade-chatwoot.sh"

bash -n "${AUTO_SCRIPT}"
bash -n "${UPGRADE_SCRIPT}"

TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT

DEPLOY="${TMP}/deploy"
STATE_DIR="${TMP}/updater-state"
CALL_LOG="${TMP}/calls.log"
mkdir -p "${DEPLOY}/tenants" "${DEPLOY}/scripts" "${TMP}/backups/fake-bk"

cat > "${DEPLOY}/tenants/default.env" <<'EOF'
TENANT=default
CHATWOOT_IMAGE=asia-southeast2-docker.pkg.dev/nbs-presales/proton-images/proton-chatwoot:v4.20.3-custom-rc1
EOF

cat > "${DEPLOY}/tenants/proton.env" <<'EOF'
TENANT=proton
CHATWOOT_IMAGE=asia-southeast2-docker.pkg.dev/nbs-presales/proton-images/proton-chatwoot:v4.20.3-custom-rc1
EOF

# Stub upgrade-chatwoot.sh to test orchestration, bake gating, env updates, and auto-rollback.
STUB_UPG="${DEPLOY}/scripts/stub-upgrade.sh"
cat > "${STUB_UPG}" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'upgrade %s\n' "$*" >> "${CALL_LOG}"
tenant=""
image=""
mode="dry-run"
rb_dir=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --tenant) tenant="$2"; shift 2 ;;
    --image) image="$2"; shift 2 ;;
    --apply) mode="apply"; shift ;;
    --verify) mode="verify"; shift ;;
    --rollback) mode="rollback"; rb_dir="$2"; shift 2 ;;
    *) shift ;;
  esac
done

if [[ "${mode}" == "apply" ]]; then
  echo "ok: verified backup saved in ${FAKE_BK_DIR}"
  if [[ "${FAIL_TENANT:-}" == "${tenant}" ]]; then
    echo "ERROR: simulated failure after backup" >&2
    exit 1
  fi
  sed -i.bak "s|^CHATWOOT_IMAGE=.*|CHATWOOT_IMAGE=${image}|" "${DEPLOY_DIR}/tenants/${tenant}.env"
  rm -f "${DEPLOY_DIR}/tenants/${tenant}.env.bak"
elif [[ "${mode}" == "rollback" ]]; then
  sed -i.bak "s|^CHATWOOT_IMAGE=.*|CHATWOOT_IMAGE=rolled-back-from-$(basename "${rb_dir}")|" "${DEPLOY_DIR}/tenants/${tenant}.env"
  rm -f "${DEPLOY_DIR}/tenants/${tenant}.env.bak"
fi
EOF
chmod +x "${STUB_UPG}" "${AUTO_SCRIPT}"

export PLATFORM_DEPLOY_DIR="${DEPLOY}"
export DEPLOY_DIR="${DEPLOY}"
export UPGRADE_SCRIPT="${STUB_UPG}"
export AUTO_UPGRADE_STATE_DIR="${STATE_DIR}"
export CALL_LOG
export FAKE_BK_DIR="${TMP}/backups/fake-bk"

# 1. Tag ranking + canary upgrade + bake deferral
export AUTO_UPGRADE_TAGS_override="v4.15.1-custom-rc99,v4.20.3-custom-rc1,v4.20.3-custom-rc2"
export CANARY_BAKE_SECONDS=3600
export PROMOTE_WINDOW_HOURS="any"
"${AUTO_SCRIPT}" >/dev/null

grep -q "CHATWOOT_IMAGE=asia-southeast2-docker.pkg.dev/nbs-presales/proton-images/proton-chatwoot:v4.20.3-custom-rc2" "${DEPLOY}/tenants/default.env"
grep -q "CHATWOOT_IMAGE=asia-southeast2-docker.pkg.dev/nbs-presales/proton-images/proton-chatwoot:v4.20.3-custom-rc1" "${DEPLOY}/tenants/proton.env"
echo "PASS: 1. Canary upgraded to highest tag (rc2) while non-canary deferred during bake window"

# 2. Full-auto promotion once bake passes
export CANARY_BAKE_SECONDS=0
"${AUTO_SCRIPT}" >/dev/null
grep -q "CHATWOOT_IMAGE=asia-southeast2-docker.pkg.dev/nbs-presales/proton-images/proton-chatwoot:v4.20.3-custom-rc2" "${DEPLOY}/tenants/proton.env"
echo "PASS: 2. Non-canary tenant auto-promoted after canary bake"

# 3. Auto-rollback + tag poisoning on failure
export AUTO_UPGRADE_TAGS_override="v4.20.3-custom-rc2,v4.20.3-custom-rc3"
export FAIL_TENANT="default"
if "${AUTO_SCRIPT}" >/dev/null 2>&1; then
  echo "FAIL: expected non-zero exit on failed canary upgrade" >&2
  exit 1
fi
grep -q "CHATWOOT_IMAGE=rolled-back-from-fake-bk" "${DEPLOY}/tenants/default.env"
# Re-running with the poisoned tag must skip cleanly (exit 0, no retry loop)
: > "${CALL_LOG}"
"${AUTO_SCRIPT}" >/dev/null
[[ ! -s "${CALL_LOG}" ]]
echo "PASS: 3. Failed upgrade auto-rolled back and poisoned tag skipped on next timer tick"
echo "ALL AUTO-UPGRADE TESTS PASSED"
