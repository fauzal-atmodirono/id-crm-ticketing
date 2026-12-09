# Fix plan FIX-76 to FIX-84 (10 Dec re-test findings)

Started 10 Dec 01:40 MYT, run unattended overnight at Yuda's request.
The PRONET showcase is the same day at 10:00 MYT, which shapes the deploy rule below.

## Work split

Each fix group is built test-first in its own worktree off dev-yuda `06d44f84`. Each is reviewed, then merged into dev-yuda and pushed.

| Group | Items | Where |
|---|---|---|
| Phone | FIX-77 ACW leaves agent on Busy (On Call); FIX-78 `[Call ended]` on the first agent's case during a transfer | backend `features/routing/acw.py`, `features/chat/phone/*` |
| Reports + recordings | FIX-79 weekly xlsx 500; FIX-80 legacy recordings 404 | backend `features/metrics/weekly_report.py`, `features/chat/phone/recording_*` |
| Access | FIX-83 role delete/rename; FIX-84 Cases page gate + `/authz/roles` gate | backend authz router; fork patch 0108 |
| Taxonomy | FIX-76 taxonomy never reaches the Case Category dropdown | backend taxonomy sync and/or fork patch 0109 |
| Macro | FIX-81 macro private-note step sent through SendReplyJob | fork patch 0110 or config |
| BigQuery | FIX-82 missing `faq_feedback` table / `v_quality` view | GCP, additive |

## Deploy rule for 10 Dec

- **Before the showcase:** deploy only fixes that are isolated from the demo run of show. The candidates are backend-only changes with a rollback: the xlsx export, legacy recordings, role delete/rename, and the additive BigQuery objects.
- **Hold until after the showcase:** anything touching the phone, presence, taxonomy cascade, RBAC gating or the Chatwoot image. These are ready to deploy, with scripts.
- **Every deploy:** a patch on the running image, plus a backup and a `--rollback`, as in `scripts/ops/proton_deploy_*_2026-12-09.sh`.

## Result (10 Dec, about 03:00 MYT)

| Item | Outcome | On proton |
|---|---|---|
| FIX-76 taxonomy | Sync rewritten to the format the cascade reads (acab29f3); fork patch 0109 keeps retired values visible (8043d7db). | Backend code live, flag off. Prod preview: only drops the duplicate "Charging: Public Charging: Others". |
| FIX-77 ACW | The timeout looks past presence-poll events and restores the pre-call status (a746e863, 0330fa8e). The 9 Dec call was devotech transferring to Yuda. | **Not deployed** (softphone path). |
| FIX-78 [Call ended] | Written when the caller's leg ends; the handoff gets its own note; transfers are noted (574ed77c). | **Not deployed**, same reason. |
| FIX-79 xlsx | Datetimes written as local time without a timezone (a6997793). This also unblocks the weekly email. | Live; the real 7-13 Dec xlsx renders. |
| FIX-80 recordings | Archive notes with no author accepted, with the same object proof (46371845). | Live; conv 137/1227 and 214/1739 resolve. |
| FIX-81 macro | Test bug, not a product bug (35c928c6, ef00425f). | Nothing to deploy. |
| FIX-82 BigQuery | Created on every sync (ca3752c4). | Tables and views created; live. |
| FIX-83 roles | Rename/delete API (0700aadc); UI in patch 0108 (47f44f3f). | API live; UI needs the image. |
| FIX-84 access | `/authz/roles` needs `roles.manage` (0700aadc); Cases gated on `cases.view` in 0108. | API part live; Cases needs the image. |
| FIX-85 (new) log leak | httpcore headers (tokens, cookies) were in the backend log (539ee8fe). | Live; 0 header lines since. |

Deployed as two backend image layers, each with a rollback:
- `NAME=retest-batch1` (FIX-79/80/82 + logging)
- `NAME=retest-batch2` (FIX-83/84 API + FIX-76 sync code)

Rollback for either: `sudo NAME=<name> bash /tmp/proton_deploy_backend_patch.sh --rollback`. Backups are under `/backups/predeploy-backend-<name>`. Roll back in reverse order (batch2 before batch1): each `pre-` image is the image that was running just before that batch, so rolling back batch1 alone also drops batch2.

Still to do:
1. **Before the session:** Yuda picks Available in the status menu. He is stuck on Busy (On Call), which is FIX-77, and the fix is not deployed yet.
2. **After the session, phone fixes:** copy `scripts/ops/patches/backend-retest-phone.patch` to `/tmp/backend-retest-phone.patch` on the VM, then `sudo NAME=retest-phone bash /tmp/proton_deploy_backend_patch.sh --dry-run` and `--apply`. Then rehearse one hold, transfer and hang-up.
3. **Chatwoot image with 0108 + 0109:** Cloud Build (`gcloud builds submit deploy/chatwoot-fork/ --config deploy/chatwoot-fork/cloudbuild.yaml ...`), then pull and recreate rails + sidekiq. After that, set `TAXONOMY_CHATWOOT_SYNC_ENABLED=true` and recreate the backend.
4. **Security:** sign Yuda's account out of all sessions, to rotate the token that sat in the logs.
