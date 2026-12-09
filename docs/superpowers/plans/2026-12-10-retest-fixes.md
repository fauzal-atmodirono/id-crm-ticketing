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

## Result

See the bottom of this file, filled in when the run ends.
