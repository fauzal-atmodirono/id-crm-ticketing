#!/usr/bin/env bash
# Proton rc27 deploy: WhatsApp AI hand-back (commit 09f6fddf). Proton's
# WhatsApp AI went silent because conv 108 sat `open` + assigned; the 30-min
# stale-handoff resolve never fired (CLOSED lifecycle row, page-1-only scan).
# Made from the rc26 script; same safety model. PROTON ONLY. aeon360 and
# default are not touched, and nothing under /opt/platform is overwritten.
#
# What --apply changes:
#   0. agent DB: `ALTER TABLE ai_actions ADD COLUMN IF NOT EXISTS output_tokens
#      INTEGER, ADD COLUMN IF NOT EXISTS cached_tokens INTEGER` (additive,
#      nullable; old images ignore the columns, so --rollback leaves them).
#      Without it every AI action log write fails (`UndefinedColumn
#      output_tokens`); the table's last row is 11 Aug 2026.
#   1. backend + agent: built from a CLEAN source tarball of one named commit
#      (never from /opt/platform). Tagged platform-{backend,agent}:proton-rc27.
#      Only proton's `backend` and `agent` are re-created; the shared `latest`
#      tags are put back afterwards, even when `up` fails.
#   2. Chatwoot: proton's chatwoot-rails + chatwoot-sidekiq re-created on
#      proton-chatwoot:v4.15.1-custom-rc27 (fork patch 0107, the "Return chat
#      to AI after agent idle" field), pulled from Artifact Registry, built by
#      Cloud Build only.
#   3. NO env change. The script never writes proton.env. Set CHATWOOT_IMAGE to
#      the rc27 image BEFORE --apply (step C), and back before --rollback.
#
# BEHAVIOUR THE MOMENT THE AGENT STARTS (LIFECYCLE_ASSIGNED_IDLE_RESOLVE_MINUTES
# is already 30 on proton): within one scan (60 s) every agent-ASSIGNED,
# non-email, non-phone conversation idle >= 30 min is resolved silently (no
# survey), whatever its lifecycle row says. On 8 Dec that was conv 108 only.
# --dry-run lists the candidates. A resolve is NOT undone by --rollback.
# Phone-call conversations (L2 callbacks included) are never auto-resolved.
#
# ---------------------------------------------------------------------------
# A. Build the Chatwoot rc27 image (Mac, from a CLEAN checkout of the commit
#    you deploy: Cloud Build uploads the local deploy/chatwoot-fork/ folder):
#      git switch --detach <commit>  &&  git status --short deploy/chatwoot-fork   # must be empty
#      gcloud builds submit deploy/chatwoot-fork/ \
#        --config deploy/chatwoot-fork/cloudbuild.yaml \
#        --project lv-playground-genai \
#        --substitutions _REGISTRY=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images,_TAG_SUFFIX=-rc27,_BUILD_SHA=$(git rev-parse --short HEAD)
#    -> pushes .../proton-images/proton-chatwoot:v4.15.1-custom-rc27
#    (cloudbuild.yaml takes _TAG_SUFFIX, not _TAG; a fresh suffix never
#    overwrites a tag another tenant pins.)
#
# B. Make the source tarball (Mac, repo root) of the SAME commit, and copy it
#    with this script to the VM:
#      C=$(git rev-parse --short=8 <commit>)     # e.g. <commit> = dev-yuda
#      git archive --format=tar.gz -o /tmp/rc27-src.tar.gz "$C" backend/apps/backend agent
#      echo "$C" > /tmp/rc27-src.sha
#      gcloud compute scp /tmp/rc27-src.tar.gz /tmp/rc27-src.sha \
#        scripts/ops/proton_deploy_rc27_2026-12-07.sh \
#        crm-ticketing:/tmp/ --zone=asia-southeast2-a --project=lv-playground-genai
#    git archive takes only committed files (no .venv, no local edits, no
#    untracked files). The script checks the tarball holds this run's files
#    and, when git is on the VM, that it was made from the commit in .sha.
#
# C. On the VM (gcloud compute ssh crm-ticketing --zone=asia-southeast2-a):
#      sudo bash /tmp/proton_deploy_rc27_2026-12-07.sh --dry-run
#        -> read: rc27 image found, tarball ok, source compare (files only in
#           the running image = VM-only changes the new image would DROP),
#           env booleans and warnings.
#      edit /opt/platform/deploy/tenants/proton.env (keep the file's inode;
#      edit in place with an editor, not `sed -i` on a bind mount):
#        CHATWOOT_IMAGE=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:v4.15.1-custom-rc27
#      sudo bash /tmp/proton_deploy_rc27_2026-12-07.sh --apply
#        -> health: backend /healthz, agent /healthz, rails /api; aeon360 and
#           default image ids unchanged; `latest` tags unchanged. The applied
#           marker is written only when all of that passes.
#      edit proton.env again: the env additions below (flags on).
#      sudo bash /tmp/proton_deploy_rc27_2026-12-07.sh --recreate
#        -> re-creates proton backend + agent so they re-read proton.env;
#           prints the env booleans (file and running) and the warnings.
#      sudo bash /tmp/proton_deploy_rc27_2026-12-07.sh --rollback   # if needed
#        -> backend + agent back to the images running before --apply at once.
#           Chatwoot goes back only when CHATWOOT_IMAGE in proton.env is set
#           back to the saved image (the script prints it); then run
#           --rollback again. Old images ignore the new flags, so the env
#           additions may stay; set them back to false if you prefer.
#    If the dry run lists files ONLY in the running image and you have checked
#    they may go, run --apply with RC27_ALLOW_DROPPED=1.
#
# Task 17 (Twilio recording cleanup) ships with its own script, and its code
# is already in this tarball. AFTER rc27 IS APPLIED, use THIS script's
# --recreate (e.g. to flip PHONE_RECORDING_TWILIO_DELETE_ENABLED) and
# --rollback -- never Task 17's --recreate/--rollback/--apply, which would put
# proton's backend back on a pre-rc27 image (that script now refuses while
# rc27 is applied). Only its --backfill-* modes are still needed. --dry-run and
# --apply here say when Task 17's deploy is applied.
#
# STALE CHATWOOT_IMAGE PIN: you set CHATWOOT_IMAGE to rc27 before --apply. If
# --apply stops before Chatwoot moves, or after --rollback, proton.env can name
# a different image than rails runs; the next plain `docker compose -p proton
# ... up` would then move Chatwoot. Every mode ends with a WARNING and the
# exact line to put back when the two differ.
#
# ---------------------------------------------------------------------------
# ENV: none required. LIFECYCLE_ENABLED=true and
# LIFECYCLE_ASSIGNED_IDLE_RESOLVE_MINUTES=30 are already set on proton. Per
# inbox, CRM -> Inbox -> Business Hours -> "Return chat to AI after agent idle"
# overrides it (0 = never for that inbox; empty = the env value).
# ---------------------------------------------------------------------------
# No secret value is ever printed: env lines are reported as true/false/set/
# unset only, image refs are not secrets.
set -euo pipefail
MODE="${1:---dry-run}"
D="${PLATFORM_DEPLOY_DIR:-/opt/platform/deploy}"
BK_ROOT="${DEPLOY_BACKUP_ROOT:-/backups}"
SRC="${DEPLOY_SRC_DIR:-/tmp}"
BUILD_ROOT="${DEPLOY_BUILD_ROOT:-/var/tmp}"
TARBALL="$SRC/rc27-src.tar.gz"
SHAFILE="$SRC/rc27-src.sha"
IMG=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:v4.15.1-custom-rc27
NEW_B=platform-backend:proton-rc27
NEW_A=platform-agent:proton-rc27
PRE_B=platform-backend:pre-rc27
PRE_A=platform-agent:pre-rc27
ENVF=tenants/proton.env
C="docker compose -p proton -f docker-compose.tenant.yml --env-file $ENVF"
# Files only this run added: their presence proves the tarball is new enough.
MUST_HAVE="backend/apps/backend/Dockerfile agent/Dockerfile
backend/apps/backend/src/chatbot/features/chat/phone/call_queue.py
backend/apps/backend/src/chatbot/features/chat/whatsapp_templates.py
agent/app/services/media_notes.py
backend/apps/backend/src/chatbot/features/chat/phone/team_directory.py"
OTHERS="aeon360-backend aeon360-agent aeon360-chatwoot-rails aeon360-chatwoot-sidekiq default-backend default-agent default-chatwoot-rails default-chatwoot-sidekiq"
cd "$D"

say() { printf '%s\n' "$*"; }
img_id() { docker inspect -f '{{.Image}}' "$1" 2>/dev/null || echo none; }
img_ref() { docker inspect -f '{{.Config.Image}}' "$1" 2>/dev/null || echo none; }
short() { printf '%s' "$1" | sed 's/^sha256://' | cut -c1-12; }
tag_of() { printf '%s' "$1" | sed 's#.*:##'; }

# Newest backup dir of this deploy in which something was changed (it holds
# the `changed` marker), or empty. A dir without it is an --apply that
# stopped before touching anything.
latest_bk() {
  local d
  for d in $(ls -1d "$BK_ROOT"/predeploy-rc27-* 2>/dev/null | sort -r || true); do
    [ -e "$d/changed" ] && { printf '%s' "$d"; return 0; }
  done
  return 0
}

# ---- env, booleans only -------------------------------------------------
# Value of NAME in proton.env, quotes stripped. Kept in a variable, never printed.
env_value() {
  local line; line=$(grep -E "^$1=" "$ENVF" | tail -1 || true)
  line=${line#*=}; line=${line%\"}; line=${line#\"}; line=${line%\'}; line=${line#\'}
  printf '%s' "$line"
}
# $1 = bool|val, $2 = value -> true|false|set|unset|not-a-boolean
classify() {
  local v; v=$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')
  [ -n "$v" ] || { echo unset; return; }
  [ "$1" = val ] && { echo set; return; }
  case "$v" in true|1|yes|on) echo true;; false|0|no|off) echo false;; *) echo not-a-boolean;; esac
}
running_value() { docker exec "$1" printenv "$2" 2>/dev/null || true; }

B_BOOL="PHONE_HOLD_TRANSFER_ENABLED PHONE_TEAM_TRANSFER_ENABLED ROUTING_INBOX_MEMBERSHIP_ENABLED PHONE_QUEUE_ENABLED PHONE_AFTER_HOURS_ENABLED PHONE_VOICEMAIL_INGEST_ENABLED PHONE_DTMF_MENU_ENABLED PHONE_RSA_AFTER_HOURS_BYPASS ASSIST_MEDIA_DESCRIBE_ENABLED ASSIST_MEDIA_UNDERSTANDING_ENABLED TRANSLATION_OUTBOUND_TAMIL_ENABLED PHONE_HANDOFF_ENABLED PHONE_AGENT_SOFTPHONE_ENABLED"
B_VAL="PHONE_L2_CALLBACK_LABEL PHONE_AGENT_RING_TIMEOUT_SECONDS PHONE_IVR_RSA_NUMBER CRM_PUBLIC_URL WHATSAPP_TEMPLATE_SIDS_JSON PHONE_QUEUE_DATABASE_URL CALL_ABANDON_DATABASE_URL PHONE_QUEUE_HOLD_MEDIA_URL PHONE_QUEUE_HOLD_SECONDS PHONE_QUEUE_MAX_WAIT_SECONDS PHONE_QUEUE_ANSWER_TARGET_SECONDS ROUTING_INBOX_MEMBERS_CACHE_SECONDS"
A_BOOL="MEDIA_AGENT_NOTES_ENABLED BOUNCE_HANDLING_ENABLED LIFECYCLE_SURVEY_ENABLED"
A_VAL="LIFECYCLE_SOCIAL_WINDOW_HOURS LIFECYCLE_ASSIGNED_IDLE_RESOLVE_MINUTES"

env_report() {
  say "env (proton.env file / running container; unset = code default):"
  local n kind svc
  for n in $B_BOOL $B_VAL $A_BOOL $A_VAL; do
    case " $B_BOOL $A_BOOL " in *" $n "*) kind=bool;; *) kind=val;; esac
    case " $A_BOOL $A_VAL " in *" $n "*) svc=agent;; *) svc=backend;; esac
    printf '  %-36s [%-7s] file=%-13s running=%s\n' "$n" "$svc" \
      "$(classify "$kind" "$(env_value "$n")")" \
      "$(classify "$kind" "$(running_value "proton-$svc" "$n")")"
  done
  local ci; ci=$(env_value CHATWOOT_IMAGE)
  say "  CHATWOOT_IMAGE (file) tag: $(tag_of "${ci:-unset}")$( [ "$ci" = "$IMG" ] && echo '  (= rc27)')"
}
is_true() { [ "$(classify bool "$(env_value "$1")")" = true ]; }
is_unset() { [ "$(classify val "$(env_value "$1")")" = unset ]; }
# Dependency checks on the file. Warnings only; nothing is changed.
env_warnings() {
  local w=0 tj
  warn() { say "  WARN: $*"; w=$((w + 1)); }
  if is_true PHONE_TEAM_TRANSFER_ENABLED && ! is_true PHONE_HOLD_TRANSFER_ENABLED; then
    warn "PHONE_TEAM_TRANSFER_ENABLED needs PHONE_HOLD_TRANSFER_ENABLED=true (the backend refuses to start)"; fi
  if [ "$(env_value PHONE_L2_CALLBACK_LABEL | tr '[:upper:]' '[:lower:]' | tr -d ' ')" = escalate ]; then
    warn "PHONE_L2_CALLBACK_LABEL=escalate is rejected (it triggers the email escalation flow)"; fi
  if is_true PHONE_AFTER_HOURS_ENABLED && ! is_true PHONE_QUEUE_ENABLED; then
    warn "PHONE_AFTER_HOURS_ENABLED needs PHONE_QUEUE_ENABLED=true on the AI phone path"; fi
  if is_true PHONE_AFTER_HOURS_ENABLED && ! is_true PHONE_VOICEMAIL_INGEST_ENABLED; then
    warn "PHONE_AFTER_HOURS_ENABLED without PHONE_VOICEMAIL_INGEST_ENABLED: the message asks for a voicemail that is never taken"; fi
  if is_true PHONE_QUEUE_ENABLED && ! is_true PHONE_HANDOFF_ENABLED; then
    warn "PHONE_QUEUE_ENABLED needs PHONE_HANDOFF_ENABLED=true"; fi
  if is_true PHONE_QUEUE_ENABLED && is_unset PHONE_QUEUE_DATABASE_URL && is_unset CALL_ABANDON_DATABASE_URL; then
    warn "PHONE_QUEUE_ENABLED with no PHONE_QUEUE_DATABASE_URL or CALL_ABANDON_DATABASE_URL: the queue silently stays off"; fi
  if is_true PHONE_DTMF_MENU_ENABLED; then
    warn "PHONE_DTMF_MENU_ENABLED is true; it stays false (9 Nov decision, AI-first phone)"; fi
  if is_true PHONE_QUEUE_ENABLED && is_true PHONE_AFTER_HOURS_ENABLED \
     && [ "$(classify bool "$(env_value PHONE_RSA_AFTER_HOURS_BYPASS)")" != false ] && is_unset PHONE_IVR_RSA_NUMBER; then
    warn "PHONE_IVR_RSA_NUMBER is empty: an urgent call nobody answers cannot reach the RSA line"; fi
  if ! is_unset WHATSAPP_TEMPLATE_SIDS_JSON; then
    is_unset CRM_PUBLIC_URL && warn "WHATSAPP_TEMPLATE_SIDS_JSON is set but CRM_PUBLIC_URL is not: alert links show '-'"
    tj=$(env_value WHATSAPP_TEMPLATE_SIDS_JSON | docker exec -i proton-backend python -c \
      'import json,sys
try: d=json.load(sys.stdin)
except Exception: print("invalid"); sys.exit()
print("keys=" + ",".join(sorted(d)) if isinstance(d, dict) else "invalid")' 2>/dev/null || echo unknown)
    case "$tj" in
      invalid) warn "WHATSAPP_TEMPLATE_SIDS_JSON is not a JSON object: every alert stays free text";;
      keys=*) say "  templates: $tj"
              case "$tj" in *dealer_alert*) warn "dealer_alert is reserved (not submitted to Meta); remove it";; esac;;
      *) say "  templates: could not check (backend not running?)";;
    esac
  fi
  if is_true MEDIA_AGENT_NOTES_ENABLED && ! is_true ASSIST_MEDIA_DESCRIBE_ENABLED; then
    warn "MEDIA_AGENT_NOTES_ENABLED needs ASSIST_MEDIA_DESCRIBE_ENABLED=true (else no notes)"; fi
  if is_true TRANSLATION_OUTBOUND_TAMIL_ENABLED; then
    say "  NOTE: TRANSLATION_OUTBOUND_TAMIL_ENABLED is on: only after the Task 10 Tamil review passed (avg >= 4.0, no 1)"; fi
  say "  NOTE: Chatwoot phone inbox working hours must match the spoken SOP hours; switch on 'Customer pop-up card' in Custom features"
  say "  env warnings: $w"
}

# ---- source tarball ------------------------------------------------------
tarball_ok() {
  [ -s "$TARBALL" ] || { say "FAIL: missing $TARBALL (see header, step B)"; return 1; }
  [ -s "$SHAFILE" ] || { say "FAIL: missing $SHAFILE (see header, step B)"; return 1; }
  local list f sha full
  list=$(tar -tzf "$TARBALL") || { say "FAIL: $TARBALL is not a readable tar.gz"; return 1; }
  for f in $MUST_HAVE; do
    grep -qx "$f" <<< "$list" || { say "FAIL: tarball lacks $f (too old a commit?)"; return 1; }
  done
  # rc27's own change, by content (it adds no file): the hand-back key.
  tar -xzOf "$TARBALL" agent/app/services/lifecycle_scanner.py 2>/dev/null \
    | grep -q "assigned_idle_resolve_minutes" \
    || { say "FAIL: tarball's lifecycle_scanner.py lacks the rc27 hand-back (too old a commit?)"; return 1; }
  sha=$(tr -dc '0-9a-f' < "$SHAFILE")
  [ -n "$sha" ] || { say "FAIL: $SHAFILE holds no commit id"; return 1; }
  if command -v git >/dev/null 2>&1; then
    full=$(gzip -dc "$TARBALL" | git get-tar-commit-id 2>/dev/null || true)
    case "$full" in
      "$sha"*) say "ok: tarball made from commit $sha";;
      "") say "NOTE: tarball carries no commit id; trusting $SHAFILE ($sha)";;
      *) say "FAIL: tarball is commit $(printf '%s' "$full" | cut -c1-8), $SHAFILE says $sha"; return 1;;
    esac
  else
    say "ok: tarball has this run's files (commit $sha per $SHAFILE; git not on the VM to cross-check)"
  fi
}
# $1 = dir; unpacks the tarball into it
unpack() { tar -xzf "$TARBALL" -C "$1" --no-same-owner; }

# Files the new image would DROP (only in the running image) and how many
# differ. $1 = unpacked tree, $2 = output file. Returns non-zero when the
# running code could not be read (then nothing may be assumed). Names only,
# never content.
source_compare() {
  local t pk rc=0
  t=$(mktemp -d); : > "$2"
  pk=$(docker exec proton-backend python -c "import chatbot,os;print(os.path.dirname(chatbot.__file__))" 2>/dev/null) || rc=1
  [ "$rc" -eq 0 ] && { docker cp "proton-backend:$pk" "$t/b" >/dev/null 2>&1 || rc=1; }
  [ "$rc" -eq 0 ] && { docker cp "proton-agent:/app/app" "$t/a" >/dev/null 2>&1 || rc=1; }
  [ "$rc" -eq 0 ] && [ -d "$t/b" ] && [ -d "$t/a" ] \
    && [ -d "$1/backend/apps/backend/src/chatbot" ] && [ -d "$1/agent/app" ] || rc=1
  if [ "$rc" -eq 0 ]; then
    cmp_tree "backend" "$t/b" "$1/backend/apps/backend/src/chatbot" >> "$2"
    cmp_tree "agent" "$t/a" "$1/agent/app" >> "$2"
  else
    say "FAIL: could not read the running proton code to compare"
  fi
  rm -rf "$t"
  return "$rc"
}
only_running() { local n; n=$(grep -c '^ONLY-RUNNING ' "$1" || true); printf '%s' "${n:-0}"; }
cmp_tree() {  # $1 label, $2 running dir, $3 new dir
  local r n f
  r=$(cd "$2" && find . -name '*.py' -not -path '*/__pycache__/*' | sort)
  n=$(cd "$3" && find . -name '*.py' -not -path '*/__pycache__/*' | sort)
  comm -23 <(printf '%s\n' "$r") <(printf '%s\n' "$n") | sed "/^$/d; s#^\./#ONLY-RUNNING $1 #"
  comm -12 <(printf '%s\n' "$r") <(printf '%s\n' "$n") | sed '/^$/d' | while read -r f; do
    cmp -s "$2/$f" "$3/$f" || printf 'CHANGED %s %s\n' "$1" "${f#./}"
  done
  printf '%s %s new=%s changed=%s\n' "SUMMARY" "$1" \
    "$(comm -13 <(printf '%s\n' "$r") <(printf '%s\n' "$n") | grep -c . || true)" \
    "$(comm -12 <(printf '%s\n' "$r") <(printf '%s\n' "$n") | sed '/^$/d' | while read -r f; do cmp -s "$2/$f" "$3/$f" || echo x; done | grep -c . || true)"
  return 0
}
show_compare() {  # $1 = compare file
  grep '^SUMMARY ' "$1" | sed 's/^SUMMARY /  files vs running: /'
  if grep -q '^ONLY-RUNNING ' "$1"; then
    say "  files ONLY in the running image (the new image drops them; check each is meant to go):"
    grep '^ONLY-RUNNING ' "$1" | sed 's/^ONLY-RUNNING /    /' | sed -n "1,40p"
  else
    say "  no file of the running image is dropped"
  fi
}

# ---- health ----------------------------------------------------------------
backend_healthy() {
  for _ in $(seq 1 60); do
    docker exec proton-backend python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=5).status==200 else 1)" 2>/dev/null && { say "ok: backend /healthz 200"; return 0; }
    sleep 5
  done
  say "FAIL: backend not healthy"; docker logs proton-backend --tail 30 2>&1 | cut -c1-200; return 1
}
agent_healthy() {
  for _ in $(seq 1 60); do
    docker exec proton-agent python3 -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=5).status==200 else 1)" 2>/dev/null && { say "ok: agent /healthz 200"; return 0; }
    sleep 5
  done
  say "FAIL: agent not healthy"; docker logs proton-agent --tail 30 2>&1 | cut -c1-200; return 1
}
rails_healthy() {
  for _ in $(seq 1 60); do
    docker exec proton-chatwoot-rails wget -qO- http://127.0.0.1:3000/api 2>/dev/null | grep -q '"data_services":"ok"' && { say "ok: rails /api data_services ok"; return 0; }
    sleep 5
  done
  say "FAIL: rails not healthy after 5 min"; return 1
}

# ---- image swaps -----------------------------------------------------------
# The shared `latest` tags are put back whatever happens (also on Ctrl-C or
# an error exit), so aeon360/default never pick up proton's image.
SAVED_B=""; SAVED_A=""
restore_latest() {
  [ -n "$SAVED_B" ] && docker tag "$SAVED_B" platform-backend:latest && SAVED_B=""
  [ -n "$SAVED_A" ] && docker tag "$SAVED_A" platform-agent:latest && SAVED_A=""
  return 0
}
trap restore_latest EXIT
trap 'restore_latest; exit 130' INT TERM
# $1 = backend image, $2 = agent image. Re-creates proton backend + agent only.
recreate_on() {
  local rc=0
  SAVED_B=$(docker image inspect -f '{{.Id}}' platform-backend:latest 2>/dev/null || true)
  SAVED_A=$(docker image inspect -f '{{.Id}}' platform-agent:latest 2>/dev/null || true)
  if [ -z "$SAVED_B" ] || [ -z "$SAVED_A" ]; then
    SAVED_B=""; SAVED_A=""
    say "FAIL: cannot read the current latest tags; nothing re-tagged, nothing re-created"; return 1
  fi
  { docker tag "$1" platform-backend:latest && docker tag "$2" platform-agent:latest \
      && $C up -d --no-build --no-deps --force-recreate backend agent 2>&1 | tail -3; } || rc=$?
  restore_latest
  [ "$rc" -eq 0 ] || { say "FAIL: compose up backend agent (latest tags restored)"; return "$rc"; }
  # proton's own bookmark tags (other proton scripts recreate from these)
  docker tag "$1" platform-backend:proton-demo; docker tag "$2" platform-agent:proton-demo
  [ "$(img_id proton-backend)" = "$(docker image inspect -f '{{.Id}}' "$1")" ] || { say "FAIL: proton-backend is not on $1"; return 1; }
  [ "$(img_id proton-agent)" = "$(docker image inspect -f '{{.Id}}' "$2")" ] || { say "FAIL: proton-agent is not on $2"; return 1; }
  say "ok: proton backend + agent on $1 / $2; latest tags unchanged"
}
recreate_chatwoot() {
  $C up -d --no-build --no-deps --force-recreate chatwoot-rails chatwoot-sidekiq 2>&1 | tail -3
}
others_snapshot() {  # image id of every aeon360/default container
  local c; for c in $OTHERS; do printf '%s %s\n' "$c" "$(img_id "$c")"; done
}
latest_snapshot() {
  printf 'backend %s\nagent %s\n' "$(docker image inspect -f '{{.Id}}' platform-backend:latest)" \
    "$(docker image inspect -f '{{.Id}}' platform-agent:latest)"
}
proton_state() {
  say "proton now: backend $(short "$(img_id proton-backend)")  agent $(short "$(img_id proton-agent)")  rails $(tag_of "$(img_ref proton-chatwoot-rails)")  sidekiq $(tag_of "$(img_ref proton-chatwoot-sidekiq)")"
  say "latest:     backend $(short "$(docker image inspect -f '{{.Id}}' platform-backend:latest 2>/dev/null || echo none)")  agent $(short "$(docker image inspect -f '{{.Id}}' platform-agent:latest 2>/dev/null || echo none)")  (kept as is)"
}
# proton.env's CHATWOOT_IMAGE vs the image rails runs. A difference means the
# next plain `compose up` of proton would move Chatwoot. Never fails.
pin_check() {
  local f r
  f=$(env_value CHATWOOT_IMAGE 2>/dev/null || true); r=$(img_ref proton-chatwoot-rails)
  [ "$r" = none ] && return 0
  [ "$f" = "$r" ] && return 0
  say "WARNING: proton.env CHATWOOT_IMAGE (tag $( [ -n "$f" ] && tag_of "$f" || echo unset)) differs from what Chatwoot runs ($(tag_of "$r"))."
  say "  The next 'docker compose -p proton ... up' would move Chatwoot. Unless you are about to"
  say "  run --apply, put this line back in $D/$ENVF:"
  say "    CHATWOOT_IMAGE=$r"
  return 0
}
task17_note() {
  local m; m=$(ls -1d "$BK_ROOT"/predeploy-twilio-rec-cleanup-*/applied 2>/dev/null | sort | tail -1 || true)
  [ -n "$m" ] || return 0
  say "NOTE: Task 17's backend deploy is applied ($m). Its code is in rc27. After rc27, use THIS"
  say "      script's --recreate/--rollback only; Task 17's --recreate/--rollback refuse while rc27 is applied."
}
# ---- agent DB: ai_actions token columns (additive) ------------------------
AGENT_DB="${AGENT_DB_NAME:-agent_proton}"
PGC="${PG_CONTAINER:-platform-infra-postgres-1}"
ai_actions_missing() {  # prints the missing column names (empty = none)
  docker exec "$PGC" psql -U postgres -d "$AGENT_DB" -Atc \
    "select c from (values ('output_tokens'),('cached_tokens')) v(c) where c not in (select column_name from information_schema.columns where table_name='ai_actions')" 2>/dev/null
}
ai_actions_migrate() {
  docker exec "$PGC" psql -U postgres -d "$AGENT_DB" -v ON_ERROR_STOP=1 -qc \
    "ALTER TABLE ai_actions ADD COLUMN IF NOT EXISTS output_tokens INTEGER, ADD COLUMN IF NOT EXISTS cached_tokens INTEGER" >/dev/null \
    || { say "FAIL: ai_actions ALTER on $AGENT_DB"; return 1; }
  [ -z "$(ai_actions_missing)" ] || { say "FAIL: ai_actions still lacks: $(ai_actions_missing | tr '\n' ' ')"; return 1; }
  say "ok: ai_actions has output_tokens + cached_tokens ($AGENT_DB)"
}
# Conversations the new scanner resolves on its first tick (assigned, open or
# pending, non-email, not a phone call, idle >= LIFECYCLE_ASSIGNED_IDLE_RESOLVE_MINUTES).
# Per-inbox overrides set in the CRM are not applied here; ids only, no content.
handback_candidates() {
  local m; m=$(env_value LIFECYCLE_ASSIGNED_IDLE_RESOLVE_MINUTES)
  case "$m" in ''|*[!0-9]*) say "  hand-back: LIFECYCLE_ASSIGNED_IDLE_RESOLVE_MINUTES unset/invalid -> off (0)"; return 0;; esac
  [ "$m" -gt 0 ] || { say "  hand-back: LIFECYCLE_ASSIGNED_IDLE_RESOLVE_MINUTES=0 -> off"; return 0; }
  say "  hand-back: conversations the first scan resolves (env $m min; per-inbox overrides not applied):"
  docker exec "$PGC" psql -U postgres -d chatwoot_proton -Atc \
    "select '    conv '||c.id||' inbox '||c.inbox_id||' assignee '||c.assignee_id||' idle '||round(extract(epoch from now()-c.last_activity_at)/60)||' min' from conversations c join inboxes i on i.id=c.inbox_id where c.status in (0,2) and c.assignee_id is not null and i.channel_type<>'Channel::Email' and coalesce(c.additional_attributes->>'session_id','') not like 'phone-%' and coalesce(c.custom_attributes->>'external_id','') not like 'phone-%' and c.custom_attributes->>'caller_phone_source' is null and c.last_activity_at < now() - make_interval(mins => $m) order by c.id" 2>/dev/null \
    | sed '/^$/d' | { grep . || say "    (none)"; }
}
backend_status_now() {
  if docker exec proton-backend python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=5).status==200 else 1)" >/dev/null 2>&1
  then say "backend /healthz now: 200"
  else say "backend /healthz now: NOT 200 (already failing before any change)"; fi
}
tracebacks() {
  say "tracebacks since start: backend=$(docker logs proton-backend 2>&1 | grep -c Traceback || true) agent=$(docker logs proton-agent 2>&1 | grep -c Traceback || true)"
}

case "$MODE" in
--dry-run)
  say "==> DRY RUN (nothing changes)"
  proton_state
  backend_status_now
  task17_note
  B=$(latest_bk)
  [ -n "$B" ] && say "last backup: $B$( [ -e "$B/applied" ] && echo ' [applied]')$( [ -e "$B/changed" ] && [ ! -e "$B/applied" ] && [ ! -e "$B/rolled-back" ] && echo ' [CHANGED, not finished: --rollback first]')$( [ -e "$B/rolled-back" ] && echo ' [rolled back]')"
  if docker manifest inspect "$IMG" >/dev/null 2>&1; then say "ok: rc27 Chatwoot image exists in Artifact Registry"
  else say "FAIL: rc27 Chatwoot image not found or registry not reachable ($(tag_of "$IMG")); run step A first"; fi
  if tarball_ok; then
    W=$(mktemp -d "$BUILD_ROOT/rc27-dry.XXXXXX"); unpack "$W"
    CMPF=$(mktemp)
    if source_compare "$W" "$CMPF"; then
      show_compare "$CMPF"
      say "  files the new image changes (first 60):"
      grep '^CHANGED ' "$CMPF" | sed 's/^CHANGED /    /' | sed -n "1,60p" || true
      [ "$(only_running "$CMPF")" = 0 ] || say "NOTE: --apply stops on dropped files unless RC27_ALLOW_DROPPED=1"
    fi
    rm -rf "$W" "$CMPF"
  fi
  env_report
  env_warnings
  miss=$(ai_actions_missing | tr '\n' ' ')
  [ -n "${miss// /}" ] && say "  ai_actions lacks: $miss-> --apply adds them" || say "  ai_actions: token columns present"
  handback_candidates
  say "aeon360/default containers (recorded at --apply, compared after):"
  others_snapshot | while read -r c i; do say "  $c $(short "$i")"; done
  pin_check
  say "==> dry-run complete";;

--apply)
  W=""
  trap '[ -n "$W" ] && rm -rf "$W"; restore_latest; pin_check' EXIT
  task17_note
  B=$(latest_bk)
  if [ -n "$B" ] && [ -e "$B/changed" ] && [ ! -e "$B/rolled-back" ]; then
    [ -e "$B/applied" ] && say "already applied ($B); use --rollback first" \
      || say "a previous --apply changed things but did not finish ($B); run --rollback first"
    exit 1
  fi
  # Every check before anything changes.
  [ "$(env_value CHATWOOT_IMAGE)" = "$IMG" ] || { say "FAIL: set CHATWOOT_IMAGE=$IMG in $D/$ENVF first (you edit it; see header C)"; exit 1; }
  tarball_ok || exit 1
  docker pull -q "$IMG" >/dev/null || { say "FAIL: cannot pull the rc27 Chatwoot image; nothing changed"; exit 1; }
  say "ok: rc27 Chatwoot image pulled"
  for c in proton-backend proton-agent proton-chatwoot-rails proton-chatwoot-sidekiq; do
    [ "$(img_id "$c")" != none ] || { say "FAIL: container $c not found; nothing changed"; exit 1; }
  done
  BK="$BK_ROOT/predeploy-rc27-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$BK"; chmod 700 "$BK"
  cp -p "$ENVF" "$BK/proton.env"; cp "$0" "$BK/" 2>/dev/null || true; cp "$SHAFILE" "$BK/"
  img_id proton-backend > "$BK/backend-image"; img_id proton-agent > "$BK/agent-image"
  img_ref proton-chatwoot-rails > "$BK/rails-image"; img_ref proton-chatwoot-sidekiq > "$BK/sidekiq-image"
  others_snapshot > "$BK/others-before"; latest_snapshot > "$BK/latest-before"
  docker tag "$(cat "$BK/backend-image")" "$PRE_B"; docker tag "$(cat "$BK/agent-image")" "$PRE_A"
  handback_candidates > "$BK/handback-candidates.txt" 2>&1 || true
  ai_actions_migrate || { say "Nothing else changed."; exit 1; }
  say "ok: backup in $BK (backend $(short "$(cat "$BK/backend-image")"), agent $(short "$(cat "$BK/agent-image")"), rails $(tag_of "$(cat "$BK/rails-image")")); running images tagged $PRE_B / $PRE_A"
  SHA=$(tr -dc '0-9a-f' < "$SHAFILE")
  W=$(mktemp -d "$BUILD_ROOT/rc27-build.XXXXXX")
  unpack "$W"
  source_compare "$W" "$BK/source-compare.txt" || { say "Nothing deployed."; exit 1; }
  show_compare "$BK/source-compare.txt"
  only=$(only_running "$BK/source-compare.txt")
  if [ "$only" != 0 ] && [ "${RC27_ALLOW_DROPPED:-0}" != 1 ]; then
    say "STOP: $only file(s) only in the running image (list above, also $BK/source-compare.txt). Nothing deployed."
    say "      Check them; if they may go, re-run with RC27_ALLOW_DROPPED=1."
    exit 1
  fi
  docker build --label "org.opencontainers.image.revision=$SHA" -t "$NEW_B" "$W/backend/apps/backend" > "$BK/build-backend.log" 2>&1 \
    || { tail -20 "$BK/build-backend.log"; say "FAIL: backend build (nothing deployed)"; exit 1; }
  docker build --label "org.opencontainers.image.revision=$SHA" -t "$NEW_A" "$W/agent" > "$BK/build-agent.log" 2>&1 \
    || { tail -20 "$BK/build-agent.log"; say "FAIL: agent build (nothing deployed)"; exit 1; }
  say "ok: built $NEW_B and $NEW_A from commit $SHA"
  touch "$BK/changed"
  recreate_on "$NEW_B" "$NEW_A" || { say "run --rollback"; exit 1; }
  backend_healthy || { say "run --rollback"; exit 1; }
  agent_healthy || { say "run --rollback"; exit 1; }
  recreate_chatwoot || { say "FAIL: compose up chatwoot-rails chatwoot-sidekiq; run --rollback"; exit 1; }
  rails_healthy || { say "run --rollback"; exit 1; }
  [ "$(img_ref proton-chatwoot-rails)" = "$IMG" ] && [ "$(img_ref proton-chatwoot-sidekiq)" = "$IMG" ] \
    || { say "FAIL: rails/sidekiq not on rc27; run --rollback"; exit 1; }
  say "rails git_sha: $(docker exec proton-chatwoot-rails cat /app/.git_sha 2>/dev/null || echo unknown)"
  others_snapshot > "$BK/others-after"
  if ! diff -q "$BK/others-before" "$BK/others-after" >/dev/null; then
    say "FAIL: an aeon360/default container changed image:"; diff "$BK/others-before" "$BK/others-after" || true
    say "      investigate before anything else; proton is on rc27"; exit 1
  fi
  say "ok: aeon360 and default containers unchanged"
  latest_snapshot > "$BK/latest-after"
  diff -q "$BK/latest-before" "$BK/latest-after" >/dev/null || { say "FAIL: a latest tag moved; restore it from $BK/latest-before"; exit 1; }
  say "ok: latest tags unchanged"
  tracebacks
  touch "$BK/applied"
  say "==> APPLY DONE (marker $BK/applied). The hand-back is live (env already 30 min)."
  say "    resolved on the first scan (list as of --apply): $BK/handback-candidates.txt"
  say "    check: docker logs proton-agent 2>&1 | grep -c 'failed to log chat-agent ai_actions' stays 0";;

--recreate)
  # After editing proton.env: re-create backend + agent so they re-read it.
  B=$(latest_bk)
  { [ -n "$B" ] && [ -e "$B/applied" ] && [ ! -e "$B/rolled-back" ]; } || { say "not applied; run --apply first"; exit 1; }
  env_warnings
  # The images proton runs now (rc27, or a later proton-only hotfix): only the
  # env is re-read, the code stays as it is.
  RB=$(img_id proton-backend); RA=$(img_id proton-agent)
  [ "$RB" = "$(docker image inspect -f '{{.Id}}' "$NEW_B")" ] && [ "$RA" = "$(docker image inspect -f '{{.Id}}' "$NEW_A")" ] \
    || say "NOTE: proton is not on $NEW_B/$NEW_A (a later proton deploy?); keeping its current images"
  recreate_on "$RB" "$RA" || exit 1
  backend_healthy || exit 1
  agent_healthy || exit 1
  env_report
  tracebacks
  pin_check
  say "==> RECREATED.";;

--rollback)
  B=$(latest_bk)
  { [ -n "$B" ] && [ -f "$B/backend-image" ]; } || { say "no backup under $BK_ROOT/predeploy-rc27-*"; exit 1; }
  say "==> ROLLBACK from $B"
  docker image inspect "$(cat "$B/backend-image")" >/dev/null && docker image inspect "$(cat "$B/agent-image")" >/dev/null \
    || { say "FAIL: a backed-up image is gone ($PRE_B / $PRE_A)"; exit 1; }
  recreate_on "$(cat "$B/backend-image")" "$(cat "$B/agent-image")" || exit 1
  backend_healthy || true
  agent_healthy || true
  OLD=$(cat "$B/rails-image")
  if [ "$(img_ref proton-chatwoot-rails)" = "$OLD" ] && [ "$(img_ref proton-chatwoot-sidekiq)" = "$(cat "$B/sidekiq-image")" ]; then
    say "ok: Chatwoot already on $(tag_of "$OLD")"
  elif [ "$(env_value CHATWOOT_IMAGE)" = "$OLD" ]; then
    recreate_chatwoot || { say "FAIL: compose up chatwoot-rails chatwoot-sidekiq; backend + agent are back"; exit 1; }
    rails_healthy || true
  else
    say "PARTIAL: backend + agent are back. For Chatwoot, set in $D/$ENVF:"
    say "    CHATWOOT_IMAGE=$OLD"
    say "  then run --rollback again."
    exit 3
  fi
  rm -f "$B/applied"; touch "$B/rolled-back"
  proton_state
  pin_check
  say "==> ROLLBACK DONE (new flags in proton.env are ignored by the old images; set them back to false if you prefer)";;

-h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d';;
*) say "usage: $0 --dry-run|--apply|--recreate|--rollback"; exit 2;;
esac
