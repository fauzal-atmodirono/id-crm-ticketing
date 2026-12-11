#!/usr/bin/env bash
# Proton MOM rc32: every reviewed backend + agent change on dec-next from
# 33a6abf6 (what proton runs, branch deploy-rc31) up to 74ffb0c7. One combined
# hunk kit:
#   scripts/ops/patches/proton-mom-rc32.patch
#     = rtk proxy git diff 33a6abf6 74ffb0c7 -- backend/apps/backend/src/chatbot agent/app \
#         ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' ':(exclude)**/tests/**'
#   (35 files: 27 modified, 8 new.)
#
# WHAT'S IN IT
#   T28  agent: escalation reply targets (who answered which forward), now
#        back in after the rc31 revert (agent services/escalation_replies.py).
#   T31  backend: survey after a HUMAN-handled phone call (phone/human_survey.py).
#   T32  backend: complaint ranking (+ root cause), peak / response attainment,
#        per-agent CSAT report routes.
#   T33  backend + agent: AI report gaps (AI handoff reasons, AI draft accuracy,
#        AI KB gaps) and the KB search log; agent stamps ai_handoff_reason and
#        ai_draft_outcome.
#   T34  backend: workforce history (agent sign-in/out sessions, attendance
#        and ACW history: routing/session_store.py, routing/workforce_history.py).
#   T35  backend: anomaly thresholds admin (/admin/anomaly-thresholds), hourly
#        anomaly freshness (not_synced), report scopes "unavailable" on failed
#        reads, the call-queue report read failing loudly.
#   privacy: a phone number glued to a label ("HP:0123...") is masked.
#
# LIVE BEHAVIOUR CHANGES WITH EVERY NEW FLAG OFF (all new flags default off):
#   - T28: the agent writes the `escalation_replied_targets` conversation
#     attribute on an escalation reply. It runs under the ALREADY-ON
#     ESCALATION_REPLY_LINKING_ENABLED, so it is live on recreate.
#   - Report scopes: a block whose read failed says `unavailable`, never an
#     empty `ok`.
#   - Call queue: a failed `daily_stats` read raises CallQueueReadError, so the
#     call-centre report / scorecard say the read failed (ok:false) instead of
#     "no calls recorded".
#   - /metrics/anomalies/hourly (only where ANOMALY_HOURLY_ENABLED is on)
#     echoes reporting_timezone / reference_hour / synced_at, and an hour the
#     last metrics sync did not cover is `not_synced` with null volumes, not
#     "normal" with 0 cases.
#   - PII masking: labelled phone numbers ("HP:", "Tel.", "WA#", ...) are
#     masked wherever pii.py masks text.
#   - Boot: the backend always builds ONE fallback session TokenValidator
#     (shared by the custom-features switchboard, which built its own before).
#   - /admin/anomaly-thresholds is mounted unconditionally, but answers 404
#     "Not Found" to every request while ANOMALY_THRESHOLDS_ADMIN_ENABLED is off.
#
# WHAT PROTON RUNS (measured 11 Dec 2026, read-only): proton-backend
# (image 139132fb095e) and proton-agent (c66d81813f8d) are the rc31 layered
# images, and every file the kit touches equals commit 33a6abf6, except ONE
# agent hotfix: agent/app/config.py keeps `gemini_model` default
# "gemini-2.5-flash" (line 47). The kit's only hunk in that file is at line
# 217, so the drift is kept. /opt/platform is NOT proton's source: it is an
# older tree (default tenant, logisly) and the kit does not apply to it. So,
# like the rc31 script, this script never patches or builds from /opt/platform
# and never runs a plain `compose up`/`--build` (that would rebuild
# platform-{backend,agent}:latest, shared by aeon360 and default, from that
# older tree):
#   --apply    backs up, copies the files proton RUNS out of the two
#              containers, applies the kit's hunks to them (patch -F0: a hunk
#              whose context differs fails, never lands nearby), and layers
#              the result onto the running images as
#              platform-{backend,agent}:proton-mom-rc32. The running images
#              are tagged pre-mom-rc32. NO container changes.
#   --recreate re-creates proton backend then agent on those images
#              (first run) or on the images they run now (later runs, to
#              re-read tenants/proton.env), health-checks both, then VERIFY.
#              The shared `latest` tags are pointed at the wanted image for
#              one `up --no-build --no-deps --force-recreate <svc>` and put
#              back at once (also on failure).
#   --verify   health, files, imports, routes, unauthenticated GET probes.
#   --rollback re-creates both on the images recorded before --apply
#              (= the rc31 images, tagged pre-mom-rc32).
#
# Order:
#   1. --dry-run, --apply (kit staged as images; nothing live yet)
#   2. Chatwoot rc32 (proton_deploy_chatwoot_image.sh; fork patches 0155-0159,
#      build label 74ffb0c7). This script does not depend on it and only
#      REPORTS the image (--dry-run). Until both are live, the rc32 pages
#      the SPA adds get 404s from an rc31 backend.
#   3. No Caddy change: every path rc32 calls is under /metrics/*, /admin/*
#      or /routing/*, already routed (checked strictly below). No env change
#      is needed for the flags-off deploy; any new flag is turned on later.
#   4. --recreate (new code + env together), --verify
# Rollback order: this script's --rollback first (backend -> agent onto
# pre-mom-rc32), then the Chatwoot image back to rc31 if it was swapped.
#
# Copy to the VM /tmp, side by side:
#   proton_deploy_mom_rc32.sh  proton-mom-rc32.patch
#   sudo bash /tmp/proton_deploy_mom_rc32.sh --dry-run
#   sudo bash /tmp/proton_deploy_mom_rc32.sh --apply
#   sudo bash /tmp/proton_deploy_mom_rc32.sh --recreate
#   sudo bash /tmp/proton_deploy_mom_rc32.sh --verify
#   sudo bash /tmp/proton_deploy_mom_rc32.sh --rollback
#
# Backup: /backups/predeploy-mom-rc32-<UTC ts>/ (kit, this script, image ids,
# the original and patched files, markers). Never writes tenants/proton.env,
# the compose file, Caddy or /opt/platform. Never prints a value from
# proton.env: flags are read with grep -c (counts) and reported as
# true/false/unset/blank. Probes are GETs only; nothing is POSTed or sent.
#
# Overrides (tests / odd hosts): PLATFORM_DEPLOY_DIR, DEPLOY_BACKUP_ROOT,
# DEPLOY_SRC_DIR, MOM_KIT, TMPDIR, PK_BACKEND, PK_AGENT, CRM_HOST,
# MOM_RC32_ALLOW_DRIFT=1 (a touched file differs from the 11 Dec baseline but
# the hunks still apply: proceed anyway), RC32_BUILD=<sha> (the Chatwoot
# build label the rc32 image is expected to carry; default 74ffb0c7).
set -euo pipefail
set -f   # route patterns like /metrics/* are words, never file globs

MODE="${1:---dry-run}"
NAME=mom-rc32
D="${PLATFORM_DEPLOY_DIR:-/opt/platform/deploy}"
BK_ROOT="${DEPLOY_BACKUP_ROOT:-/backups}"
SRC="${DEPLOY_SRC_DIR:-/tmp}"
KIT="${MOM_KIT:-$SRC/proton-mom-rc32.patch}"
KIT_SHA=452293b1618065238e62a79eb322ed8b2cce647199055cb9cd217f07ac24286e
ENVF=tenants/proton.env
VHOST=caddy/tenants/proton.caddy
C="docker compose -p proton -f docker-compose.tenant.yml --env-file $ENVF"
CT_B=proton-backend
CT_A=proton-agent
PK_B="${PK_BACKEND:-/app/src/chatbot}"
PK_A="${PK_AGENT:-/app/app}"
ROOT_B=backend/apps/backend/src/chatbot
ROOT_A=agent/app
NEW_B=platform-backend:proton-$NAME
NEW_A=platform-agent:proton-$NAME
PRE_B=platform-backend:pre-$NAME
PRE_A=platform-agent:pre-$NAME
# The rc31 images proton ran when the kit was checked (11 Dec).
EXPECT_B=139132fb095e
EXPECT_A=c66d81813f8d
RC32_BUILD="${RC32_BUILD:-74ffb0c7}"
RC32_IMG=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:v4.15.1-custom-rc32
OTHERS="aeon360-backend aeon360-agent aeon360-chatwoot-rails default-backend default-agent default-chatwoot-rails proton-chatwoot-rails proton-chatwoot-sidekiq"
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"

# sha256 of every file the kit MODIFIES, as proton-backend / proton-agent
# served it on 11 Dec (= 33a6abf6, except agent/app/config.py: the
# gemini_model hotfix). "new" = the kit creates it; it must not exist yet.
BASELINE=$(cat <<'EOF'
fa751d558157120cffc653f3df9adc7c201586f3eb7432e97a0cc126da73f7b7  agent/app/ai/gemini.py
c9e2ba277a0d2d2368d371e610c4ce727b3f868288c727a56d9bb06735b37116  agent/app/clients/proton.py
a8864b186f7ae3319e31741cd8c4528fb33056ff37cd84776af5054c5f215095  agent/app/config.py
162fe84508e7df5b52ee9830c2ebf420fa165388e3eaa0068d505d12839776f8  agent/app/routers/chatwoot.py
c3871c5dd05e4a5133ae47e7c5fbcde959dac331d757ba612e50d9059860ae8d  agent/app/services/escalation_replies.py
5a0987dadc48a386af3ac6cfcc224eeaa506c1923c67882f2767ac0c1e0dd809  agent/app/services/orchestrator.py
b0a51c8afef114d0fd34429d360870d8ce2cfd57620e0607796b22f69b9c557e  backend/apps/backend/src/chatbot/features/authz/data_scope.py
31e316a748c06b6198ccdd7a51432313709ea11f1cf92a4b5dbe53f32551fd22  backend/apps/backend/src/chatbot/features/chat/csat.py
213acf84051e0593d0af529b2eb7ea1747cc6fcb836528458489d2fab5a607c9  backend/apps/backend/src/chatbot/features/chat/kb_suggest_router.py
ce0e2fd5cd81a8a334e7f017d7499bda30b3e158c240024a9826888cc403a345  backend/apps/backend/src/chatbot/features/chat/phone/bridge.py
3081b2e40e36cfbea388494eede0284891dbc736447b0233b8cdbea1ab704104  backend/apps/backend/src/chatbot/features/chat/phone/call_control.py
ecd63106bef6c9492ca5064f5788491032086f002092ed2a18517c14d0e1eaed  backend/apps/backend/src/chatbot/features/chat/phone/call_queue.py
3c55a6ada0763fb585ead81dffa93ab4141e8d257ebc58417ad49585bed01436  backend/apps/backend/src/chatbot/features/chat/router.py
9c0e12a2e28e31d489355492eb24068e50baf6a54e2b7c74277a7a4f2291acaf  backend/apps/backend/src/chatbot/features/metrics/anomaly_router.py
5fc054ece74c9fe07a27c9b09c5a8d73915074ea28422bf542131181e8bf6e60  backend/apps/backend/src/chatbot/features/metrics/anomaly.py
6a6d9b4005d8426b854b904ad7aa088c8e1ae3cc5982fc9a45f7158d9c41e9ba  backend/apps/backend/src/chatbot/features/metrics/bigquery_schema.py
5e607ef9a9bf7bd11bf20e4814c9330f9973de38a12be8866ec7c0f40a22cc6b  backend/apps/backend/src/chatbot/features/metrics/filter_query.py
4797cd6682d42d09a5dc194dc169be1612ded3d19eb8ae6b077e129601d995e1  backend/apps/backend/src/chatbot/features/metrics/insights_router.py
c2dc390ce044a1f61fb63049699d77729db9e66b3518735db4d97a451f80694a  backend/apps/backend/src/chatbot/features/metrics/mapping.py
b9c70a53cc2ac80bf8b43dca0f6fb3fb085bb923752a7421900eeea2ee118f5f  backend/apps/backend/src/chatbot/features/metrics/query_adapter.py
791acace87bb8c31b60bbd2718192d0abd36598bbd80f4ee1a9056de7bac8216  backend/apps/backend/src/chatbot/features/metrics/query_port.py
9adcea43ca0c3669b6fbf03d7307fc0dead622a76ce649a5cc9853d5aa5e8460  backend/apps/backend/src/chatbot/features/metrics/scheduler.py
4e822faabb580eb2ac47b80ede03ee97a87275b8ed4f0eae927e35a7b11e6b41  backend/apps/backend/src/chatbot/features/metrics/sync.py
13a835e66656e8df6b907d18cbaf9456689ec2d244729d0f3357932f21960453  backend/apps/backend/src/chatbot/features/privacy/pii.py
1a3f61f88e93ea476e649ae3df0675aec41ddea2e4fdab429efae1be73ad1fb6  backend/apps/backend/src/chatbot/features/routing/presence_store.py
7d0f761407567043fea8d72d139e5465bd4630be1276b3c00e1eeb372a2fb2b9  backend/apps/backend/src/chatbot/main.py
d760ad1a324bc21f7ea5383abce7c76e7d235e352dae663dcc57f1d838782cfb  backend/apps/backend/src/chatbot/platform/config.py
new  agent/app/services/ai_draft_outcome.py
new  agent/app/services/ai_handoff_reason.py
new  backend/apps/backend/src/chatbot/features/chat/phone/human_survey.py
new  backend/apps/backend/src/chatbot/features/metrics/anomaly_thresholds_router.py
new  backend/apps/backend/src/chatbot/features/metrics/anomaly_thresholds_store.py
new  backend/apps/backend/src/chatbot/features/metrics/kb_search_log.py
new  backend/apps/backend/src/chatbot/features/routing/session_store.py
new  backend/apps/backend/src/chatbot/features/routing/workforce_history.py
EOF
)

# Routes the kit adds (openapi paths) that are mounted with every new flag
# OFF: the six report routes (each handler 404s with its own "... is not
# enabled" detail while its flag is off) and /admin/anomaly-thresholds
# (mounted unconditionally; its gate answers FastAPI's own 404 "Not Found"
# while ANOMALY_THRESHOLDS_ADMIN_ENABLED is off, so openapi is the only
# honest proof for it -- it is NOT probed).
NEW_ROUTES="/metrics/complaint-ranking /metrics/response-attainment /metrics/csat-by-agent /metrics/ai-escalation-reasons /metrics/ai-draft-accuracy /metrics/ai-kb-gaps /admin/anomaly-thresholds"
# Routes mounted ONLY when a flag is on (FLAG:route,route). Flag off = not in
# openapi and FastAPI's 404 "Not Found" (the fork treats that as "off"), so
# they are checked in openapi only when the backend runs with the flag true.
NEW_ROUTES_FLAGGED="WORKFORCE_HISTORY_ENABLED:/routing/presence/session,/admin/workforce/history"
# GET probes, mounted = any answer except FastAPI's 404 "Not Found". The six
# new report routes answer flags-off with a 404 carrying their own detail
# (or 401/403 first when DATA_SCOPED_RBAC_ENABLED makes them ask for a
# session): either proves the route is mounted. /metrics/anomalies/hourly and
# /metrics/departments are existing routes the kit changes: they prove the
# app is up; hourly's 200 body must carry the new echo fields (see below).
PROBES="/metrics/complaint-ranking /metrics/response-attainment /metrics/csat-by-agent /metrics/ai-escalation-reasons /metrics/ai-draft-accuracy /metrics/ai-kb-gaps /metrics/anomalies/hourly /metrics/departments"
# Backend path prefixes fork patches 0155-0159 call; each must be in every
# @proton_backend matcher of proton.caddy (all already are on proton).
CADDY_NEED="/metrics/* /admin/* /routing/*"
# Third-party modules the changed files import (must exist in the images).
# rc32 adds starlette (phone/human_survey.py: starlette.websockets).
PY_MODS_B="apscheduler fastapi google.cloud.firestore google.cloud.bigquery httpx openpyxl pydantic pydantic_settings sqlalchemy starlette structlog zoneinfo"
PY_MODS_A="fastapi httpx pydantic_settings sqlalchemy zoneinfo"

# Env keys (grep -c only). Typed = bool/int/float: a BLANK line ("KEY=")
# stops the service from booting (pydantic cannot parse ""), so blank is a FAIL.
# Backend (platform/config.py) then agent (app/config.py), 33a6abf6..74ffb0c7.
ENV_NEW_TYPED="AI_HANDOFF_REASON_REPORT_ENABLED AI_DRAFT_ACCURACY_REPORT_ENABLED KB_SEARCH_LOG_ENABLED KB_GAP_MIN_AGENTS COMPLAINT_RANKING_ENABLED COMPLAINT_ROOT_CAUSE_ENABLED RESPONSE_ATTAINMENT_ENABLED WORKFORCE_HISTORY_ENABLED PHONE_HUMAN_SURVEY_ENABLED ANOMALY_THRESHOLDS_ADMIN_ENABLED AI_HANDOFF_REASON_STAMP_ENABLED AI_DRAFT_OUTCOME_ENABLED AI_DRAFT_EDITED_MIN_SIMILARITY"
ENV_NEW_STR="BIGQUERY_KB_SEARCH_LOG_TABLE"
# Every new boolean: off by default, so any of them already "true" in the
# env file would switch a feature on at --recreate with no one deciding it.
ENV_NEW_FLAGS="AI_HANDOFF_REASON_REPORT_ENABLED AI_DRAFT_ACCURACY_REPORT_ENABLED KB_SEARCH_LOG_ENABLED COMPLAINT_RANKING_ENABLED COMPLAINT_ROOT_CAUSE_ENABLED RESPONSE_ATTAINMENT_ENABLED WORKFORCE_HISTORY_ENABLED PHONE_HUMAN_SURVEY_ENABLED ANOMALY_THRESHOLDS_ADMIN_ENABLED AI_HANDOFF_REASON_STAMP_ENABLED AI_DRAFT_OUTCOME_ENABLED"
# Strings whose blank line overrides a useful code default (the rc31 two kept).
ENV_BLANK_TRAP="BIGQUERY_KB_SEARCH_LOG_TABLE RESOLUTION_SLA_TARGETS_JSON CASE_REF_TIMEZONE"
ENV_RELIED="RBAC_ENABLED DATA_SCOPED_RBAC_ENABLED ESCALATION_REPLY_LINKING_ENABLED METRICS_SYNC_ENABLED METRICS_PROVIDER ANOMALY_HOURLY_ENABLED CSAT_BY_AGENT_ENABLED PHONE_HANDOFF_ENABLED PHONE_AGENT_SOFTPHONE_ENABLED PHONE_QUEUE_ENABLED"
# Which container reads each boolean (for the running-value class).
FLAGS_RUNNING="ESCALATION_REPLY_LINKING_ENABLED:agent ESCALATION_REPLY_LINKING_ENABLED:backend ANOMALY_HOURLY_ENABLED:backend AI_HANDOFF_REASON_REPORT_ENABLED:backend AI_DRAFT_ACCURACY_REPORT_ENABLED:backend KB_SEARCH_LOG_ENABLED:backend COMPLAINT_RANKING_ENABLED:backend COMPLAINT_ROOT_CAUSE_ENABLED:backend RESPONSE_ATTAINMENT_ENABLED:backend WORKFORCE_HISTORY_ENABLED:backend PHONE_HUMAN_SURVEY_ENABLED:backend ANOMALY_THRESHOLDS_ADMIN_ENABLED:backend AI_HANDOFF_REASON_STAMP_ENABLED:agent AI_DRAFT_OUTCOME_ENABLED:agent"

say() { printf '%s\n' "$*"; }
FAILS=0
fail() { say "FAIL: $*"; FAILS=$((FAILS + 1)); }
warn() { say "WARN: $*"; }
ok() { say "ok: $*"; }

# One scratch dir for the run (TMPDIR decides where), removed on exit; the
# shared `latest` tags are put back on exit too (see recreate_on).
SCRATCH=$(mktemp -d)
SAVED_REPO=""; SAVED_ID=""
restore_latest() {
  if [ -n "$SAVED_ID" ]; then docker tag "$SAVED_ID" "$SAVED_REPO:latest"; SAVED_ID=""; fi
  return 0
}
on_exit() { restore_latest; rm -rf "$SCRATCH"; }
trap on_exit EXIT
scratch_dir() { mktemp -d "$SCRATCH/d.XXXXXX"; }
# GNU patch keeps a .orig when a hunk lands at an offset; never wanted here.
PATCH_OPTS=""
case "$(patch --version 2>/dev/null || true)" in *"GNU patch"*) PATCH_OPTS=--no-backup-if-mismatch;; esac

cd "$D"

# ---- kit ----------------------------------------------------------------------
kit_files() { sed -n 's#^+++ b/##p' "$KIT" | sort -u; }
kit_check() {
  local sha other tests
  [ -s "$KIT" ] || { fail "missing $KIT"; return 1; }
  sha=$(sha256sum "$KIT" | cut -d' ' -f1)
  [ "$sha" = "$KIT_SHA" ] && ok "kit is the reviewed one (sha256 ${sha:0:16})" \
    || { fail "kit sha256 ${sha:0:16} is not the reviewed ${KIT_SHA:0:16}"; return 1; }
  other=$(kit_files | grep -vE "^($ROOT_B|$ROOT_A)/" || true)
  [ -z "$other" ] || { fail "the kit touches files outside $ROOT_B and $ROOT_A: $other"; return 1; }
  tests=$(kit_files | grep -E '(^|/)(test_[^/]*|conftest)\.py$|/tests/' || true)
  [ -z "$tests" ] || { fail "the kit carries test files: $tests"; return 1; }
  ok "kit: $(kit_files | wc -l | tr -d " ") files ($(grep -c '^new ' <<< "$BASELINE") new), backend + agent only, no tests"
}
# $1 = repo path -> container and its in-container path
ct_of() { case "$1" in "$ROOT_B"/*) say "$CT_B";; *) say "$CT_A";; esac; }
in_ct() { case "$1" in "$ROOT_B"/*) say "$PK_B/${1#"$ROOT_B"/}";; *) say "$PK_A/${1#"$ROOT_A"/}";; esac; }

# ---- the running containers ---------------------------------------------------
img_id() { docker inspect -f '{{.Image}}' "$1" 2>/dev/null | sed 's/^sha256://' || echo none; }
others_snapshot() { local c; for c in $OTHERS; do printf '%s %s\n' "$c" "$(img_id "$c" | cut -c1-12)"; done; }
latest_ids() { printf 'platform-backend:latest %s\nplatform-agent:latest %s\n' \
  "$(docker image inspect -f '{{.Id}}' platform-backend:latest 2>/dev/null | cut -c8-19)" \
  "$(docker image inspect -f '{{.Id}}' platform-agent:latest 2>/dev/null | cut -c8-19)"; }
running_check() {
  local c st
  for c in "$CT_B" "$CT_A"; do
    st=$(docker inspect -f '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$c" 2>/dev/null || echo missing)
    case "$st" in running/healthy) ok "$c $st";; *) fail "$c is $st";; esac
  done
  docker exec "$CT_B" test -f "$PK_B/main.py" || fail "$CT_B has no $PK_B/main.py (set PK_BACKEND)"
  docker exec "$CT_A" test -f "$PK_A/main.py" || fail "$CT_A has no $PK_A/main.py (set PK_AGENT)"
}
image_report() {
  local b a
  b=$(img_id "$CT_B" | cut -c1-12); a=$(img_id "$CT_A" | cut -c1-12)
  say "  $CT_B image $b ($(docker inspect -f '{{.Config.Image}}' "$CT_B"))"
  say "  $CT_A image $a ($(docker inspect -f '{{.Config.Image}}' "$CT_A"))"
  [ "$b" = "$EXPECT_B" ] || warn "$CT_B is not on the rc31 image $EXPECT_B the kit was checked against (the baseline check below decides)"
  [ "$a" = "$EXPECT_A" ] || warn "$CT_A is not on the rc31 image $EXPECT_A the kit was checked against (the baseline check below decides)"
}
# Every touched file proton serves equals the 11 Dec baseline; new files absent.
baseline_check() {
  local line sum rel got drift=0 n=0
  while IFS= read -r line; do
    sum=${line%%  *}; rel=${line#*  }
    if [ "$sum" = new ]; then
      if docker exec "$(ct_of "$rel")" test -e "$(in_ct "$rel")"; then
        say "  EXISTS (kit creates it): $rel"; drift=$((drift + 1))
      fi
      continue
    fi
    got=$(docker exec "$(ct_of "$rel")" sha256sum "$(in_ct "$rel")" 2>/dev/null | cut -d' ' -f1 || true)
    n=$((n + 1))
    [ "$got" = "$sum" ] || { say "  DRIFT: $rel (running ${got:0:12}, baseline ${sum:0:12})"; drift=$((drift + 1)); }
  done <<< "$BASELINE"
  if [ "$drift" = 0 ]; then
    ok "baseline: all $n touched files equal the 11 Dec measurement (33a6abf6 + the agent config.py gemini_model hotfix); no new file exists yet"
  elif [ "${MOM_RC32_ALLOW_DRIFT:-0}" = 1 ]; then
    warn "baseline: $drift file(s) differ from 11 Dec; MOM_RC32_ALLOW_DRIFT=1, relying on the hunk check alone"
  else
    fail "baseline: $drift file(s) differ from what the kit was checked against. Diff them before going on (MOM_RC32_ALLOW_DRIFT=1 proceeds when the hunks still apply)"
  fi
}
# Copy the files proton runs into $1 (repo layout), except the ones the kit creates.
stage_running() {
  local rel
  while IFS= read -r rel; do
    mkdir -p "$1/$(dirname "$rel")"
    if grep -qx "new  $rel" <<< "$BASELINE"; then continue; fi
    docker cp "$(ct_of "$rel"):$(in_ct "$rel")" "$1/$rel"
  done < <(kit_files)
}
hunk_check() {
  local W out
  W=$(scratch_dir); stage_running "$W"
  if out=$(cd "$W" && patch -p1 -F0 --dry-run < "$KIT" 2>&1); then
    ok "patch -p1 -F0 --dry-run: every hunk applies to the files proton runs ($(printf '%s\n' "$out" | grep -c '^checking file\|^patching file') files)"
  else
    fail "a hunk does not apply to the running files:"
    printf '%s\n' "$out" | grep -vE '^(checking|patching) file' | head -20 | sed 's/^/  /' || true
  fi
  if command -v git >/dev/null; then
    (cd "$W" && git apply --check "$KIT" >/dev/null 2>&1) && ok "git apply --check: clean" || fail "git apply --check failed on the running files"
  fi
  rm -rf "$W"
}
pymods_check() {
  local miss
  miss=$(docker exec "$CT_B" python -B -c "import importlib.util,sys
m=[x for x in sys.argv[1:] if importlib.util.find_spec(x) is None]
print(' '.join(m))" $PY_MODS_B 2>/dev/null || echo '?')
  [ -z "$miss" ] && ok "backend image has every module the kit imports" || fail "backend image lacks: $miss"
  miss=$(docker exec "$CT_A" python -B -c "import importlib.util,sys
m=[x for x in sys.argv[1:] if importlib.util.find_spec(x) is None]
print(' '.join(m))" $PY_MODS_A 2>/dev/null || echo '?')
  [ -z "$miss" ] && ok "agent image has every module the kit imports" || fail "agent image lacks: $miss"
}

# ---- Caddy (read-only) ----------------------------------------------------------
caddy_check() {  # every prefix rc32 calls must already be routed
  local f="$D/$VHOST" r n total
  [ -f "$f" ] || { warn "$f not found; Caddy not checked"; return 0; }
  total=$(grep -cE '^[[:space:]]*@proton_backend[[:space:]]+path[[:space:]]' "$f" || true)
  for r in $CADDY_NEED; do
    n=$(awk -v r="$r" '$1=="@proton_backend" && $2=="path" {for (i=3;i<=NF;i++) if ($i==r) {c++; break}} END {print c+0}' "$f")
    if [ "$n" = "$total" ] && [ "$total" -gt 0 ]; then
      ok "Caddy routes $r to proton-backend on all $total vhost matcher(s)"
    else
      fail "Caddy routes $r on $n of $total @proton_backend matcher(s)"
    fi
  done
}

# ---- env (counts only, never a value) ------------------------------------------
cnt() { local n; n=$(grep -cE "$1" "$D/$ENVF" 2>/dev/null) || true; say "${n:-0}"; }
file_class() {  # true|false|unset|blank|set (from counts)
  local k=$1
  [ "$(cnt "^$k=")" -gt 0 ] || { say unset; return; }
  [ "$(cnt "^$k=\$")" -gt 0 ] && { say blank; return; }
  [ "$(cnt "^$k=(true|True|TRUE|1|yes|on|\"true\")\$")" -gt 0 ] && { say true; return; }
  [ "$(cnt "^$k=(false|False|FALSE|0|no|off|\"false\")\$")" -gt 0 ] && { say false; return; }
  say set
}
run_class() {  # $1 container, $2 key: classified INSIDE the container
  docker exec "$1" sh -c 'v=$(printenv "$1" || true); case "$v" in true|True|TRUE|1|yes|on) echo true;; false|False|FALSE|0|no|off) echo false;; "") echo unset;; *) echo set;; esac' _ "$2" 2>/dev/null || echo '?'
}
env_report() {
  local k pair svc dup
  say "-- env: $D/$ENVF (file, by grep -c) / running container (class only)"
  for k in $ENV_NEW_TYPED $ENV_NEW_STR $ENV_RELIED; do
    printf '  %-40s file=%s\n' "$k" "$(file_class "$k")"
  done
  for pair in $FLAGS_RUNNING; do
    k=${pair%%:*}; svc=${pair#*:}
    printf '  %-40s %-7s running=%s\n' "$k" "$svc" "$(run_class "proton-$svc" "$k")"
  done
  for k in $ENV_NEW_TYPED; do
    [ "$(file_class "$k")" = blank ] && fail "$k= is BLANK in $ENVF: the service cannot parse it and will not boot. Remove the line or give it a value"
  done
  for k in $ENV_BLANK_TRAP; do
    [ "$(file_class "$k")" = blank ] && fail "$k= is BLANK in $ENVF: it overrides the code default (remove the line)"
  done
  for k in $ENV_NEW_TYPED $ENV_NEW_STR $ENV_BLANK_TRAP; do
    dup=$(cnt "^$k=")
    [ "$dup" -gt 1 ] && warn "$k appears $dup times in $ENVF (the last one wins)"
  done
  # The deploy is flags-off: a new flag already true would switch its feature
  # on at --recreate. A WARN, not a FAIL: someone may have set it on purpose.
  for k in $ENV_NEW_FLAGS; do
    [ "$(file_class "$k")" = true ] && warn "$k=true is already in $ENVF: that feature goes live at --recreate (this deploy is meant flags-off)"
  done
  # The T28 attribute write rides on this flag (already on in rc31).
  say "  note: ESCALATION_REPLY_LINKING_ENABLED=$(file_class ESCALATION_REPLY_LINKING_ENABLED) in the file: true = the agent writes escalation_replied_targets from --recreate on"
  if [ "$(file_class KB_SEARCH_LOG_ENABLED)" = true ] && [ "$(cnt '^METRICS_PROVIDER=(bigquery|"bigquery")$')" = 0 ]; then
    warn "KB_SEARCH_LOG_ENABLED=true without METRICS_PROVIDER=bigquery: the log is not wired (main.py) and /metrics/ai-kb-gaps has nothing to read"
  fi
  if [ "$(file_class PHONE_HUMAN_SURVEY_ENABLED)" = true ] && [ "$(file_class PHONE_HANDOFF_ENABLED)" != true ]; then
    warn "PHONE_HUMAN_SURVEY_ENABLED=true is inert without PHONE_HANDOFF_ENABLED=true"
  fi
  return 0
}

# ---- Chatwoot rc32 (read-only, informational: never gates this script) ------
rc32_check() {
  local lbl
  say "-- Chatwoot: rails on $(docker inspect -f '{{.Config.Image}}' proton-chatwoot-rails 2>/dev/null | sed 's#.*:##')"
  lbl=$(docker image inspect -f '{{index .Config.Labels "org.proton.chatwoot.build"}}' "$RC32_IMG" 2>/dev/null || true)
  if [ -z "$lbl" ]; then
    say "  rc32 not pulled yet (the image script pulls it)"
  else
    case "$RC32_BUILD" in
      "$lbl"*) say "  local rc32 carries build $lbl (expected $RC32_BUILD)";;
      *) warn "local rc32 carries build $lbl, expected $RC32_BUILD: Cloud Build may not have pushed the new rc32 yet (check before the image script's --apply)";;
    esac
  fi
}

# ---- backup dir and markers -----------------------------------------------------
# find, not a glob: globbing is off in this script (set -f).
bk_latest() { find "$BK_ROOT" -maxdepth 1 -type d -name "predeploy-$NAME-*" 2>/dev/null | sort | tail -1 || true; }
state_of() {  # none | built | live | rolledback
  local bk; bk=$(bk_latest)
  if [ -z "$bk" ]; then say none
  elif [ -e "$bk/live" ]; then say live
  elif [ -e "$bk/built" ]; then say built
  else say rolledback; fi
}

# ---- recreate one service on one image, `latest` put back at once --------------
# Never a plain `compose up`: proton's backend/agent do not run :latest
# (default's image). `latest` points at the wanted image for one up, then back.
recreate_on() {  # $1 = backend|agent, $2 = image (ref or id)
  SAVED_REPO=platform-$1
  SAVED_ID=$(docker image inspect -f '{{.Id}}' "$SAVED_REPO:latest")
  docker tag "$2" "$SAVED_REPO:latest"
  $C up -d --no-build --no-deps --force-recreate "$1" 2>&1 | tail -2 | sed 's/^/  /'
  restore_latest
  docker tag "$2" "$SAVED_REPO:proton-demo"
}
healthy() {  # $1 container, $2 port
  local i
  for i in $(seq 1 "${HEALTH_TRIES:-60}"); do
    docker exec "$1" python -B -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:$2/healthz',timeout=5).status==200 else 1)" 2>/dev/null \
      && { ok "$1 /healthz 200 (after ~$(( (i - 1) * ${HEALTH_SLEEP:-5} ))s)"; return 0; }
    sleep "${HEALTH_SLEEP:-5}"
  done
  fail "$1 /healthz not 200 after $(( ${HEALTH_TRIES:-60} * ${HEALTH_SLEEP:-5} ))s"
  # Error TYPES only: a pydantic error line quotes the env value it rejected.
  say "  error types in the last 80 log lines: $(docker logs "$1" --tail 80 2>&1 | grep -oE '[A-Za-z]+(Error|Exception)' | sort -u | tr '\n' ' ' || true)"
  say "  (read the log yourself: docker logs $1 --tail 80; a pydantic ValidationError = a bad line in $ENVF)"
  return 1
}

# ---- VERIFY ----------------------------------------------------------------------
verify_files() {  # running files == the patched copies in $1/patched.tgz
  local bk=$1 W rel bad=0 got
  W=$(scratch_dir); tar -xzf "$bk/patched.tgz" -C "$W"
  while IFS= read -r rel; do
    got=$(docker exec "$(ct_of "$rel")" sha256sum "$(in_ct "$rel")" 2>/dev/null | cut -d' ' -f1) || true
    [ "$got" = "$(sha256sum "$W/$rel" | cut -d' ' -f1)" ] || { say "  DIFF: $rel"; bad=$((bad + 1)); }
  done < <(kit_files)
  [ "$bad" = 0 ] && ok "all $(kit_files | wc -l | tr -d " ") kit files in the containers equal the patched copies" || fail "$bad kit file(s) differ in the containers"
}
verify_imports() {
  local rel m bad=0
  while IFS= read -r rel; do
    case "$rel" in *.py) ;; *) continue;; esac
    if [ "${rel##*/}" = main.py ]; then   # main builds the app on import: compile only
      docker exec "$(ct_of "$rel")" python -B -c "import ast,sys;ast.parse(open(sys.argv[1]).read())" "$(in_ct "$rel")" \
        || { say "  SYNTAX: $rel"; bad=$((bad + 1)); }
      continue
    fi
    case "$rel" in
      "$ROOT_B"/*) m="chatbot.${rel#"$ROOT_B"/}";;
      *) m="app.${rel#"$ROOT_A"/}";;
    esac
    m="${m%.py}"; m="${m//\//.}"; m="${m%.__init__}"
    docker exec "$(ct_of "$rel")" python -B -c "import importlib,sys;importlib.import_module(sys.argv[1])" "$m" >/dev/null 2>&1 \
      || { say "  IMPORT FAIL: $m"; bad=$((bad + 1)); }
  done < <(kit_files)
  [ "$bad" = 0 ] && ok "every changed module imports (main.py parses)" || fail "$bad module(s) do not import"
}
verify_routes() {
  local r=0 want="$NEW_ROUTES" pair k routes
  for pair in $NEW_ROUTES_FLAGGED; do
    k=${pair%%:*}; routes=${pair#*:}
    if [ "$(run_class "$CT_B" "$k")" = true ]; then
      want="$want ${routes//,/ }"
    else
      say "  ${routes//,/ }: not checked ($k is not true in $CT_B: not mounted, by design)"
    fi
  done
  docker exec "$CT_B" python -B -c "
import json, sys, urllib.request
try:
    d = json.load(urllib.request.urlopen('http://127.0.0.1:8080/openapi.json', timeout=15))
except Exception:
    sys.exit(2)
missing = [p for p in sys.argv[1:] if p not in d.get('paths', {})]
print('  missing: ' + ' '.join(missing) if missing else '  all new routes in openapi.json')
sys.exit(1 if missing else 0)" $want || r=$?
  case $r in
    0) ok "backend serves ${want// /, }";;
    1) fail "backend is missing a new route";;
    *) warn "openapi.json unreadable; route list not checked (the probes still are)";;
  esac
}
# GET each probe inside the backend: mounted = any answer except 404 "Not Found".
# /metrics/anomalies/hourly: a 200 must carry the rc32 echo fields (Task 35 B);
# a 404 with its own detail = ANOMALY_HOURLY_ENABLED off (mounted, nothing to check).
verify_probes_internal() {
  local out
  out=$(docker exec "$CT_B" python -B -c "
import json, sys, urllib.request, urllib.error
bad = 0
for p in sys.argv[1:]:
    try:
        r = urllib.request.urlopen('http://127.0.0.1:8080' + p, timeout=15); code, body = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, body = e.code, e.read()
    except Exception as e:
        print(f'  {p}: no answer ({type(e).__name__})'); bad += 1; continue
    try:
        doc = json.loads(body)
    except Exception:
        doc = None
    det = doc.get('detail') if isinstance(doc, dict) else None
    det = det if isinstance(det, str) else ('' if det is None else 'json')
    mounted = not (code == 404 and det == 'Not Found')
    bad += 0 if mounted else 1
    print(f'  {p}: HTTP {code} {det[:90]!r} -> ' + ('mounted' if mounted else 'NOT MOUNTED'))
    if p == '/metrics/anomalies/hourly' and code == 200:
        miss = [k for k in ('reporting_timezone', 'reference_hour', 'synced_at', 'status') if not (isinstance(doc, dict) and k in doc)]
        if miss:
            bad += 1; print('    hourly 200 lacks the rc32 fields: ' + ' '.join(miss))
        else:
            print(f\"    hourly: status={doc['status']!r}, reporting_timezone={doc['reporting_timezone']!r} (rc32 echo fields present)\")
sys.exit(1 if bad else 0)" $PROBES 2>&1) && { say "$out"; ok "every probe answered by a mounted route (inside the backend, GET only)"; } \
    || { say "$out"; fail "a probe is not mounted in the backend, or hourly lacks the rc32 fields"; }
}
crm_host() {
  [ -n "${CRM_HOST:-}" ] && { say "$CRM_HOST"; return 0; }
  awk '/^http:\/\/[^ \t]*crm\.[^ \t]*[ \t]*\{/ {sub("^http://",""); print $1; exit}' "$D/$VHOST" 2>/dev/null
}
# The same GETs through the local Caddy (Host header): JSON = the backend
# answered; HTML = Rails answered (the route is not in the vhost).
verify_probes_caddy() {
  local host p body code isjson
  host=$(crm_host); [ -n "$host" ] || { warn "CRM host not found in $VHOST; Caddy probes skipped (set CRM_HOST)"; return 0; }
  for p in $PROBES; do
    body=$(mktemp "$SCRATCH/probe.XXXXXX")
    code=$(curl -sS -m 20 -H "Host: $host" -o "$body" -w '%{http_code}' "http://127.0.0.1$p" 2>/dev/null || true)
    isjson=$(python3 -c "import json,sys;json.load(open(sys.argv[1]));print(1)" "$body" 2>/dev/null || echo 0)
    rm -f "$body"
    if [ "$isjson" = 1 ]; then say "  via Caddy $p: HTTP $code JSON (backend)"
    else fail "via Caddy $p: HTTP ${code:-?} not JSON: Rails answered, the route does not reach the backend"; fi
  done
}
verify_logs() {
  local since=$1 c
  for c in "$CT_B" "$CT_A"; do
    say "  $c tracebacks since start: $(docker logs --since "$since" "$c" 2>&1 | grep -c Traceback || true)"
  done
  say "  backend events since start (counts): metrics_sync_job_done=$(docker logs --since "$since" "$CT_B" 2>&1 | grep -c metrics_sync_job_done || true)" \
      "metrics_sync_job_failed=$(docker logs --since "$since" "$CT_B" 2>&1 | grep -c metrics_sync_job_failed || true)" \
      "ensure_view_failed=$(docker logs --since "$since" "$CT_B" 2>&1 | grep -c ensure_view_failed || true)" \
      "ensure_table_failed=$(docker logs --since "$since" "$CT_B" 2>&1 | grep -c ensure_table_failed || true)" \
      "call_queue_init_failed=$(docker logs --since "$since" "$CT_B" 2>&1 | grep -c call_queue_init_failed || true)" \
      "anomaly_thresholds_*_failed=$(docker logs --since "$since" "$CT_B" 2>&1 | grep -cE 'anomaly_thresholds_(get|set|clear)_failed' || true)" \
      "kb_search_log_*fail=$(docker logs --since "$since" "$CT_B" 2>&1 | grep -cE 'kb_search_log_(failed|insert_failed|init_failed)' || true)" \
      "phone_human_survey_failed=$(docker logs --since "$since" "$CT_B" 2>&1 | grep -c phone_human_survey_failed || true)" \
      "workforce_history_*failed=$(docker logs --since "$since" "$CT_B" 2>&1 | grep -cE 'workforce_history_(read|fetch_agents)_failed' || true)"
  say "  (a sync runs at boot when METRICS_SYNC_ENABLED=true; it can take a few minutes: re-run --verify to see it)"
}
verify_all() {  # $1 = backup dir
  local bk=$1 since
  say "-- containers"
  running_check
  healthy "$CT_B" 8080 || true
  healthy "$CT_A" 8000 || true
  [ "$(img_id "$CT_B")" = "$(cat "$bk/new-backend")" ] && ok "$CT_B on $NEW_B" || fail "$CT_B is not on $NEW_B"
  [ "$(img_id "$CT_A")" = "$(cat "$bk/new-agent")" ] && ok "$CT_A on $NEW_A" || fail "$CT_A is not on $NEW_A"
  say "-- files and imports"; verify_files "$bk"; verify_imports
  say "-- routes"; verify_routes; verify_probes_internal; verify_probes_caddy
  say "-- others"
  [ "$(others_snapshot)" = "$(cat "$bk/others")" ] && ok "aeon360, default and proton Chatwoot images unchanged since --apply" \
    || warn "another container changed image since --apply (expected if the Chatwoot rc32 swap ran):$(diff <(cat "$bk/others") <(others_snapshot) | grep '^>' | tr '\n' ' ')"
  [ "$(latest_ids)" = "$(cat "$bk/latest")" ] && ok "platform-{backend,agent}:latest unchanged" || fail "a shared latest tag moved"
  since=$(docker inspect -f '{{.State.StartedAt}}' "$CT_B")
  say "-- logs"; verify_logs "$since"
  env_report
}

# ---- modes --------------------------------------------------------------------------
case "$MODE" in
--dry-run)
  say "==> DRY RUN (nothing changes; scratch files only under ${TMPDIR:-/tmp})"
  say "-- kit";        kit_check || true
  say "-- proton now"; running_check; image_report
  say "-- baseline";   baseline_check
  say "-- hunks";      [ -s "$KIT" ] && hunk_check
  say "-- modules";    pymods_check
  say "-- Caddy";      caddy_check info
  env_report
  rc32_check
  say "-- state: $(state_of) ($(bk_latest))"
  say "-- disk: $(df -h --output=avail "$BK_ROOT" 2>/dev/null | tail -1 | tr -d ' ') free for backups; docker root $(df -h --output=avail /var/lib/docker 2>/dev/null | tail -1 | tr -d ' ')"
  if [ "$FAILS" = 0 ]; then say "==> dry-run complete: --apply would stage the kit (no container changes until --recreate)"
  else say "==> dry-run found $FAILS problem(s); fix before --apply"; exit 1; fi;;

--apply)
  case "$(state_of)" in built|live) say "already applied ($(bk_latest)); --rollback first"; exit 1;; esac
  say "==> APPLY: back up, patch the running files, build the layered images (no container changes)"
  kit_check || exit 1
  running_check; baseline_check
  [ "$FAILS" = 0 ] || { say "==> nothing changed ($FAILS problem(s))"; exit 1; }
  BK="$BK_ROOT/predeploy-$NAME-$(date -u +%Y%m%d-%H%M%S)"
  mkdir -p "$BK"; chmod 700 "$BK"
  cp "$KIT" "$BK/"; cp "$0" "$BK/" 2>/dev/null || true
  img_id "$CT_B" > "$BK/pre-backend"; img_id "$CT_A" > "$BK/pre-agent"
  others_snapshot > "$BK/others"; latest_ids > "$BK/latest"
  docker tag "$(cat "$BK/pre-backend")" "$PRE_B"; docker tag "$(cat "$BK/pre-agent")" "$PRE_A"
  ok "backup $BK; running images tagged $PRE_B ($(cut -c1-12 "$BK/pre-backend")) and $PRE_A ($(cut -c1-12 "$BK/pre-agent"))"
  W=$(scratch_dir)
  stage_running "$W"
  (cd "$W" && tar -czf "$BK/orig.tgz" .)
  (cd "$W" && patch -p1 -F0 $PATCH_OPTS < "$KIT" >/dev/null) || { fail "a hunk failed; nothing built (backup kept: $BK)"; exit 1; }
  (cd "$W" && tar -czf "$BK/patched.tgz" "$ROOT_B" "$ROOT_A")
  { echo "FROM $PRE_B"; kit_files | grep "^$ROOT_B/" | while IFS= read -r rel; do echo "COPY $rel $(in_ct "$rel")"; done; } > "$SCRATCH/Dockerfile.backend"
  { echo "FROM $PRE_A"; kit_files | grep "^$ROOT_A/" | while IFS= read -r rel; do echo "COPY $rel $(in_ct "$rel")"; done; } > "$SCRATCH/Dockerfile.agent"
  cp "$SCRATCH/Dockerfile.backend" "$SCRATCH/Dockerfile.agent" "$BK/"
  docker build -q -f "$SCRATCH/Dockerfile.backend" -t "$NEW_B" "$W" >/dev/null || { fail "docker build $NEW_B; nothing running changed (backup: $BK)"; exit 1; }
  ok "built $NEW_B"
  docker build -q -f "$SCRATCH/Dockerfile.agent" -t "$NEW_A" "$W" >/dev/null || { fail "docker build $NEW_A; nothing running changed (backup: $BK)"; exit 1; }
  ok "built $NEW_A"
  docker image inspect -f '{{.Id}}' "$NEW_B" | sed 's/^sha256://' > "$BK/new-backend"
  docker image inspect -f '{{.Id}}' "$NEW_A" | sed 's/^sha256://' > "$BK/new-agent"
  touch "$BK/built"
  say "==> APPLY DONE: $NEW_B + $NEW_A built; proton still runs the old ones."
  say "    next: Chatwoot rc32 (independent), then: sudo bash $SELF --recreate"
  say "    undo before --recreate: sudo bash $SELF --rollback (clears the markers; nothing to re-create)";;

--recreate)
  BK=$(bk_latest)
  case "$(state_of)" in
  built)
    say "==> RECREATE: proton backend -> agent onto the mom-rc32 images (they read $ENVF now)"
    # Marked live BEFORE the first swap, so --rollback restores both even if
    # this stops half-way (re-creating an agent still on its pre image is a restart).
    touch "$BK/live"
    recreate_on backend "$(cat "$BK/new-backend")"; healthy "$CT_B" 8080 || { say "==> backend unhealthy: sudo bash $SELF --rollback"; exit 1; }
    recreate_on agent "$(cat "$BK/new-agent")";     healthy "$CT_A" 8000 || { say "==> agent unhealthy: sudo bash $SELF --rollback"; exit 1; }
    ;;
  live)
    say "==> RECREATE: both on the images they run now (re-read $ENVF)"
    [ "$(img_id "$CT_B")" = "$(cat "$BK/new-backend")" ] || { fail "$CT_B is not on $NEW_B; refusing"; exit 1; }
    [ "$(img_id "$CT_A")" = "$(cat "$BK/new-agent")" ] || { fail "$CT_A is not on $NEW_A; refusing"; exit 1; }
    recreate_on backend "$(cat "$BK/new-backend")"; healthy "$CT_B" 8080 || { say "==> backend unhealthy: check $ENVF, or --rollback"; exit 1; }
    recreate_on agent "$(cat "$BK/new-agent")";     healthy "$CT_A" 8000 || { say "==> agent unhealthy: check $ENVF, or --rollback"; exit 1; }
    ;;
  *) say "nothing staged: run --apply first"; exit 1;;
  esac
  verify_all "$BK"
  [ "$FAILS" = 0 ] && say "==> RECREATE + VERIFY OK (never 'compose up agent': that starts default's image)" \
    || { say "==> RECREATE done, VERIFY: $FAILS problem(s) (rollback: sudo bash $SELF --rollback)"; exit 1; };;

--verify)
  [ "$(state_of)" = live ] || { say "not live (state: $(state_of)); nothing to verify"; exit 1; }
  verify_all "$(bk_latest)"
  [ "$FAILS" = 0 ] && say "==> VERIFY OK" || { say "==> VERIFY: $FAILS problem(s)"; exit 1; };;

--rollback)
  BK=$(bk_latest)
  case "$(state_of)" in
  live)
    say "==> ROLLBACK: backend -> agent back onto the images from before --apply"
    recreate_on backend "$(cat "$BK/pre-backend")"; healthy "$CT_B" 8080 || true
    recreate_on agent "$(cat "$BK/pre-agent")";     healthy "$CT_A" 8000 || true
    [ "$(img_id "$CT_B")" = "$(cat "$BK/pre-backend")" ] && ok "$CT_B back on $(cut -c1-12 "$BK/pre-backend")" || fail "$CT_B not back"
    [ "$(img_id "$CT_A")" = "$(cat "$BK/pre-agent")" ] && ok "$CT_A back on $(cut -c1-12 "$BK/pre-agent")" || fail "$CT_A not back"
    rm -f "$BK/live" "$BK/built";;
  built)
    say "==> ROLLBACK: images were built but never ran; clearing the markers"
    rm -f "$BK/built";;
  *) say "nothing to roll back (state: $(state_of))"; exit 0;;
  esac
  [ "$(latest_ids)" = "$(cat "$BK/latest")" ] && ok "platform-{backend,agent}:latest unchanged" || fail "a shared latest tag moved"
  say "NOTE: kept on purpose (additive, the old images ignore them): the escalation_replied_targets attribute T28 wrote while live, and any Firestore anomaly_thresholds / agent-session documents or BigQuery kb_search_log rows a flag wrote. The new env keys are ignored by the old images. If the Chatwoot image went to rc32, put it back to rc31 after this."
  [ "$FAILS" = 0 ] && say "==> ROLLBACK DONE" || { say "==> ROLLBACK: $FAILS problem(s)"; exit 1; };;

*) say "usage: $0 --dry-run|--apply|--recreate|--verify|--rollback"; exit 2;;
esac
