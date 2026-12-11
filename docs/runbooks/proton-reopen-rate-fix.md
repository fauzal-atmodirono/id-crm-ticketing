# Proton reopen rate fix (RFP 4.60, 4.55, 4.56-5)

## What was wrong

The agent service writes `reopen_count` into a Chatwoot conversation's
`custom_attributes` (`agent/app/services/sync.py`, `record_conversation_status`).
The reporting mapper (`metrics/mapping.py`, `_chatwoot_reopen_count`) read it from
`additional_attributes`, so BigQuery always saw no count and the Complaint Reopen
Rate (by dealer, department, PIC) and the AI accuracy report read 0 %.

The mapper now reads `custom_attributes.reopen_count` first and falls back to
`additional_attributes.reopen_count`.

## Backfill

No code or manual SQL is needed. The metrics sync is NOT incremental:
`metrics/sync.py::run_sync` re-fetches every conversation from Chatwoot, re-maps it
and `WRITE_TRUNCATE`-loads the whole `conversations` table. So after the backend is
redeployed, the next scheduled sync (or a manual run of the same sync job) restores
past reopen counts. There is no separate "full re-sync" switch because every run is
a full one.

Note: only conversations reopened after the agent service started recording
(`custom_attributes.reopen_count`) carry a count; others stay NULL (not 0).

## Deploy

Hunk kit: `scripts/ops/patches/backend-reopen-rate.patch` (one file, `mapping.py`).
Apply as a patch hunk to `/opt/platform`, never copy the whole file, then recreate
the backend service.
