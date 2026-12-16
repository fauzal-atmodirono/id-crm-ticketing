# Proton historical case import (MOM #29, Task 18)

Imports Proton's past cases (their export, action A22) as Chatwoot conversations
with the original timestamps. Tool: `deploy/scripts/import_cases/importer.py`.
Input format sent to Proton: `deploy/scripts/import_cases/format.md`.

The importer never messages a customer: it only writes to a dedicated
`Channel::Api` inbox (no outbound transport) and refuses WhatsApp, email, SMS,
Facebook, phone and any inbox with an agent bot.

## Before you start

1. **Create a dedicated inbox** in Chatwoot: Settings > Inboxes > API channel,
   named e.g. `Historical import`. Note its id. No agent bot, no CSAT survey, no
   automation rules, no auto-assignment on it.
2. **Switch these tenant env flags off** and recreate the stack (the importer
   cannot change them; it prints the same checklist on every run). Names are in
   `deploy/tenants/example.env`:
   `SLA_ENGINE_ENABLED`, `DUPLICATE_DETECTION_ENABLED` (and
   `DUPLICATE_DETECTION_AI_JUDGE_ENABLED`), `LIFECYCLE_ENABLED` (and
   `LIFECYCLE_SURVEY_ENABLED`), `LIFECYCLE_AUTO_CATEGORIZE`,
   `DEPT_SUGGESTION_ENABLED`, `ROUTING_ENABLED`, `EMAIL_ESCALATION_ENABLED`,
   `EMAIL_AUTOACK_ENABLED`, `BUSINESS_HOURS_STAMP_ENABLED`,
   `MEDIA_AGENT_NOTES_ENABLED`. Restore them after the import.
3. Have the Chatwoot API token, account id and a Postgres URL for Chatwoot's
   database in environment variables (do not paste them into a shell history
   line you share): `CHATWOOT_URL`, `CHATWOOT_API_TOKEN`, `CHATWOOT_ACCOUNT_ID`,
   and e.g. `CHATWOOT_DATABASE_URL`. Timestamps are rewritten in Postgres, so
   run from a host that can reach it (the VM, like the seeder's `backdate`).
4. Take a backup first (`deploy/scripts/backup.sh`).

## 1. Dry run (default)

```bash
python3 deploy/scripts/import_cases/importer.py cases.jsonl --inbox-id <ID>
```

Writes nothing. It lists every invalid line, checks the inbox, and prints what
it would import / skip. Fix the file with Proton until it reports 0 invalid lines
and the inbox check passes. Exit code 0 means clean.

## 2. Apply

```bash
python3 deploy/scripts/import_cases/importer.py cases.jsonl --inbox-id <ID> \
  --apply --database-url-env CHATWOOT_DATABASE_URL
```

Type the inbox id to confirm. Do a small file (5 cases) first. It stops on the
first HTTP/database error. Re-running is safe: finished cases are skipped. A case
reported `INCOMPLETE` stopped mid-way last time: delete that conversation (see
Undo) and run again.

## 3. Verify

- The run summary: `imported N` equals the valid lines in the file.
- In the CRM, open the import inbox: a few conversations show the original
  created date and message times, in order, status as in the file.
- Customer 360 for one test phone shows the imported case.
- Nothing was sent: check the inbox's conversations have no WhatsApp/email
  delivery errors, and the agent/lifecycle logs show no activity for these ids.
- Cases count in Reports reflects the historical dates (BigQuery sync picks them
  up on its next run).

## Undo

Every imported conversation carries the custom attribute `imported_case_id`
(and `import_complete`). There is deliberately no delete command in the
importer. To remove a case (or the whole import):

1. In the Cases list / conversation filter, filter on the custom attribute
   `imported_case_id` (or list the import inbox's conversations).
2. Confirm the list is exactly what you intend, then delete the conversations
   (Chatwoot UI, or `DELETE /api/v1/accounts/<id>/conversations/<display_id>`
   with an admin token, only for ids whose `custom_attributes.imported_case_id`
   is set).
3. Imported contacts are normal contacts (created only if the phone was new); delete
   them separately only if they have no other conversations.

After undoing a case, running the importer again re-imports it.
