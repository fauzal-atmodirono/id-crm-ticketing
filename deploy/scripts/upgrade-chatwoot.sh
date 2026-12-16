#!/usr/bin/env bash
# Safe, repeatable Chatwoot upgrade & rollback mechanism for multi-tenant VMs.
#
# Handles BOTH same-minor custom patch swaps (0 Rails migrations, e.g. rc33 -> rc34)
# and upstream Chatwoot version jumps (N Rails migrations, e.g. v4.15.1 -> v4.20.3).
#
# Safety guarantees:
#   1. Dry-run is the default (--dry-run): zero writes, zero container stops.
#   2. Never edits tenants/<tenant>.env silently (operator updates CHATWOOT_IMAGE).
#   3. Enforces a canary gate for non-canary tenants: target image ID must already
#      be running and healthy on --canary-tenant (default: "default").
#   4. Verified pre-upgrade backup before stopping anything: pg_dump -Fc +
#      pg_restore --list + SHA-256 manifest + env/image/other-container snapshots.
#   5. Isolates the blast radius: touches ONLY <tenant>-chatwoot-rails and
#      <tenant>-chatwoot-sidekiq, and asserts backend, agent, and all other
#      tenants stayed on identical container images.
#   6. Clean schema-aware rollback (--rollback <backup-dir>): restores the
#      verified DB dump (dropping orphaned migration tables) when migrations ran,
#      or performs an image-only rollback for zero-migration swaps.
#   7. Never prints secrets — only image refs, migration counts, and status lines.
#
# Usage:
#   deploy/scripts/upgrade-chatwoot.sh --tenant <name> --image <ref> [--dry-run]
#   deploy/scripts/upgrade-chatwoot.sh --tenant <name> --image <ref> --apply [--yes]
#   deploy/scripts/upgrade-chatwoot.sh --tenant <name> --image <ref> --verify
#   deploy/scripts/upgrade-chatwoot.sh --tenant <name> --rollback <backup-dir> [--yes]
set -euo pipefail

DEPLOY_DIR="${PLATFORM_DEPLOY_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
INFRA_PROJECT="${INFRA_PROJECT:-platform-infra}"
INFRA_FILE="${INFRA_FILE:-docker-compose.infra.yml}"
TENANT_FILE="${TENANT_FILE:-docker-compose.tenant.yml}"
BACKUP_ROOT="${DEPLOY_BACKUP_ROOT:-/backups}"
MIN_FREE_KB="${UPGRADE_MIN_FREE_KB:-2097152}"  # 2 GiB
POLL_INTERVAL="${PLATFORM_UPGRADE_POLL_INTERVAL:-5}"
POLL_MAX="${PLATFORM_UPGRADE_POLL_MAX:-60}"
# Test seam: overridable in unit tests; never set in production.
DOCKER="${PLATFORM_DOCKER_CMD:-docker}"

TENANT=""
IMAGE=""
MODE="dry-run"
ROLLBACK_DIR=""
CANARY_TENANT="default"
ASSUME_YES=0
FORCE_DB_RESTORE=0
UPDATE_ENV=0
AUTO_PROMOTE=0

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Upgrade or roll back one tenant's Chatwoot containers (rails + sidekiq).
Dry run is the default; nothing changes until --apply or --rollback is passed.

  --tenant <name>         Target tenant (required, e.g. default, proton)
  --image <ref>           Target Chatwoot image ref (required for dry-run/apply/verify)
  --dry-run               Check env, canary gate, disk, and pending migrations (default)
  --apply                 Take verified backup, stop, migrate if needed, recreate, verify
  --verify                Verify running image, /api health, 0 pending migrations, /app/login
  --rollback <dir>        Roll back using a backup directory created by --apply
  --canary-tenant <name>  Require target image to be healthy on this tenant first
                          (default: "default"; use "none" to bypass explicitly)
  --restore-db            On --rollback, force DB restore even if 0 migrations ran
  --yes                   Skip typed confirmation (allowed on canary or zero-migration
                          rollback; REFUSED on in-place DB rollback of non-canary tenant
                          unless --auto-promote is also passed)
  --update-env            Atomically update CHATWOOT_IMAGE in tenants/<tenant>.env after
                          pre-flight checks and backup snapshot (for automated runs)
  --auto-promote          Allow unattended --yes on non-canary schema-migrating apply or
                          auto-rollback (intended for auto-upgrade-chatwoot.sh after
                          canary bake verification)
  -h, --help              Show this help text

Examples:
  # 1. Canary upgrade on default
  deploy/scripts/upgrade-chatwoot.sh --tenant default --image <reg>/proton-chatwoot:v4.20.3-custom-rc1 --dry-run
  deploy/scripts/upgrade-chatwoot.sh --tenant default --image <reg>/proton-chatwoot:v4.20.3-custom-rc1 --apply --yes

  # 2. Promote exact same image to proton (gated on default canary)
  deploy/scripts/upgrade-chatwoot.sh --tenant proton --image <reg>/proton-chatwoot:v4.20.3-custom-rc1 --dry-run
  deploy/scripts/upgrade-chatwoot.sh --tenant proton --image <reg>/proton-chatwoot:v4.20.3-custom-rc1 --apply

  # 3. Roll back if verification fails
  deploy/scripts/upgrade-chatwoot.sh --tenant proton --rollback /backups/upgrade-proton-YYYYMMDD-HHMMSS
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tenant) TENANT="${2:-}"; shift 2 ;;
    --image) IMAGE="${2:-}"; shift 2 ;;
    --dry-run) MODE="dry-run"; shift ;;
    --apply) MODE="apply"; shift ;;
    --verify) MODE="verify"; shift ;;
    --rollback) MODE="rollback"; ROLLBACK_DIR="${2:-}"; shift 2 ;;
    --canary-tenant) CANARY_TENANT="${2:-}"; shift 2 ;;
    --restore-db) FORCE_DB_RESTORE=1; shift ;;
    --yes) ASSUME_YES=1; shift ;;
    --update-env) UPDATE_ENV=1; shift ;;
    --auto-promote) AUTO_PROMOTE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument '$1'" ;;
  esac
done

[[ -n "${TENANT}" ]] || { usage >&2; die "--tenant is required"; }
[[ "${TENANT}" =~ ^[a-z][a-z0-9]*$ ]] || die "--tenant must match ^[a-z][a-z0-9]*\$ (got '${TENANT}')"
if [[ "${CANARY_TENANT}" != "none" && ! "${CANARY_TENANT}" =~ ^[a-z][a-z0-9]*$ ]]; then
  die "--canary-tenant must be 'none' or match ^[a-z][a-z0-9]*\$ (got '${CANARY_TENANT}')"
fi

case "${MODE}" in
  dry-run|apply|verify)
    [[ -n "${IMAGE}" ]] || { usage >&2; die "--image is required for --${MODE}"; }
    ;;
  rollback)
    [[ -n "${ROLLBACK_DIR}" ]] || { usage >&2; die "--rollback requires <backup-dir>"; }
    [[ -d "${ROLLBACK_DIR}" ]] || die "backup directory not found: ${ROLLBACK_DIR}"
    ;;
esac

cd "${DEPLOY_DIR}"

ENV_FILE="tenants/${TENANT}.env"
[[ -f "${ENV_FILE}" ]] || die "tenant env file not found: ${DEPLOY_DIR}/${ENV_FILE}"

RAILS_CTR="${TENANT}-chatwoot-rails"
SIDEKIQ_CTR="${TENANT}-chatwoot-sidekiq"
DB_NAME="chatwoot_${TENANT}"

compose_tenant() {
  "${DOCKER}" compose -p "${TENANT}" -f "${TENANT_FILE}" --env-file "${ENV_FILE}" "$@"
}

pg() {
  "${DOCKER}" compose -p "${INFRA_PROJECT}" -f "${INFRA_FILE}" exec -T postgres "$@"
}

sha256_gen() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  else
    shasum -a 256 "$@"
  fi
}

sha256_check() {
  local manifest="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c "${manifest}" >/dev/null
  else
    shasum -a 256 -c "${manifest}" >/dev/null
  fi
}

env_value() {
  local key="$1" line
  line="$(grep -E "^${key}=" "${ENV_FILE}" | tail -n1 || true)"
  line="${line#*=}"
  line="${line%\"}"
  line="${line#\"}"
  line="${line%\'}"
  line="${line#\'}"
  printf '%s' "${line}"
}

# Atomically rewrite only CHATWOOT_IMAGE= in ENV_FILE without sed -i pitfalls.
set_chatwoot_image_env() {
  local new_img="$1" tmp
  tmp="$(mktemp "${ENV_FILE}.tmp.XXXXXX")"
  awk -v val="${new_img}" '
    BEGIN { found = 0 }
    /^CHATWOOT_IMAGE=/ {
      if (!found) {
        print "CHATWOOT_IMAGE=" val
        found = 1
      }
      next
    }
    { print }
    END {
      if (!found) {
        print "CHATWOOT_IMAGE=" val
      }
    }
  ' "${ENV_FILE}" > "${tmp}"
  chmod 600 "${tmp}" 2>/dev/null || true
  mv "${tmp}" "${ENV_FILE}"
  say "ok: updated CHATWOOT_IMAGE=${new_img} in ${ENV_FILE}"
}

ctr_image_id() {
  "${DOCKER}" inspect -f '{{.Image}}' "$1" 2>/dev/null || echo "none"
}

ctr_image_ref() {
  "${DOCKER}" inspect -f '{{.Config.Image}}' "$1" 2>/dev/null || echo "none"
}

img_id_of() {
  "${DOCKER}" image inspect -f '{{.Id}}' "$1" 2>/dev/null || echo "none"
}

tag_of() {
  printf '%s' "$1" | sed 's#.*:##'
}

# Snapshot every running/stopped platform container EXCEPT the target tenant's
# chatwoot-rails and chatwoot-sidekiq so we can prove zero collateral drift.
others_snapshot() {
  "${DOCKER}" ps -a --format '{{.Names}} {{.Image}}' 2>/dev/null \
    | awk -v r="${RAILS_CTR}" -v s="${SIDEKIQ_CTR}" '$1 != r && $1 != s { print }' \
    | sort
}

others_unchanged() {
  local before="$1" after
  after="$(others_snapshot)"
  if [[ "${after}" == "${before}" ]]; then
    say "ok: all other containers (${TENANT}-backend, ${TENANT}-agent, other tenants) untouched"
    return 0
  fi
  say "FAIL: unexpected container change detected:" >&2
  diff -u <(printf '%s\n' "${before}") <(printf '%s\n' "${after}") >&2 || true
  return 1
}

check_disk_space() {
  local check_dir="${BACKUP_ROOT}" avail_kb
  [[ -d "${check_dir}" ]] || check_dir="$(dirname "${check_dir}")"
  avail_kb="$(df -Pk "${check_dir}" | awk 'NR==2 { print $4 }')"
  if [[ -z "${avail_kb}" || "${avail_kb}" -lt "${MIN_FREE_KB}" ]]; then
    die "insufficient free space under ${check_dir}: ${avail_kb:-0} KiB available, need at least ${MIN_FREE_KB} KiB"
  fi
  say "ok: disk headroom under ${check_dir}: $(( avail_kb / 1024 )) MiB free"
}

check_canary_gate() {
  if [[ "${CANARY_TENANT}" == "none" ]]; then
    say "WARN: canary gate bypassed (--canary-tenant none)"
    return 0
  fi
  if [[ "${TENANT}" == "${CANARY_TENANT}" ]]; then
    say "ok: target tenant '${TENANT}' is the canary tenant"
    return 0
  fi
  local canary_ctr="${CANARY_TENANT}-chatwoot-rails"
  local target_id canary_id canary_api
  target_id="$(img_id_of "${IMAGE}")"
  canary_id="$(ctr_image_id "${canary_ctr}")"
  if [[ "${canary_id}" == "none" ]]; then
    die "canary gate failed: ${canary_ctr} is not running. Upgrade '${CANARY_TENANT}' first, or pass --canary-tenant none."
  fi
  if [[ "${target_id}" == "none" || "${canary_id}" != "${target_id}" ]]; then
    die "canary gate failed: ${canary_ctr} is on $(ctr_image_ref "${canary_ctr}") (${canary_id}), not target ${IMAGE} (${target_id}). Promote '${CANARY_TENANT}' first or pass --canary-tenant none."
  fi
  canary_api="$("${DOCKER}" exec "${canary_ctr}" wget -qO- http://127.0.0.1:3000/api 2>/dev/null || true)"
  if ! printf '%s' "${canary_api}" | grep -q '"data_services":"ok"'; then
    die "canary gate failed: ${canary_ctr} /api is not healthy"
  fi
  say "ok: canary gate passed (${canary_ctr} is healthy on matching image digest ${canary_id:0:19})"
}

# Read-only diff of image db/migrate timestamps vs Postgres schema_migrations.
pending_migrations() {
  local target_img="$1" img_migs db_migs
  img_migs="$("${DOCKER}" run --rm --entrypoint sh "${target_img}" -c \
    'ls /app/db/migrate/*.rb 2>/dev/null | sed -n "s|.*/\([0-9][0-9]*\)_.*|\1|p" | sort -u')" \
    || die "failed to inspect /app/db/migrate inside ${target_img}"
  db_migs="$(pg psql -tAX -U postgres -d "${DB_NAME}" \
    -c "SELECT version FROM schema_migrations ORDER BY 1" 2>/dev/null | tr -d '\r' | sort -u)" \
    || die "failed to read schema_migrations from ${DB_NAME}"
  comm -23 <(printf '%s\n' "${img_migs}" | sed '/^$/d') <(printf '%s\n' "${db_migs}" | sed '/^$/d')
}

rails_api_json() {
  "${DOCKER}" exec "${RAILS_CTR}" wget -qO- http://127.0.0.1:3000/api 2>/dev/null || true
}

wait_healthy() {
  local i api_json login_html running
  for i in $(seq 1 "${POLL_MAX}"); do
    api_json="$(rails_api_json)"
    if printf '%s' "${api_json}" | grep -q '"data_services":"ok"' \
       && printf '%s' "${api_json}" | grep -q '"queue_services":"ok"'; then
      say "ok: ${RAILS_CTR} /api healthy: ${api_json}"
      break
    fi
    if [[ "${i}" -eq "${POLL_MAX}" ]]; then
      say "FAIL: ${RAILS_CTR} /api did not become healthy" >&2
      "${DOCKER}" logs "${RAILS_CTR}" --tail 40 2>&1 | cut -c1-200 >&2 || true
      return 1
    fi
    sleep "${POLL_INTERVAL}"
  done

  for i in $(seq 1 "${POLL_MAX}"); do
    running="$("${DOCKER}" inspect -f '{{.State.Running}}' "${SIDEKIQ_CTR}" 2>/dev/null || echo false)"
    if [[ "${running}" == "true" ]]; then
      say "ok: ${SIDEKIQ_CTR} running"
      break
    fi
    if [[ "${i}" -eq "${POLL_MAX}" ]]; then
      say "FAIL: ${SIDEKIQ_CTR} is not running" >&2
      return 1
    fi
    sleep "${POLL_INTERVAL}"
  done

  login_html="$("${DOCKER}" exec "${RAILS_CTR}" wget -qO- http://127.0.0.1:3000/app/login 2>/dev/null || true)"
  if printf '%s' "${login_html}" | grep -q '__PROTON_CONFIG__'; then
    say "ok: /app/login returns 200 with __PROTON_CONFIG__"
  elif printf '%s' "${login_html}" | grep -q 'action="/installation/onboarding"' \
       && "${DOCKER}" exec "${RAILS_CTR}" grep -q '__PROTON_CONFIG__' /app/app/views/layouts/vueapp.html.erb 2>/dev/null; then
    say "ok: fresh installation redirects /app/login -> /installation/onboarding (200) and vueapp.html.erb has __PROTON_CONFIG__"
  else
    say "FAIL: /app/login missing __PROTON_CONFIG__ (or non-200)" >&2
    return 1
  fi
}

verify_tenant() {
  local expected_img="$1" rem count fatal_logs
  [[ "$(ctr_image_ref "${RAILS_CTR}")" == "${expected_img}" ]] \
    || die "${RAILS_CTR} is on $(ctr_image_ref "${RAILS_CTR}"), expected ${expected_img}"
  [[ "$(ctr_image_ref "${SIDEKIQ_CTR}")" == "${expected_img}" ]] \
    || die "${SIDEKIQ_CTR} is on $(ctr_image_ref "${SIDEKIQ_CTR}"), expected ${expected_img}"
  say "ok: ${RAILS_CTR} and ${SIDEKIQ_CTR} running ${expected_img}"

  wait_healthy || return 1

  rem="$(pending_migrations "${expected_img}")"
  count="$(printf '%s\n' "${rem}" | sed '/^$/d' | wc -l | tr -d '[:space:]')"
  if [[ "${count}" -ne 0 ]]; then
    die "verify failed: ${count} pending migration(s) remain in ${DB_NAME}"
  fi
  say "ok: 0 pending migrations in ${DB_NAME}"

  fatal_logs="$("${DOCKER}" logs "${RAILS_CTR}" --tail 100 2>&1 \
    | grep -E 'ActiveRecord::StatementInvalid|PG::UndefinedTable|PG::UndefinedColumn|FATAL:' || true)"
  if [[ -n "${fatal_logs}" ]]; then
    say "FAIL: fatal errors found in ${RAILS_CTR} logs:" >&2
    printf '%s\n' "${fatal_logs}" | head -n 10 | cut -c1-200 >&2
    return 1
  fi
  say "ok: no fatal DB/boot errors in recent ${RAILS_CTR} logs"
}

confirm_action() {
  local prompt="$1" allow_yes="$2" confirm=""
  if [[ "${ASSUME_YES}" -eq 1 ]]; then
    if [[ "${allow_yes}" != "1" ]]; then
      die "--yes is refused for this destructive operation on non-canary tenant '${TENANT}'. Re-run interactively and type '${TENANT}' to confirm."
    fi
    say "==> --yes given, skipping interactive prompt"
    return 0
  fi
  say "${prompt}"
  read -r -p "Type tenant name ('${TENANT}') to confirm: " confirm
  [[ "${confirm}" == "${TENANT}" ]] || die "confirmation did not match — aborted; nothing changed"
}

# ---------------------------------------------------------------------------
# Mode dispatch
# ---------------------------------------------------------------------------
case "${MODE}" in
dry-run)
  say "==> upgrade-chatwoot.sh — DRY RUN (nothing will be changed)"
  say "    tenant         : ${TENANT}"
  say "    target image   : ${IMAGE}"
  say "    current rails  : $(ctr_image_ref "${RAILS_CTR}")"
  say "    current sidekiq: $(ctr_image_ref "${SIDEKIQ_CTR}")"
  say "    env CHATWOOT_IMAGE: $(env_value CHATWOOT_IMAGE)"

  "${DOCKER}" pull -q "${IMAGE}" >/dev/null || die "cannot pull target image ${IMAGE}"
  say "ok: target image pulled ($(img_id_of "${IMAGE}" | cut -c1-19))"

  check_canary_gate
  check_disk_space

  PENDING="$(pending_migrations "${IMAGE}")"
  PENDING_COUNT="$(printf '%s\n' "${PENDING}" | sed '/^$/d' | wc -l | tr -d '[:space:]')"
  if [[ "${PENDING_COUNT}" -eq 0 ]]; then
    say "ok: upgrade type: IMAGE-ONLY SWAP (0 pending Rails migrations)"
  else
    say "ok: upgrade type: SCHEMA-MIGRATING UPGRADE (${PENDING_COUNT} pending Rails migrations)"
    say "    note: rollback after --apply will restore the pre-upgrade DB dump (writes after backup would be lost)"
  fi

  if [[ "$(env_value CHATWOOT_IMAGE)" == "${IMAGE}" ]]; then
    say "ok: ${ENV_FILE} already sets CHATWOOT_IMAGE=${IMAGE}"
  else
    say "TODO (operator): set CHATWOOT_IMAGE=${IMAGE} in ${DEPLOY_DIR}/${ENV_FILE}, then re-run with --apply"
  fi
  say "rollback image ref to keep: $(ctr_image_ref "${RAILS_CTR}")"
  say "==> DRY RUN complete. Nothing was modified."
  ;;

apply)
  say "==> upgrade-chatwoot.sh — APPLY (${TENANT} -> $(tag_of "${IMAGE}"))"
  if [[ "${UPDATE_ENV}" -ne 1 ]]; then
    [[ "$(env_value CHATWOOT_IMAGE)" == "${IMAGE}" ]] \
      || die "set CHATWOOT_IMAGE=${IMAGE} in ${DEPLOY_DIR}/${ENV_FILE} first (this script never edits .env files unless --update-env is given)"
  fi

  "${DOCKER}" pull -q "${IMAGE}" >/dev/null || die "cannot pull target image ${IMAGE}; nothing changed"
  check_canary_gate
  check_disk_space

  PENDING="$(pending_migrations "${IMAGE}")"
  PENDING_COUNT="$(printf '%s\n' "${PENDING}" | sed '/^$/d' | wc -l | tr -d '[:space:]')"
  PREV_RAILS="$(ctr_image_ref "${RAILS_CTR}")"
  PREV_SIDEKIQ="$(ctr_image_ref "${SIDEKIQ_CTR}")"

  ALLOW_YES=0
  [[ "${TENANT}" == "${CANARY_TENANT}" || "${PENDING_COUNT}" -eq 0 || "${AUTO_PROMOTE}" -eq 1 ]] && ALLOW_YES=1
  confirm_action "About to upgrade '${TENANT}' (${PREV_RAILS} -> ${IMAGE}, ${PENDING_COUNT} pending migrations)." "${ALLOW_YES}"

  BEFORE_OTHERS="$(others_snapshot)"
  STAMP="$(date -u +%Y%m%d-%H%M%S)"
  BK="${BACKUP_ROOT}/upgrade-${TENANT}-${STAMP}"
  mkdir -p "${BK}"

  cp "${ENV_FILE}" "${BK}/${TENANT}.env"
  chmod 600 "${BK}/${TENANT}.env"
  printf '%s\n' "${PREV_RAILS}" > "${BK}/prev-rails-image"
  printf '%s\n' "${PREV_SIDEKIQ}" > "${BK}/prev-sidekiq-image"
  printf '%s\n' "${IMAGE}" > "${BK}/target-image"
  printf '%s\n' "${TENANT}" > "${BK}/tenant"
  rails_api_json > "${BK}/prev-api.json"
  printf '%s\n' "${PENDING}" | sed '/^$/d' > "${BK}/pending-migrations.txt"
  printf '%s\n' "${BEFORE_OTHERS}" > "${BK}/others-before.txt"

  say "==> Taking verified pre-upgrade backup of ${DB_NAME} into ${BK}"
  pg pg_dump -U postgres -Fc "${DB_NAME}" > "${BK}/${DB_NAME}.dump" \
    || die "pg_dump of ${DB_NAME} failed; nothing changed"
  pg pg_restore --list < "${BK}/${DB_NAME}.dump" >/dev/null \
    || die "backup dump verification (pg_restore --list) failed; nothing changed"

  (
    cd "${BK}"
    sha256_gen "${DB_NAME}.dump" prev-rails-image prev-sidekiq-image target-image pending-migrations.txt \
      > manifest.sha256
  )
  say "ok: verified backup saved in ${BK}"
  say "    ROLLBACK COMMAND (after reverting CHATWOOT_IMAGE=${PREV_RAILS} in ${ENV_FILE}):"
  say "      deploy/scripts/upgrade-chatwoot.sh --tenant ${TENANT} --rollback ${BK}"

  if [[ "${UPDATE_ENV}" -eq 1 && "$(env_value CHATWOOT_IMAGE)" != "${IMAGE}" ]]; then
    set_chatwoot_image_env "${IMAGE}"
  fi

  if [[ "${PENDING_COUNT}" -gt 0 ]]; then
    say "==> Stopping ${SIDEKIQ_CTR} (graceful 30s) and ${RAILS_CTR} before running ${PENDING_COUNT} migration(s)"
    compose_tenant stop -t 30 chatwoot-sidekiq || true
    compose_tenant stop -t 30 chatwoot-rails || true

    say "==> Running bundle exec rails db:migrate on ${DB_NAME}"
    if ! compose_tenant run --rm --no-deps chatwoot-rails bundle exec rails db:migrate; then
      die "rails db:migrate FAILED. Containers left stopped. Revert CHATWOOT_IMAGE=${PREV_RAILS} and run --rollback ${BK}"
    fi
    say "ok: migrations completed"
  else
    say "==> 0 pending migrations; skipping db:migrate"
  fi

  say "==> Recreating ${RAILS_CTR} and ${SIDEKIQ_CTR}"
  compose_tenant up -d --no-build --no-deps --force-recreate chatwoot-rails chatwoot-sidekiq \
    || die "docker compose up failed; see --rollback ${BK}"

  verify_tenant "${IMAGE}" || die "post-upgrade verification failed; see --rollback ${BK}"
  others_unchanged "${BEFORE_OTHERS}"
  say "DONE: tenant '${TENANT}' upgraded to ${IMAGE} (backup: ${BK})"
  ;;

verify)
  say "==> upgrade-chatwoot.sh — VERIFY (${TENANT})"
  verify_tenant "${IMAGE}"
  say "DONE: tenant '${TENANT}' verified healthy on ${IMAGE}"
  ;;

rollback)
  say "==> upgrade-chatwoot.sh — ROLLBACK (${TENANT} from ${ROLLBACK_DIR})"
  [[ -f "${ROLLBACK_DIR}/manifest.sha256" ]] || die "missing ${ROLLBACK_DIR}/manifest.sha256"
  [[ -f "${ROLLBACK_DIR}/prev-rails-image" ]] || die "missing ${ROLLBACK_DIR}/prev-rails-image"
  [[ -f "${ROLLBACK_DIR}/${DB_NAME}.dump" ]] || die "missing ${ROLLBACK_DIR}/${DB_NAME}.dump"
  if [[ -f "${ROLLBACK_DIR}/tenant" && "$(cat "${ROLLBACK_DIR}/tenant")" != "${TENANT}" ]]; then
    die "backup ${ROLLBACK_DIR} belongs to tenant '$(cat "${ROLLBACK_DIR}/tenant")', not '${TENANT}'"
  fi

  say "==> Verifying backup checksums and dump readability before touching live containers"
  ( cd "${ROLLBACK_DIR}" && sha256_check manifest.sha256 ) \
    || die "SHA-256 checksum mismatch in ${ROLLBACK_DIR}; refusing to roll back"
  pg pg_restore --list < "${ROLLBACK_DIR}/${DB_NAME}.dump" >/dev/null \
    || die "pg_restore --list failed on ${ROLLBACK_DIR}/${DB_NAME}.dump; refusing to roll back"
  say "ok: backup archive verified"

  PREV_IMG="$(cat "${ROLLBACK_DIR}/prev-rails-image")"
  if [[ "${UPDATE_ENV}" -ne 1 ]]; then
    [[ "$(env_value CHATWOOT_IMAGE)" == "${PREV_IMG}" ]] \
      || die "revert CHATWOOT_IMAGE=${PREV_IMG} in ${DEPLOY_DIR}/${ENV_FILE} first (this script never edits .env files unless --update-env is given)"
  fi

  MIG_COUNT="$(sed '/^$/d' "${ROLLBACK_DIR}/pending-migrations.txt" 2>/dev/null | wc -l | tr -d '[:space:]')"
  NEED_DB_RESTORE=0
  if [[ "${MIG_COUNT}" -gt 0 || "${FORCE_DB_RESTORE}" -eq 1 ]]; then
    NEED_DB_RESTORE=1
  fi

  ALLOW_YES=0
  if [[ "${NEED_DB_RESTORE}" -eq 0 || "${TENANT}" == "${CANARY_TENANT}" || "${AUTO_PROMOTE}" -eq 1 ]]; then
    ALLOW_YES=1
  fi
  if [[ "${NEED_DB_RESTORE}" -eq 1 ]]; then
    confirm_action "!!! Rollback will DROP and restore ${DB_NAME} from ${ROLLBACK_DIR} (${MIG_COUNT} migration(s) ran). Writes since the backup will be LOST." "${ALLOW_YES}"
  else
    confirm_action "Rolling back '${TENANT}' image to ${PREV_IMG} (0 migrations ran; DB untouched)." "${ALLOW_YES}"
  fi

  if [[ "${UPDATE_ENV}" -eq 1 && "$(env_value CHATWOOT_IMAGE)" != "${PREV_IMG}" ]]; then
    set_chatwoot_image_env "${PREV_IMG}"
  fi

  BEFORE_OTHERS="$(others_snapshot)"
  say "==> Stopping ${SIDEKIQ_CTR} and ${RAILS_CTR}"
  compose_tenant stop -t 30 chatwoot-sidekiq || true
  compose_tenant stop -t 30 chatwoot-rails || true

  if [[ "${NEED_DB_RESTORE}" -eq 1 ]]; then
    say "==> Restoring ${DB_NAME} from ${ROLLBACK_DIR}/${DB_NAME}.dump (clean database recreate)"
    pg psql -U postgres -d postgres -v ON_ERROR_STOP=1 -c \
      "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${DB_NAME}' AND pid <> pg_backend_pid();" >/dev/null
    pg psql -U postgres -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS \"${DB_NAME}\";" >/dev/null
    pg psql -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"${DB_NAME}\" OWNER \"${DB_NAME}\";" >/dev/null
    pg pg_restore -U postgres -d "${DB_NAME}" < "${ROLLBACK_DIR}/${DB_NAME}.dump" \
      || die "pg_restore failed for ${DB_NAME}"
    say "ok: ${DB_NAME} restored cleanly"
  else
    say "==> Skipping DB restore (zero-migration swap; pass --restore-db to override)"
  fi

  say "==> Recreating ${RAILS_CTR} and ${SIDEKIQ_CTR} on ${PREV_IMG}"
  compose_tenant up -d --no-build --no-deps --force-recreate chatwoot-rails chatwoot-sidekiq \
    || die "docker compose up failed during rollback"

  verify_tenant "${PREV_IMG}" || die "post-rollback verification failed"
  others_unchanged "${BEFORE_OTHERS}"
  say "DONE: tenant '${TENANT}' rolled back to ${PREV_IMG}"
  ;;
esac
