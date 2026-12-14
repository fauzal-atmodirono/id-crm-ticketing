#!/usr/bin/env bash
# Full-auto, canary-gated Chatwoot updater & auto-rollback runner for the GCE VM.
#
# Runs on a systemd timer (or manually / via CI SSH trigger) and enforces safe
# multi-tenant rollouts across deploy/tenants/*.env:
#
#   1. Polls Artifact Registry (via VM metadata OAuth token + Docker V2 tags API,
#      falling back to `gcloud artifacts docker tags list` if requested) for the
#      highest semantic `vX.Y.Z-custom[-rcN]` tag on the configured repository.
#   2. Canary stage (`CANARY_TENANT`, default: `default`):
#      - Immediately upgrades the canary tenant whenever a newer tag appears.
#      - Uses `upgrade-chatwoot.sh --apply --yes --update-env` (verified pg_dump
#        backup before stopping containers, runs `rails db:migrate` if needed,
#        verifies `/api`, `/app/login`, 0 pending migrations, and clean logs).
#      - Auto-rollback: if `--apply` or `--verify` fails and a backup directory
#        was created, automatically runs `upgrade-chatwoot.sh --rollback <dir>
#        --yes --update-env`, marks the image tag as poisoned in STATE_DIR so
#        the timer will not retry-loop on a broken build, and fires an alert.
#      - Records the UTC epoch when the canary became healthy on that image.
#   3. Full-auto tenant promotion (`tenants/*.env` except `example.env` & canary):
#      - Waits until BOTH:
#          a) Canary is currently running and healthy on the target image digest,
#          b) Canary has baked for >= `CANARY_BAKE_SECONDS` (default: 3600 = 1h),
#          c) Current local time in `PROMOTE_TIMEZONE` (default: Asia/Jakarta) is
#             inside the off-hours maintenance window `PROMOTE_WINDOW_HOURS`
#             (default: 01..04, i.e. 01:00–04:59 WIB; set `any` or pass `--now`
#             to promote immediately).
#      - Upgrades each remaining tenant via `upgrade-chatwoot.sh --apply --yes
#        --update-env --auto-promote`.
#      - Auto-rollback: on failure, automatically rolls that tenant back from its
#        verified backup, poisons the tag, alerts, and halts promotion to any
#        remaining tenants.
#
# Usage:
#   deploy/scripts/auto-upgrade-chatwoot.sh [--dry-run] [--now] [--image <ref>]
set -euo pipefail

DEPLOY_DIR="${PLATFORM_DEPLOY_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
UPGRADE_SCRIPT="${UPGRADE_SCRIPT:-${DEPLOY_DIR}/scripts/upgrade-chatwoot.sh}"
STATE_DIR="${AUTO_UPGRADE_STATE_DIR:-/var/lib/platform-chatwoot-updater}"
LOCK_FILE="${STATE_DIR}/updater.lock"

AR_HOST="${CHATWOOT_AR_HOST:-asia-southeast2-docker.pkg.dev}"
AR_REPO="${CHATWOOT_AR_REPO:-nbs-presales/proton-images/proton-chatwoot}"
CANARY_TENANT="${CANARY_TENANT:-default}"
CANARY_BAKE_SECONDS="${CANARY_BAKE_SECONDS:-3600}"
PROMOTE_TIMEZONE="${PROMOTE_TIMEZONE:-Asia/Jakarta}"
# Space-separated 2-digit hours (00..23) in PROMOTE_TIMEZONE, or "any".
PROMOTE_WINDOW_HOURS="${PROMOTE_WINDOW_HOURS:-01 02 03 04}"
ALERT_WEBHOOK="${AUTO_UPGRADE_ALERT_WEBHOOK:-}"

# Test seams (never set in production).
CURL_BIN="${PLATFORM_CURL_CMD:-curl}"

DRY_RUN=0
PROMOTE_NOW=0
EXPLICIT_IMAGE=""

say() { printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { printf '[%s] ERROR: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; exit 1; }

alert() {
  local msg="$1"
  say "ALERT: ${msg}" >&2
  logger -t chatwoot-auto-upgrade "ALERT: ${msg}" 2>/dev/null || true
  if [[ -n "${ALERT_WEBHOOK}" ]]; then
    "${CURL_BIN}" -fsS -m 15 -X POST -H 'Content-Type: application/json' \
      --data "$(printf '{"text":"chatwoot-auto-upgrade: %s"}' "${msg//\"/\'}")" \
      "${ALERT_WEBHOOK}" >/dev/null 2>&1 || true
  fi
}

usage() {
  cat <<'EOF'
Canary-gated full-auto Chatwoot updater and auto-rollback runner.

  --dry-run       Resolve latest image and print planned actions without modifying anything
  --now           Bypass CANARY_BAKE_SECONDS and PROMOTE_WINDOW_HOURS (promote immediately)
  --image <ref>   Target a specific image ref instead of polling Artifact Registry
  -h, --help      Show this help text
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --now) PROMOTE_NOW=1; shift ;;
    --image) EXPLICIT_IMAGE="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument '$1'" ;;
  esac
done

mkdir -p "${STATE_DIR}/poisoned" "${STATE_DIR}/canary-ready"

# Single-instance lock (portable mkdir lock if flock is unavailable).
if command -v flock >/dev/null 2>&1; then
  exec 9>"${LOCK_FILE}"
  flock -n 9 || { say "another auto-upgrade-chatwoot run is active; exiting"; exit 0; }
else
  LOCK_DIR="${LOCK_FILE}.d"
  if ! mkdir "${LOCK_DIR}" 2>/dev/null; then
    say "another auto-upgrade-chatwoot run is active; exiting"
    exit 0
  fi
  trap 'rmdir "${LOCK_DIR}" 2>/dev/null || true' EXIT
fi

env_value_of() {
  local file="$1" key="$2" line
  line="$(grep -E "^${key}=" "${file}" | tail -n1 || true)"
  line="${line#*=}"
  line="${line%\"}"
  line="${line#\"}"
  line="${line%\'}"
  line="${line#\'}"
  printf '%s' "${line}"
}

tag_key() {
  printf '%s' "$1" | tr '/:@' '___'
}

# Rank `vMAJOR.MINOR.PATCH-custom[-rcN]` tags so v4.20.3-custom-rc2 > v4.20.3-custom-rc1 > v4.15.1-custom-rc99.
# Unsuffixed `v4.20.3-custom` ranks above `-rcN` of the same upstream version (rc=999999).
select_latest_tag() {
  python3 -c '
import re, sys
pat = re.compile(r"^v(\d+)\.(\d+)\.(\d+)-custom(?:-rc(\d+))?$")
best_key = None
best_tag = ""
for raw in sys.stdin:
    tag = raw.strip()
    m = pat.match(tag)
    if not m:
        continue
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    rc = int(m.group(4)) if m.group(4) is not None else 999999
    key = (major, minor, patch, rc)
    if best_key is None or key > best_key:
        best_key = key
        best_tag = tag
if best_tag:
    print(best_tag)
'
}

discover_latest_image() {
  if [[ -n "${EXPLICIT_IMAGE}" ]]; then
    printf '%s\n' "${EXPLICIT_IMAGE}"
    return 0
  fi
  local token_json token tags_json latest_tag
  if [[ -n "${AUTO_UPGRADE_TAGS_override:-}" ]]; then
    latest_tag="$(printf '%s\n' "${AUTO_UPGRADE_TAGS_override}" | tr ',' '\n' | select_latest_tag)"
  else
    token_json="$("${CURL_BIN}" -fsS -m 10 -H "Metadata-Flavor: Google" \
      "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token" 2>/dev/null || true)"
    token="$(printf '%s' "${token_json}" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("access_token",""))' 2>/dev/null || true)"
    if [[ -n "${token}" ]]; then
      tags_json="$("${CURL_BIN}" -fsS -m 15 -H "Authorization: Bearer ${token}" \
        "https://${AR_HOST}/v2/${AR_REPO}/tags/list" 2>/dev/null || true)"
      latest_tag="$(printf '%s' "${tags_json}" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print("\n".join(d.get("tags") or []))' | select_latest_tag)"
    elif command -v gcloud >/dev/null 2>&1; then
      latest_tag="$(gcloud artifacts docker tags list "${AR_HOST}/${AR_REPO}" --format='value(tag.basename())' --quiet 2>/dev/null | select_latest_tag)"
    else
      die "cannot obtain GCE metadata token and gcloud is not installed"
    fi
  fi
  [[ -n "${latest_tag}" ]] || die "no matching vX.Y.Z-custom[-rcN] tags found in ${AR_HOST}/${AR_REPO}"
  printf '%s/%s:%s\n' "${AR_HOST}" "${AR_REPO}" "${latest_tag}"
}

in_maintenance_window() {
  if [[ "${PROMOTE_NOW}" -eq 1 || "${PROMOTE_WINDOW_HOURS}" == "any" ]]; then
    return 0
  fi
  local cur_hour h
  cur_hour="$(TZ="${PROMOTE_TIMEZONE}" date +%H)"
  for h in ${PROMOTE_WINDOW_HOURS}; do
    if [[ "${cur_hour}" == "${h}" ]]; then
      return 0
    fi
  done
  return 1
}

run_tenant_upgrade() {
  local tenant="$1" target_img="$2" is_canary="$3" out_file rc bk_dir
  local -a extra_flags=(--yes --update-env)
  [[ "${is_canary}" == "0" ]] && extra_flags+=(--auto-promote)

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    say "[dry-run] would upgrade tenant '${tenant}' -> ${target_img}"
    "${UPGRADE_SCRIPT}" --tenant "${tenant}" --image "${target_img}" --canary-tenant "${CANARY_TENANT}" --dry-run
    return 0
  fi

  out_file="$(mktemp)"
  set +e
  "${UPGRADE_SCRIPT}" --tenant "${tenant}" --image "${target_img}" --canary-tenant "${CANARY_TENANT}" \
    --apply "${extra_flags[@]}" >"${out_file}" 2>&1
  rc=$?
  set -e
  cat "${out_file}"

  if [[ "${rc}" -eq 0 ]]; then
    rm -f "${out_file}"
    say "ok: tenant '${tenant}' upgraded cleanly to ${target_img}"
    return 0
  fi

  # Extract verified backup directory if --apply reached the backup milestone.
  bk_dir="$(sed -n 's/^ok: verified backup saved in //p' "${out_file}" | tail -n1)"
  rm -f "${out_file}"

  printf '%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ) failed on tenant=${tenant}" > "${STATE_DIR}/poisoned/$(tag_key "${target_img}")"
  alert "upgrade FAILED on tenant '${tenant}' for ${target_img} (exit ${rc}); poisoning tag"

  if [[ -n "${bk_dir}" && -d "${bk_dir}" ]]; then
    say "==> Initiating automatic rollback for tenant '${tenant}' from ${bk_dir}"
    if "${UPGRADE_SCRIPT}" --tenant "${tenant}" --canary-tenant "${CANARY_TENANT}" \
         --rollback "${bk_dir}" "${extra_flags[@]}"; then
      alert "automatic rollback SUCCEEDED for tenant '${tenant}' using ${bk_dir}"
    else
      alert "CRITICAL: automatic rollback FAILED for tenant '${tenant}' (backup: ${bk_dir})"
    fi
  else
    say "note: failure occurred before container stop / backup milestone; live containers untouched"
  fi
  return 1
}

cd "${DEPLOY_DIR}"

TARGET_IMAGE="$(discover_latest_image)"
KEY="$(tag_key "${TARGET_IMAGE}")"
say "latest verified image in registry: ${TARGET_IMAGE}"

if [[ -f "${STATE_DIR}/poisoned/${KEY}" ]]; then
  say "SKIP: ${TARGET_IMAGE} is marked poisoned ($(cat "${STATE_DIR}/poisoned/${KEY}")). Push a new tag or remove ${STATE_DIR}/poisoned/${KEY} after fixing."
  exit 0
fi

# ---------------------------------------------------------------------------
# Stage 1: Canary tenant
# ---------------------------------------------------------------------------
CANARY_ENV="tenants/${CANARY_TENANT}.env"
if [[ ! -f "${CANARY_ENV}" ]]; then
  die "canary env ${DEPLOY_DIR}/${CANARY_ENV} not found"
fi

CANARY_CURRENT="$(env_value_of "${CANARY_ENV}" CHATWOOT_IMAGE)"
READY_STAMP_FILE="${STATE_DIR}/canary-ready/${KEY}"

if [[ "${CANARY_CURRENT}" != "${TARGET_IMAGE}" ]]; then
  say "==> Stage 1 (Canary): upgrading '${CANARY_TENANT}' from ${CANARY_CURRENT:-<unset>} -> ${TARGET_IMAGE}"
  run_tenant_upgrade "${CANARY_TENANT}" "${TARGET_IMAGE}" 1 || exit 1
  if [[ "${DRY_RUN}" -eq 0 ]]; then
    date -u +%s > "${READY_STAMP_FILE}"
  fi
else
  if [[ ! -f "${READY_STAMP_FILE}" && "${DRY_RUN}" -eq 0 ]]; then
    # Verify once and record baseline ready timestamp for pre-existing image.
    if "${UPGRADE_SCRIPT}" --tenant "${CANARY_TENANT}" --image "${TARGET_IMAGE}" --verify >/dev/null 2>&1; then
      date -u +%s > "${READY_STAMP_FILE}"
    fi
  fi
  say "ok: canary '${CANARY_TENANT}' already on ${TARGET_IMAGE}"
fi

# ---------------------------------------------------------------------------
# Stage 2: Full-auto promotion to all other tenants
# ---------------------------------------------------------------------------
shopt -s nullglob
OTHER_TENANTS=()
for ef in tenants/*.env; do
  base="$(basename "${ef}")"
  [[ "${base}" == "example.env" ]] && continue
  t="$(env_value_of "${ef}" TENANT)"
  [[ -z "${t}" || "${t}" == "${CANARY_TENANT}" ]] && continue
  cur="$(env_value_of "${ef}" CHATWOOT_IMAGE)"
  if [[ "${cur}" != "${TARGET_IMAGE}" ]]; then
    OTHER_TENANTS+=("${t}")
  fi
done

if [[ "${#OTHER_TENANTS[@]}" -eq 0 ]]; then
  say "ok: all tenants are up to date on ${TARGET_IMAGE}"
  exit 0
fi

say "tenants pending promotion to ${TARGET_IMAGE}: ${OTHER_TENANTS[*]}"

if [[ "${DRY_RUN}" -eq 0 && "${PROMOTE_NOW}" -ne 1 ]]; then
  NOW_EPOCH="$(date -u +%s)"
  READY_EPOCH="$(cat "${READY_STAMP_FILE}" 2>/dev/null || echo "${NOW_EPOCH}")"
  BAKED=$(( NOW_EPOCH - READY_EPOCH ))
  if [[ "${BAKED}" -lt "${CANARY_BAKE_SECONDS}" ]]; then
    say "deferring promotion: canary '${CANARY_TENANT}' has baked ${BAKED}s (< ${CANARY_BAKE_SECONDS}s required)"
    exit 0
  fi
  if ! in_maintenance_window; then
    say "deferring promotion: current ${PROMOTE_TIMEZONE} hour ($(TZ="${PROMOTE_TIMEZONE}" date +%H)) outside window (${PROMOTE_WINDOW_HOURS})"
    exit 0
  fi
fi

# Re-verify canary right before promoting non-canary tenants.
if [[ "${DRY_RUN}" -eq 0 ]]; then
  "${UPGRADE_SCRIPT}" --tenant "${CANARY_TENANT}" --image "${TARGET_IMAGE}" --verify \
    || die "canary '${CANARY_TENANT}' failed pre-promotion health check; aborting promotion"
fi

for t in "${OTHER_TENANTS[@]}"; do
  say "==> Stage 2 (Auto-Promote): upgrading tenant '${t}' -> ${TARGET_IMAGE}"
  run_tenant_upgrade "${t}" "${TARGET_IMAGE}" 0 || exit 1
done

say "DONE: full-auto rollout of ${TARGET_IMAGE} complete across all tenants"
