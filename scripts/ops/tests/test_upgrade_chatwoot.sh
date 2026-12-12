#!/usr/bin/env bash
# Stubbed unit tests for deploy/scripts/upgrade-chatwoot.sh.
# Exercises dry-run, canary gate, 0-migration vs N-migration apply, backup
# failure abort, migration failure abort, verify, and both image-only and
# schema-migrated DB rollbacks (plus checksum tamper & --yes guards).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
SCRIPT="${ROOT}/deploy/scripts/upgrade-chatwoot.sh"

bash -n "${SCRIPT}"

TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT

DEPLOY="${TMP}/deploy"
BK_ROOT="${TMP}/backups"
STATE="${TMP}/state"
LOG="${TMP}/docker.log"
mkdir -p "${DEPLOY}/tenants" "${BK_ROOT}" "${STATE}"

cat > "${DEPLOY}/tenants/default.env" <<'EOF'
TENANT=default
CHATWOOT_IMAGE=reg/proton-chatwoot:v4.20.3-custom-rc1
SECRET_KEY_BASE=super-secret-value-never-print
EOF

cat > "${DEPLOY}/tenants/proton.env" <<'EOF'
TENANT=proton
CHATWOOT_IMAGE=reg/proton-chatwoot:v4.20.3-custom-rc1
SECRET_KEY_BASE=proton-secret-value-never-print
EOF

# Mutable mock state read by the stubbed docker binary.
echo "reg/proton-chatwoot:v4.15.1-custom-rc33" > "${STATE}/default_ref"
echo "sha256:old1111111111111111"              > "${STATE}/default_id"
echo "reg/proton-chatwoot:v4.15.1-custom-rc33" > "${STATE}/proton_ref"
echo "sha256:old1111111111111111"              > "${STATE}/proton_id"
echo "sha256:new2222222222222222"              > "${STATE}/target_id"
printf '20240101000001\n20250101000002\n'      > "${STATE}/db_migs_default"
printf '20240101000001\n20250101000002\n'      > "${STATE}/db_migs_proton"
printf '20240101000001\n20250101000002\n20260101000003\n' > "${STATE}/img_migs_new"
printf '20240101000001\n20250101000002\n'      > "${STATE}/img_migs_old"
echo "0" > "${STATE}/fail_dump"
echo "0" > "${STATE}/fail_migrate"
echo "0" > "${STATE}/bad_logs"

STUB_DOCKER="${TMP}/stub-docker"
cat > "${STUB_DOCKER}" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
STATE="${STUB_STATE}"
LOG="${STUB_LOG}"
printf 'docker %s\n' "$*" >> "${LOG}"

cmd="${1:-}"
shift || true

case "${cmd}" in
  pull)
    exit 0
    ;;
  image)
    # image inspect -f {{.Id}} <img_ref>
    ref="${@: -1}"
    if [[ "${ref}" == *"v4.20.3"* ]]; then
      cat "${STATE}/target_id"
    else
      cat "${STATE}/default_id"
    fi
    ;;
  inspect)
    fmt=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -f) fmt="$2"; shift 2 ;;
        *) ctr="$1"; shift ;;
      esac
    done
    tenant="${ctr%%-*}"
    case "${fmt}" in
      '{{.Image}}') cat "${STATE}/${tenant}_id" ;;
      '{{.Config.Image}}') cat "${STATE}/${tenant}_ref" ;;
      '{{.State.Running}}') echo "true" ;;
      *) echo "unknown" ;;
    esac
    ;;
  ps)
    printf 'default-backend img-b\ndefault-agent img-a\nproton-backend img-pb\nproton-agent img-pa\n'
    ;;
  exec)
    ctr="$1"; shift
    if [[ "$*" == *"/api"* ]]; then
      tenant="${ctr%%-*}"
      ref="$(cat "${STATE}/${tenant}_ref")"
      ver="4.15.1"
      [[ "${ref}" == *"v4.20.3"* ]] && ver="4.20.3"
      printf '{"version":"%s","queue_services":"ok","data_services":"ok"}\n' "${ver}"
    elif [[ "$*" == *"/app/login"* ]]; then
      printf '<html><script>window.__PROTON_CONFIG__={};</script></html>\n'
    fi
    ;;
  logs)
    if [[ "$(cat "${STATE}/bad_logs")" == "1" ]]; then
      echo "ActiveRecord::StatementInvalid: PG::UndefinedTable: ERROR"
    else
      echo "Puma starting in single mode... Ready"
    fi
    ;;
  run)
    # Inspecting image migrations via --rm --entrypoint sh <img_ref> -c ...
    img=""
    for a in "$@"; do
      if [[ "${a}" == reg/* ]]; then img="${a}"; fi
    done
    if [[ "${img}" == *"v4.20.3"* ]]; then
      cat "${STATE}/img_migs_new"
    else
      cat "${STATE}/img_migs_old"
    fi
    ;;
  compose)
    proj=""
    envf=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -p) proj="$2"; shift 2 ;;
        -f) shift 2 ;;
        --env-file) envf="$2"; shift 2 ;;
        *) break ;;
      esac
    done
    sub="${1:-}"; shift || true
    case "${sub}" in
      exec)
        # -T postgres <cmd...>
        while [[ "${1:-}" == -* ]]; do shift; done
        shift # postgres
        pgcmd="${1:-}"; shift || true
        case "${pgcmd}" in
          psql)
            if [[ "$*" == *"schema_migrations"* ]]; then
              db=""
              prev=""
              for a in "$@"; do
                [[ "${prev}" == "-d" ]] && db="${a}"
                prev="${a}"
              done
              t="${db#chatwoot_}"
              cat "${STATE}/db_migs_${t}"
            fi
            ;;
          pg_dump)
            [[ "$(cat "${STATE}/fail_dump")" == "1" ]] && exit 1
            echo "PGDMP-MOCK-ARCHIVE-CONTENT"
            ;;
          pg_restore)
            if [[ "$*" == *"--list"* ]]; then
              grep -q "PGDMP-MOCK-ARCHIVE-CONTENT"
            else
              db=""
              prev=""
              for a in "$@"; do
                [[ "${prev}" == "-d" ]] && db="${a}"
                prev="${a}"
              done
              t="${db#chatwoot_}"
              cat "${STATE}/img_migs_old" > "${STATE}/db_migs_${t}"
              cat >/dev/null
            fi
            ;;
        esac
        ;;
      stop)
        exit 0
        ;;
      run)
        if [[ "$*" == *"db:migrate"* ]]; then
          [[ "$(cat "${STATE}/fail_migrate")" == "1" ]] && exit 1
          cat "${STATE}/img_migs_new" > "${STATE}/db_migs_${proj}"
        fi
        ;;
      up)
        # Read target image from envf
        img="$(grep '^CHATWOOT_IMAGE=' "${envf}" | tail -n1 | cut -d= -f2-)"
        echo "${img}" > "${STATE}/${proj}_ref"
        if [[ "${img}" == *"v4.20.3"* ]]; then
          cat "${STATE}/target_id" > "${STATE}/${proj}_id"
        else
          echo "sha256:old1111111111111111" > "${STATE}/${proj}_id"
        fi
        ;;
    esac
    ;;
esac
EOF
chmod +x "${STUB_DOCKER}"

run_upg() {
  STUB_STATE="${STATE}" STUB_LOG="${LOG}" \
    PLATFORM_DOCKER_CMD="${STUB_DOCKER}" \
    PLATFORM_DEPLOY_DIR="${DEPLOY}" \
    DEPLOY_BACKUP_ROOT="${BK_ROOT}" \
    UPGRADE_MIN_FREE_KB=1 \
    PLATFORM_UPGRADE_POLL_INTERVAL=0 \
    PLATFORM_UPGRADE_POLL_MAX=2 \
    bash "${SCRIPT}" "$@"
}

pass() { printf 'PASS: %s\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }

# 1. Dry-run on proton MUST fail canary gate when default is still on v4.15.1
if out="$(run_upg --tenant proton --image reg/proton-chatwoot:v4.20.3-custom-rc1 --dry-run 2>&1)"; then
  fail "proton dry-run should fail canary gate when default is old"
fi
grep -q "canary gate failed" <<<"${out}" || fail "missing canary gate message: ${out}"
grep -q "secret-value" <<<"${out}" && fail "leaked secret in output"
pass "1. Canary gate blocks proton before default is upgraded"

# 2. Dry-run on default succeeds and detects 1 pending migration
out="$(run_upg --tenant default --image reg/proton-chatwoot:v4.20.3-custom-rc1 --dry-run 2>&1)"
grep -q "SCHEMA-MIGRATING UPGRADE (1 pending Rails migrations)" <<<"${out}" \
  || fail "expected 1 pending migration: ${out}"
grep -q "super-secret-value" <<<"${out}" && fail "leaked secret"
pass "2. Dry-run on canary detects pending Rails migration count"

# 3. Backup failure aborts BEFORE stopping any container
echo "1" > "${STATE}/fail_dump"
: > "${LOG}"
if out="$(run_upg --tenant default --image reg/proton-chatwoot:v4.20.3-custom-rc1 --apply --yes 2>&1)"; then
  fail "apply should abort when pg_dump fails"
fi
grep -q "compose.*stop" "${LOG}" && fail "should not stop containers when pg_dump fails"
echo "0" > "${STATE}/fail_dump"
pass "3. Failed pg_dump aborts cleanly before stopping containers"

# 4. Migration failure aborts and does NOT restart containers
echo "1" > "${STATE}/fail_migrate"
: > "${LOG}"
if out="$(run_upg --tenant default --image reg/proton-chatwoot:v4.20.3-custom-rc1 --apply --yes 2>&1)"; then
  fail "apply should fail when db:migrate fails"
fi
grep -q "rails db:migrate FAILED" <<<"${out}" || fail "expected migrate failure message"
grep -q " up -d " "${LOG}" && fail "should not recreate containers after failed migration"
echo "0" > "${STATE}/fail_migrate"
pass "4. Failed rails db:migrate exits without restarting half-migrated containers"

# 5. Apply on default canary succeeds end-to-end
out="$(run_upg --tenant default --image reg/proton-chatwoot:v4.20.3-custom-rc1 --apply --yes 2>&1)"
grep -q "DONE: tenant 'default' upgraded" <<<"${out}" || fail "canary apply failed: ${out}"
[[ "$(cat "${STATE}/default_ref")" == "reg/proton-chatwoot:v4.20.3-custom-rc1" ]] || fail "default not upgraded"
pass "5. Canary apply migrates DB, upgrades default, and passes verify"

# 6. Now proton dry-run PASSES canary gate
out="$(run_upg --tenant proton --image reg/proton-chatwoot:v4.20.3-custom-rc1 --dry-run 2>&1)"
grep -q "canary gate passed" <<<"${out}" || fail "proton canary gate should pass now: ${out}"
pass "6. Proton canary gate passes once default runs matching image digest"

# 7. Proton apply with --yes is REFUSED when migrations are pending (requires typed confirmation)
if out="$(run_upg --tenant proton --image reg/proton-chatwoot:v4.20.3-custom-rc1 --apply --yes 2>&1)"; then
  fail "proton schema-migrating apply should refuse --yes"
fi
grep -q -- "--yes is refused" <<<"${out}" || fail "expected --yes refusal: ${out}"
pass "7. Non-canary schema-migrating apply refuses --yes"

# 8. Proton apply succeeds with typed confirmation
out="$(printf 'proton\n' | run_upg --tenant proton --image reg/proton-chatwoot:v4.20.3-custom-rc1 --apply 2>&1)"
grep -q "DONE: tenant 'proton' upgraded" <<<"${out}" || fail "proton apply failed: ${out}"
PROTON_BK="$(ls -1d "${BK_ROOT}"/upgrade-proton-* | sort -r | head -n1)"
[[ -f "${PROTON_BK}/manifest.sha256" ]] || fail "missing manifest.sha256"
pass "8. Proton apply succeeds with typed confirmation and verified backup"

# 9. Verify detects fatal log lines
echo "1" > "${STATE}/bad_logs"
if out="$(run_upg --tenant proton --image reg/proton-chatwoot:v4.20.3-custom-rc1 --verify 2>&1)"; then
  fail "verify should fail on fatal log lines"
fi
echo "0" > "${STATE}/bad_logs"
run_upg --tenant proton --image reg/proton-chatwoot:v4.20.3-custom-rc1 --verify >/dev/null
pass "9. Verify catches fatal log errors and passes when healthy"

# 10. Rollback refuses tampered backup archive
cp "${PROTON_BK}/chatwoot_proton.dump" "${PROTON_BK}/chatwoot_proton.dump.ok"
echo "CORRUPTED" > "${PROTON_BK}/chatwoot_proton.dump"
sed -i.bak 's|v4.20.3-custom-rc1|v4.15.1-custom-rc33|' "${DEPLOY}/tenants/proton.env"
if out="$(printf 'proton\n' | run_upg --tenant proton --rollback "${PROTON_BK}" 2>&1)"; then
  fail "rollback should refuse tampered archive"
fi
grep -q "checksum mismatch" <<<"${out}" || fail "expected checksum mismatch: ${out}"
mv "${PROTON_BK}/chatwoot_proton.dump.ok" "${PROTON_BK}/chatwoot_proton.dump"
pass "10. Rollback refuses tampered backup before touching containers"

# 11. Rollback refuses --yes for non-canary DB restore, succeeds with typed confirmation
if out="$(run_upg --tenant proton --rollback "${PROTON_BK}" --yes 2>&1)"; then
  fail "non-canary DB rollback should refuse --yes"
fi
: > "${LOG}"
out="$(printf 'proton\n' | run_upg --tenant proton --rollback "${PROTON_BK}" 2>&1)"
grep -q "DONE: tenant 'proton' rolled back" <<<"${out}" || fail "proton rollback failed: ${out}"
grep -q "DROP DATABASE" "${LOG}" || fail "schema rollback must drop & recreate DB cleanly"
[[ "$(cat "${STATE}/proton_ref")" == "reg/proton-chatwoot:v4.15.1-custom-rc33" ]] || fail "proton ref not reverted"
pass "11. Schema rollback restores DB cleanly and reverts proton image"

# 12. Zero-migration swap skips db:migrate on apply and skips DB restore on rollback
printf '20240101000001\n20250101000002\n' > "${STATE}/img_migs_new"
sed -i.bak 's|v4.15.1-custom-rc33|v4.20.3-custom-rc1|' "${DEPLOY}/tenants/proton.env"
: > "${LOG}"
out="$(run_upg --tenant proton --image reg/proton-chatwoot:v4.20.3-custom-rc1 --apply --yes 2>&1)"
grep -q "0 pending migrations; skipping db:migrate" <<<"${out}" || fail "expected 0-migration skip: ${out}"
grep -q "db:migrate" "${LOG}" && fail "should not run db:migrate on 0-migration swap"
SWAP_BK="$(ls -1d "${BK_ROOT}"/upgrade-proton-* | sort -r | head -n1)"
sed -i.bak 's|v4.20.3-custom-rc1|v4.15.1-custom-rc33|' "${DEPLOY}/tenants/proton.env"
: > "${LOG}"
out="$(run_upg --tenant proton --rollback "${SWAP_BK}" --yes 2>&1)"
grep -q "Skipping DB restore" <<<"${out}" || fail "expected DB restore skip on 0-migration rollback: ${out}"
grep -q "DROP DATABASE" "${LOG}" && fail "should not drop DB on 0-migration rollback"
pass "12. Zero-migration swap skips db:migrate and image-only rollback skips DB drop"

echo "ALL 12 UPGRADE MECHANISM TESTS PASSED"
