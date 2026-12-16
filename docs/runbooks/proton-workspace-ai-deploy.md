# Proton workspace AI (Dec 2026): deploy, flags, rollback

Phase 4 of `docs/superpowers/plans/2026-12-10-pronet-feedback-roadmap.md` (search, sidebar AI,
knowledge), built on branch `workspace-ai`, reviewed and fixed on `dec-integration`. Every new
behaviour is behind a setting that defaults to today's behaviour, except the fork pages (§2).

| Item | Where | Switch |
|---|---|---|
| Customer 360 name search + pick list | backend + fork 0116 | `CUSTOMER360_NAME_SEARCH_ENABLED` |
| AI customer summary + latest 5 cases | backend + fork 0117 | `CONTACT_SUMMARY_ENABLED` |
| FAQ suggestions while typing | backend + fork 0118 | `FAQ_TYPING_SUGGESTIONS_ENABLED` + `faq_typing_suggestions` in Custom features |
| FAQ expiry, KB active / SOP type / expiry | backend + fork 0119 | image (needs the §1 columns) |

## 1. Knowledge Postgres: run the SQL first

Proton has `KNOWLEDGE_PG_ENABLED=true`. The new backend reads three new `kb_documents` columns
on every KB query. The backend now adds them itself at boot (`init_kb_db`, 5 s lock timeout,
fail-open), but the controlled path is to run the script yourself first, on proton's pgvector:

```
psql "$KNOWLEDGE_DATABASE_URL" -f scripts/ops/kb_alter_2026-12.sql
psql "$KNOWLEDGE_DATABASE_URL" -c '\d kb_documents'     # expect active, valid_until, doc_type
```

It is idempotent and old code keeps working after it, so it is safe to run early. If the boot
upgrade fails (lock timeout) the log shows `kb_schema_upgrade_failed` and the KB is degraded
(searches return nothing) until the script is run; boot is not aborted.

## 2. Code

Backend hunks only, never whole files (VM source lags dev-yuda). After Phase 1 (Escalate dialog)
and Phase 3 (quick wins) are live, make the patch against what proton runs then (`<proton base>`):
on a scratch branch off the Phase 1/3 head, `git merge workspace-ai`, then apply the fixes from
`dec-integration` that touch Phase 4 files. From the repo root (`rtk proxy git diff` if rtk is
installed):

```
git diff <proton base> <phase4 head> -- backend/apps/backend/src \
  ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > backend-workspace-ai.patch
```

Copy it and `scripts/ops/proton_deploy_backend_patch.sh` to the VM `/tmp`, then:

```
sudo NAME=workspace-ai bash /tmp/proton_deploy_backend_patch.sh --dry-run   # always first
sudo NAME=workspace-ai bash /tmp/proton_deploy_backend_patch.sh --apply
sudo NAME=workspace-ai bash /tmp/proton_deploy_backend_patch.sh --verify
sudo NAME=workspace-ai bash /tmp/proton_deploy_backend_patch.sh --recreate   # after any proton.env edit
```

`--dry-run` failing means the base is wrong: regenerate, do not force. Phase 4 has no agent hunks.

Fork patches 0116 to 0119 and 0130 ship in the Chatwoot image (Cloud Build; the rc number is Yuda's
decision). Deploy the backend and the image together: 0117 and 0118 call endpoints that only the
new backend has, and 0119 sends fields the old backend ignores.

## 3. Flags (all default off; env lines handed to Yuda, in `tenants/proton.env`)

```
CUSTOMER360_NAME_SEARCH_ENABLED=true   # names in the Customer 360 box; several matches show a pick list
CONTACT_SUMMARY_ENABLED=true           # GET /assist/contact-summary: AI recap + latest cases card
FAQ_TYPING_SUGGESTIONS_ENABLED=true    # lets the typing-suggestion feature exist at all
```

- `FAQ_TYPING_SUGGESTIONS_ENABLED` is only the kill switch. The strip also needs the
  `faq_typing_suggestions` toggle on the Custom features page (superadmin). Flag off means the
  feature is never offered, even if toggled on. Each typing pause costs one embedding call and one
  Vertex search; watch usage after enabling.
- The `FAQ_SUGGESTION_POPUP_ENABLED` / `faq_suggestion_popup` switch is unchanged and no longer
  controls typing suggestions.
- FAQ expiry and the KB active / SOP / expiry fields have no flag: they ship with the image and
  the SQL in §1.
- Use `--recreate` of the script above after the edit, not a plain `compose up`.

## 4. Conditions before switching on

- **Customer 360 for agents.** Grant `customer360.view` to agent roles only after
  `PII_MASKING_ENABLED` is on for that role (without `pii.view` phones and plates are masked,
  including the pick-list `choices`). Name search widens what an agent can find.
- **Contact summary.** The backend reads the contact's conversations with its admin token, so only
  the backend data scope narrows them, not Chatwoot inbox membership or custom-role rules. A role
  with no scope row is unrestricted. Turn `CONTACT_SUMMARY_ENABLED` on only once proton's data
  scopes mirror inbox membership, or accept that the summary is limited by data scope only. The
  current conversation and every earlier one are scope-checked; out of scope reads as "No earlier cases".

## 5. Known limits

- Cases From-To date range (fork patch 0130) is fetched server-side from Chatwoot's
  `POST /conversations/filter` on `created_at`, so it reaches cases older than the loaded pages
  (same 1,000-case cap and truncation banner). Clearing the range restores the normal list. The
  search box matches case #, plate, contact name and phone (spaces, dashes and the +60 / 60 / 0
  prefix ignored) over the loaded cases only; it is not a server-side name or phone search.
- A summary that the model fails to produce reads "Summary unavailable", is not cached, and is
  retried on the next open (20 s model budget).
- The pick list shows at most Chatwoot's first search page (15); `choices_truncated` is set when
  it is full and the UI says to refine the search.

## 6. Rollback

- Flags: set the line back to `false` in `proton.env` and `--recreate`. Each is independent:
  `CUSTOMER360_NAME_SEARCH_ENABLED=false` restores exact-phone/plate search only;
  `CONTACT_SUMMARY_ENABLED=false` makes the endpoint 404 and the card hide;
  `FAQ_TYPING_SUGGESTIONS_ENABLED=false` removes the feature from the SPA's list.
- Backend code: `sudo NAME=workspace-ai bash /tmp/proton_deploy_backend_patch.sh --rollback`
  (before Phase 3 and Phase 1 in reverse order of deploys). The three added columns stay and are
  harmless to the old code.
- Fork patches: put the previous Chatwoot image tag back (`compose ... pull`, then
  `up -d --force-recreate chatwoot-rails chatwoot-sidekiq`).
