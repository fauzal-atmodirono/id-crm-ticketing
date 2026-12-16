# E2E tracker proof run (proton)

How the UAT tracker sheet was brought from "Partial" rows to Pass with proof
on 10 Dec 2026, and how to repeat it.

- **Tracker:** https://docs.google.com/spreadsheets/d/1mqZphjnBxU4BYUCwc0Nu-Lf0yYbqGEV590Oo_76uqDU
- **Suite:** `e2e/`. See `e2e/README.md` for the flags and the production-safety rules.

## Last result: 10 Dec 2026, rc27

The tracker was updated on 155 rows:

| Result | Rows |
| --- | --- |
| Pass | 103 |
| Needs manual | 77 |
| Blocked | 6 |
| Fail | 6 |

After the write, VOICE-004 and PLAT-008 were read back from the sheet. Both
showed the new result and evidence, with the run label
"10 Dec 2026 (Playwright, rc27)". The suite changes are in commit `10a5c512`
on dev-yuda.

Failures still open at that point. These are product gaps, not test bugs:

| Row | Problem |
| --- | --- |
| REP-012 | The weekly Excel export returns 500 (timezone-aware datetimes). |
| VOICE-005 | Recordings from 20 Aug–9 Nov have no note author, so they can't be played. |
| SET-011 | The macro's private-note step doesn't create a private note. |
| SET-005 | SMTP is off on the E.Mas Centre email inbox. |
| CONV-013 | The FAQ strip threshold is 0.65, but the best match scores 0.56. |
| TAX-002 | A new taxonomy node never reaches the agents' Case Category dropdown: the taxonomy sync is kept off. |

Rows that are Blocked or Needs manual by design:

| Row | Reason |
| --- | --- |
| ROLE-001 | The backend has no role delete. |
| ESC-011 | The ladder only scans `SLA_INBOX_IDS` (3,5). |
| ESC-013 | The on-duty check is on, but it only widens the PIC email of a real escalation; no dry run can show it. |
| SET-001 | The run doesn't touch language or auto-resolve. |

## Before you start

- **Two browser profiles, both signed in by you.** The suite never types a
  password.
  - **Main profile** `~/.cache/proton-e2e-profile`: your admin login.
  - **Agent profile** `~/.cache/proton-e2e-softphone-profile`: a **true
    agent** login (devotech, agent role, not a superadmin).
- **Test console.** Sign in to the test console in the browser when it asks
  (basic auth).
- **Timing.** Run it at a quiet hour. Ask Proton staff to stay Offline: the
  live-call steps ring every Available agent who has a softphone open.
- **Escalation ladder.** Must still be in **dry run**. The ladder test refuses
  to run otherwise.
- **Who runs it.** Runs that write to prod are started by a person. Type the
  commands below with `!` in Claude Code, or run them in a terminal.

All commands run from `e2e/`.

## 1. Live calls (read the result JSON and screenshots)

Use a recorded caller voice as the microphone: a WAV of someone asking for a
human agent.

```bash
# VOICE-003 / VOICE-006: console caller -> AI handoff -> agent softphone
E2E_PROFILE_DIR=~/.cache/proton-e2e-softphone-profile \
  node --experimental-strip-types scripts/softphone-call.ts <caller.wav> '^Ahmad'

# VOICE-004: mute, hold/resume, transfer between two agents
E2E_AGENT_PROFILE=~/.cache/proton-e2e-softphone-profile \
  node --experimental-strip-types scripts/hold-transfer-call.ts <caller.wav>
```

- **Results:** `results/softphone/` and `results/hold-transfer/`, each with
  `result.json` and screenshots.
- **Availability.** Both scripts set the agents Available for the call and put
  them back afterwards. If a run is interrupted, rerun with
  `E2E_RESTORE_AVAILABILITY=offline` so both agents end Offline.
- **Your status after the call.** Check it afterwards. When after-call work
  times out, the agent who took the transfer can be left on "Busy (On Call)"
  (open bug).

## 2. What a true agent can see

```bash
E2E_PROFILE_DIR=~/.cache/proton-e2e-softphone-profile \
  node --experimental-strip-types scripts/agent-access.ts
```

This covers RBAC-003/004, AUD-004, ESC-007, RSA-004, SLA-006, WF-005,
C360-005 and ALRT-003. Results go to `results/agent-access/`.

## 3. Suite rows that change live settings (round trip)

```bash
npm run e2e -- --grep "ESC-00[234]|SET-001|AUD-001|CONV-00[89]|CONV-014|CONV-02[69]|REP-005|WF-00[23]|PLAT-005|SLA-001|KNOW-008" \
  --allow-config-roundtrip --agent-profile ~/.cache/proton-e2e-softphone-profile
```

- **How it changes things.** Each change goes to a `[TEST]` value, is proven,
  then restored and proven again.
- **Scratch inbox.** SLA-001 and KNOW-008 create a temporary
  `[TEST] … scratch inbox`, and the sweep deletes it.
- **"LEFTOVERS" banner.**
  - If it names a scratch inbox, recheck after a minute: Chatwoot deletes
    inboxes in a background job.
  - Anything else in the banner must be removed by hand.

These rows are optional. Each run of them leaves real artifacts:

```bash
# Real AI handoffs in the CRM:
# delete the "Proton AI Customer (sim-…)" contacts afterwards
npm run e2e -- --grep "AI-00[12]|CONV-033" --allow-console-handoff

# Add, then retire, a [TEST] node in the live taxonomy
npm run e2e -- --grep "TAX-00[23]" --allow-taxonomy-write

# Blocked on proton for now
npm run e2e -- --grep "ESC-01[13]" --allow-ladder-dry-run
```

Every run rewrites `results/results.json`. A dated copy of each run is kept
in `results/runs/`. Use those copies to merge several runs.

## 4. Proofs outside the suite

These rows were proven by hand and their evidence written into the report
before publishing:

- **PLAT-008.** Restore last night's dump (`/backups/<date>/` on the VM, after
  `sha256sum -c SHA256SUMS`) into scratch databases with `pg_restore`.
  Compare the counts with the backup manifest, then drop the scratch
  databases.
- **PLAT-007.** Configuration check:
  - retention and purge flags are off;
  - `AUDIT_LOG_RETENTION_DAYS=2557` (7 years);
  - cron holds only the backup and OS jobs;
  - the recording bucket has no lifecycle rule.
  See `docs/runbooks/data-retention.md`.
- **VOICE-003/004/006 and the agent-access rows.** Take the evidence from the
  `result.json` files of steps 1–2.

Put these rows' result and evidence in the dated overrides file
(`e2e/data/overrides/<date>.json`). The merge in step 5 applies them.

## 5. Merge, then publish (dry run first, then write)

Combine the base run, the later reruns and the hand-proven evidence into one
report:

```bash
node --experimental-strip-types scripts/merge-results.ts --out results/merged.json \
  --overrides data/overrides/2026-12-10.json \
  <base full-run report> results/runs/results-<later run>.json [...]
```

How the merge works:

- **Base report.** The first report is the base. Use a full run, so every row
  is present.
- **Later reports.** Each later report replaces the rows it contains, and the
  latest one wins.
- **Overrides.** The overrides file is applied last and wins over every
  report. `data/overrides/2026-12-10.json` holds tonight's 38 hand-proven
  rows: live calls, agent login, backup restore, configuration checks and
  product findings.
  - Copy it to a new dated file for the next proof run.
  - Remove any row the suite has since proven by itself.
- **Checked on 10 Dec.** Merging the 9 Dec full run, the final run
  (`results/runs/results-2026-12-09T17-14-31.json`) and this overrides file
  rebuilds the published result on every row except CONV-002. CONV-002's
  10 Dec rerun was made before the runner kept copies of each run.

Then publish:

```bash
npm run publish -- --report results/merged.json --label rc27            # dry run: prints every cell
npm run publish -- --report results/merged.json --label rc27 --write    # writes K:M
```

- **Existing values are kept.** A row reported as "Needs manual" or "Retest"
  keeps the value the sheet already has, so a later suite run doesn't wipe a
  Pass proven by hand.
- **Read back.** After `--write`, read back a couple of rows (for example
  VOICE-004 and PLAT-008) in the sheet and check their K:M cells.

## 6. Clean up

- **[TEST] contacts.** None should be left. On the VM:

  ```sql
  select count(*) from contacts where account_id=1 and name like '[TEST]%';
  ```

  The suite sweeps its own records.
- **Test-console handoffs.** Delete the "Proton AI Customer (sim-…)" contacts
  created by the AI rows.
- **Availability.** Check that the test agent and you are back to the status
  you want before anyone uses the CRM.
