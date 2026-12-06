#!/usr/bin/env bash
# Proton Power BI: a read-only BigQuery identity for the live report
# (plan 2026-11-24-rfp-remaining-builds.md, Task 11; RFP 4.55).
#
# Creates service account proton-powerbi-reader and grants it only:
#   roles/bigquery.dataViewer   on dataset proton_crm (this dataset, nothing else)
#   roles/bigquery.jobUser      on project lv-playground-genai (needed to run queries)
# WARNING: dataViewer on the dataset lets this identity read EVERY table in
# proton_crm, including the raw conversations table (customer message text and
# personal data), not only the reporting views. Treat the key as PII-sensitive.
# Rotate it at least every 90 days: --revoke, then --apply with a new --key-out.
#
# Run it yourself (it needs IAM rights on the project). Order:
#   bash scripts/ops/proton_powerbi_reader_2026-11-24.sh --dry-run --key-out ~/proton-pbi-key.json
#     -> read every command it prints. Nothing is run, nothing is written.
#   bash scripts/ops/proton_powerbi_reader_2026-11-24.sh --apply   --key-out ~/proton-pbi-key.json
#   bash scripts/ops/proton_powerbi_reader_2026-11-24.sh --revoke
#     -> removes both bindings, deletes every user-managed key, deletes the SA.
#        Prints its commands and asks you to type the SA name before it acts.
# --dry-run is the default. --apply is safe to re-run: an existing SA or binding
# is not an error (an existing --key-out file IS refused, so a key is never
# silently replaced or duplicated).
#
# The key is a long-lived secret. It is written ONLY to the path you give with
# --key-out (refused if that path is inside this git repo), mode 600. This script
# prints the path and the key's id, never the contents. Hand the file to Proton
# through their secret channel, then delete your local copy.
#
# If your organisation forbids key creation (iam.disableServiceAccountKeyCreation)
# the script says so and prints the alternative instead of failing obscurely.
set -euo pipefail

PROJECT="lv-playground-genai"
DATASET="proton_crm"
SA_NAME="proton-powerbi-reader"
SA_EMAIL="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
MEMBER="serviceAccount:${SA_EMAIL}"
VIEWER_ROLE="roles/bigquery.dataViewer"
JOBUSER_ROLE="roles/bigquery.jobUser"
# BigQuery dataset ACLs use the legacy role name for dataViewer.
ACL_ROLE="READER"

MODE="dry-run"
KEY_OUT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) MODE="dry-run" ;;
    --apply)   MODE="apply" ;;
    --revoke)  MODE="revoke" ;;
    --key-out) shift; KEY_OUT="${1:-}" ;;
    --key-out=*) KEY_OUT="${1#--key-out=}" ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 0 ;;
    *) echo "unknown argument: $1 (use --dry-run | --apply | --revoke, --key-out <path>)" >&2; exit 2 ;;
  esac
  shift
done

DRY=0
[ "$MODE" = "dry-run" ] && DRY=1

# Print a command, and run it unless this is a dry run.
run() {
  echo "+ $*"
  [ "$DRY" -eq 1 ] || "$@"
}

# ---- dataset ACL edit (read-modify-write; bq has no one-line dataset binding) ----
# $1 = add | remove. Idempotent: adding a present entry or removing an absent one
# changes nothing.
dataset_acl() {
  local action="$1" tmp
  echo "+ bq show --format=prettyjson ${PROJECT}:${DATASET}   # read current access list"
  echo "+ (${action} access entry ${ACL_ROLE} for userByEmail ${SA_EMAIL})"
  echo "+ bq update --source <edited json> ${PROJECT}:${DATASET}"
  [ "$DRY" -eq 1 ] && return 0
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' RETURN
  bq show --format=prettyjson "${PROJECT}:${DATASET}" > "$tmp/ds.json"
  python3 - "$tmp/ds.json" "$action" "$ACL_ROLE" "$SA_EMAIL" <<'PY'
import json, sys
path, action, role, email = sys.argv[1:5]
ds = json.load(open(path))
access = ds.get("access", [])
def is_ours(e):
    return e.get("role") == role and e.get("userByEmail", "").lower() == email.lower()
if action == "add" and not any(is_ours(e) for e in access):
    access.append({"role": role, "userByEmail": email})
elif action == "remove":
    access = [e for e in access if not is_ours(e)]
ds["access"] = access
json.dump({"access": access}, open(path, "w"))
PY
  bq update --source "$tmp/ds.json" "${PROJECT}:${DATASET}"
}

# ---- revoke ----
if [ "$MODE" = "revoke" ]; then
  echo "About to REMOVE read access for ${SA_EMAIL}. Commands:"
  echo "+ gcloud projects remove-iam-policy-binding ${PROJECT} --member=${MEMBER} --role=${JOBUSER_ROLE}"
  echo "+ (remove ${ACL_ROLE} entry for ${SA_EMAIL} from dataset ${PROJECT}:${DATASET} via bq show / bq update)"
  echo "+ for each user-managed key of the SA: gcloud iam service-accounts keys delete <key id> --iam-account=${SA_EMAIL}"
  echo "+ gcloud iam service-accounts delete ${SA_EMAIL}"
  echo
  printf 'Type the service account name (%s) to proceed: ' "$SA_NAME"
  read -r answer
  [ "$answer" = "$SA_NAME" ] || { echo "not confirmed; nothing changed"; exit 1; }
  DRY=0
  # Each step tolerates "already gone" so a half-finished revoke can be re-run.
  rerr="$(mktemp)"
  if gcloud projects remove-iam-policy-binding "$PROJECT" --member="$MEMBER" --role="$JOBUSER_ROLE" --condition=None >/dev/null 2>"$rerr"; then
    echo "removed ${JOBUSER_ROLE}"
  elif grep -qiE 'not found|does not exist|not.*in the policy' "$rerr"; then
    echo "note: ${JOBUSER_ROLE} binding was already absent"
  else
    echo "ERROR removing ${JOBUSER_ROLE} binding:" >&2; cat "$rerr" >&2; rm -f "$rerr"; exit 1
  fi
  rm -f "$rerr"
  dataset_acl remove
  keys="$(gcloud iam service-accounts keys list --iam-account="$SA_EMAIL" --managed-by=user --format='value(name)' 2>/dev/null || true)"
  for k in $keys; do
    gcloud iam service-accounts keys delete "$k" --iam-account="$SA_EMAIL" --quiet \
      && echo "deleted key ${k##*/}"
  done
  if ! gcloud iam service-accounts describe "$SA_EMAIL" >/dev/null 2>&1; then
    echo "note: service account already gone"
  else
    gcloud iam service-accounts delete "$SA_EMAIL" --quiet && echo "deleted ${SA_EMAIL}"
  fi
  echo "Revoked. Also delete any copy of the key file held by Proton."
  exit 0
fi

# ---- dry-run / apply ----
[ -n "$KEY_OUT" ] || { echo "--key-out <path> is required (where to write the key file)" >&2; exit 2; }
case "$KEY_OUT" in "~"*) KEY_OUT="$HOME${KEY_OUT#\~}" ;; esac
KEY_DIR="$(cd "$(dirname "$KEY_OUT")" 2>/dev/null && pwd -P)" \
  || { echo "directory for --key-out does not exist: $(dirname "$KEY_OUT")" >&2; exit 2; }
KEY_OUT="${KEY_DIR}/$(basename "$KEY_OUT")"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
if REPO_ROOT="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null)"; then
  case "$KEY_OUT/" in
    "$REPO_ROOT"/*) echo "refusing: --key-out is inside the git repo ($REPO_ROOT). Use a path outside it." >&2; exit 2 ;;
  esac
fi
if [ -L "$KEY_OUT" ] || [ -e "$KEY_OUT" ]; then
  echo "refusing: $KEY_OUT already exists or is a symlink (also if dangling). Pick a plain new path (keys are never overwritten)." >&2
  exit 2
fi

echo "Mode: ${MODE}   service account: ${SA_EMAIL}"
if [ "$DRY" -eq 0 ] && gcloud iam service-accounts describe "$SA_EMAIL" >/dev/null 2>&1; then
  echo "service account already exists; leaving it"
else
  run gcloud iam service-accounts create "$SA_NAME" --project="$PROJECT" \
    --display-name="Proton Power BI reader (read-only)"
fi
run gcloud projects add-iam-policy-binding "$PROJECT" --member="$MEMBER" --role="$JOBUSER_ROLE" --condition=None
dataset_acl add

echo "+ (umask 077) gcloud iam service-accounts keys create <key-out> --iam-account=${SA_EMAIL}   # key-out: ${KEY_OUT}"
if [ "$DRY" -eq 1 ]; then
  echo
  echo "Dry run: nothing was run and no key was written. Re-run with --apply to do it."
  exit 0
fi

( umask 077; : > "$KEY_OUT" )
chmod 600 "$KEY_OUT"
errfile="$(mktemp)"
trap 'rm -f "$errfile"' EXIT
if ! ( umask 077; gcloud iam service-accounts keys create "$KEY_OUT" --iam-account="$SA_EMAIL" 2>"$errfile" ); then
  rm -f "$KEY_OUT"
  if grep -qiE 'disableServiceAccountKeyCreation|constraints/iam' "$errfile"; then
    cat <<MSG

Your organisation policy forbids service-account keys
(iam.disableServiceAccountKeyCreation). The identity and both grants above ARE in place.
Alternative: have Power BI's BigQuery connector sign in through a Proton-owned
Google identity (a shared Proton mailbox or Cloud Identity user, not a person's
own login) and grant that identity the same two roles:
  ${VIEWER_ROLE} on ${PROJECT}:${DATASET}, and ${JOBUSER_ROLE} on ${PROJECT}.
See "Sign-in without a key file" under "Proton go-live" in
backend/apps/backend/src/chatbot/features/metrics/docs/power-bi-runbook.md.
MSG
    exit 3
  fi
  echo "key creation failed:" >&2
  cat "$errfile" >&2
  exit 1
fi
chmod 600 "$KEY_OUT"

KEY_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("private_key_id","?"))' "$KEY_OUT" 2>/dev/null || echo "?")"
echo
echo "Key file : $KEY_OUT   (mode 600)"
echo "Key id   : $KEY_ID"
echo
echo "Next: hand that file to Proton through their secret channel (never email or chat),"
echo "then delete your local copy:  rm -P \"$KEY_OUT\""
echo "REMINDER: this identity can read EVERY table in ${DATASET}, including raw conversation text with customer personal data. Treat the key as PII-sensitive; rotate at least every 90 days."
echo "Check: bq --project_id=${PROJECT} ls ${PROJECT}:${DATASET} works as the SA; any other dataset must be denied."
