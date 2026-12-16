# Proton CRM end-to-end suite (Playwright)

A headed Playwright run against the live Proton CRM (Chatwoot fork plus the
FastAPI backend and the Vue test console). There is one spec per module tab of
the tracker sheet, and one test per sheet row, titled `<ID> <Test>`. The
results can be written back to the sheet's `Auto result / Auto evidence / Auto
run at` columns (K:M).

## Run it

```bash
cd e2e
npm install          # @playwright/test 1.56.1 uses Chromium build 1194, already in ~/Library/Caches/ms-playwright
npm run e2e          # every module, headed
npm run e2e -- --grep CONV        # one module: a bare prefix becomes the row-ID regex \bCONV-(\d|X\d)
npm run e2e -- --grep "CONV-01[0-9]"   # any other pattern is passed to Playwright as is
```

**You sign in. The suite never does.** It never types or stores a password,
a TOTP code or a basic-auth credential:

1. A Chromium window opens on `https://proton.crm.34-50-103-151.nip.io/app/login`
   and the terminal prints `Waiting for you to log in…`. Sign in, including
   2FA if asked. The suite waits up to 15 minutes.
2. It then opens the test console at `/apps/test-console/`. Get past the
   browser's sign-in prompt there (it waits up to 10 minutes).
3. Leave the window alone. All tests run in that same signed-in browser.

The browser profile lives at `~/.cache/proton-e2e-profile`, outside the repo,
so the CRM session usually carries over to the next run. Basic auth does not
carry over, because the browser only keeps it in memory. Chatwoot signs you out
after 15 idle minutes. Tests navigate all the time, and each test also
refreshes the shared idle stamp, so the session stays alive while the run is
going.

Full proof run (all flags, live calls, publish, clean-up, last result): see
`docs/runbooks/e2e-tracker-proof-run.md`.

Optional flags, off by default:

| Flag | Effect |
| --- | --- |
| `--allow-demo-reset` | VOICE-X05 presses **Reset** and then **Seed** on the test console's Demo tab. Both rewrite the `[DEMO]` contacts. |
| `--allow-taxonomy-write` | Runs TAX-002 and TAX-003 instead of marking them manual. They add a `[TEST]` node to the live taxonomy and retire it again. |
| `--allow-console-handoff` | Runs AI-001, AI-002 and CONV-033 instead of marking them manual. Their test-console Chat turns are built to hand off, and the backend may open a **real** human handoff that is routed to live agents and can notify PICs. The run can neither tag nor sweep it. |
| `--allow-config-roundtrip` | ESC-002/003/004, SLA-001, KNOW-008, SET-001 and AUD-001 change a live setting to a `[TEST]` value, prove it (API read-back and the page after a reload), then put the original back in a `finally` and prove that too. SLA-001 and KNOW-008 use an orphan inbox id, or else a temporary `[TEST] … scratch inbox` (API channel, no agents) that the sweep deletes. AUD-001 gives the test agent one extra backend role and removes it. A failed restore fails the test, prints a banner and saves the original to `results/restore-<run>-<what>.json`. |
| `--allow-ladder-dry-run` | ESC-011 tries a back-dated `[TEST]` dealer case on the escalation ladder; it refuses unless the ladder is in dry run and always resolves and strips the case. On proton it reports Blocked: the ladder only scans `SLA_INBOX_IDS`. |
| `--allow-escalation-send` | ESC-X01 (`specs/escalate-dialog.spec.ts`) sends one Escalate-dialog round on a `[TEST]` case: it **emails** the test dealer (`dealer_testing`) and one department PIC. It refuses (Blocked) unless every address both route to is the Devoteam test mailbox, and it fails when you are signed in as a Proton staff account. Without the flag it opens the dialog, picks, and cancels. RM-X05 (`specs/reply-modes.spec.ts`) uses the same flag: it emails one allowed test-mailbox recipient; without it nothing is sent. |
| `--agent-profile <dir>` | A second Chromium profile signed in as a **true agent** (agent role, not a superadmin). CONV-008 (mention), CONV-014 (assignment notification), WF-002/003 (the agent's status seen on the admin's Workforce dashboard) and PLAT-005 (masking without `pii.view`) then run as two people; without it they stay manual. |

Environment overrides: `E2E_BASE_URL`, `E2E_CONSOLE_URL`, `E2E_PROFILE_DIR`,
`E2E_CDP_PORT` (default 9339), `E2E_CALL_CONVERSATION` (default 214).

## Results

- `results/html/`: the HTML report (`npx playwright show-report results/html`).
- `results/results.json`: the JSON report. The publisher reads this file.
- `results/runs/results-<time>.json`: a dated copy of every run's JSON
  report, so a partial re-run never loses an earlier run's evidence.
- `results/screenshots/<ID>.png`: the key screen for each row. Every row gets
  one, including rows that fail. Screenshots can show live CRM data, such as
  list pages and report tables. They stay local: `results/` is gitignored, and
  the publisher never uploads them. Share them with care.
- Every test records an `evidence` annotation, a one-line summary of what it
  checked. Evidence never names customers. Emails, phone numbers and vehicle
  plates are masked (`[email]`, `[phone]`, `[plate]`), both when the evidence
  is recorded and again in what `publish` writes.

Writing to the tracker sheet (columns K:M):

```bash
npm run publish                    # dry run: prints every row it would write
npm run publish -- --write         # writes via `gws sheets spreadsheets values batchUpdate`
npm run publish -- --label rc21    # Auto run at = "DD Mon YYYY (Playwright, rc21)"
```

| Playwright outcome | Auto result |
| --- | --- |
| passed | Pass |
| skipped `Needs manual: …` | Needs manual |
| skipped `Blocked: …` | Blocked |
| failed / timed out | Fail (first line of the error) |
| interrupted / not run | (not written) |

The publisher finds each row by its ID in the live column A, never by row
position. Extra tests (`VOICE-X..`) have no sheet row, so they are only
printed.

## How rows are handled

- **Automated**: the test drives the UI against the row's Definition of Done.
  It uses in-browser API calls, made with your own session, for setup and
  cross-checks.
- **Partly automated**: the automatable part runs and must pass. The rest (a
  handset, a mailbox, a second login, an hours-long wait) is reported as
  `Needs manual: <why>. Automated part OK: <evidence>`. These rows are never
  reported as Pass.
- **Manual**: rows that genuinely need something the suite cannot do. They are
  declared with `manual('<why>')` and reported as Needs manual, not Fail.
- **Blocked**: a precondition outside the suite's control is missing. For
  example, there is no Messenger or Instagram inbox (CONV-027), the DMS is not
  connected (C360-006), or outbound Tamil is switched off (AI-006).

A row in the sheet that has no handler fails with "No automation or manual
reason written", so a new row is never skipped silently. After rows change in
the sheet, run `npm run sync-tracker` to refresh `data/tracker.json`.

New features without a row of their own run as extra tests:

| ID | What it checks |
| --- | --- |
| VOICE-005 | The in-note call player on conversation 214. Checks that "▶ Play recording" is shown, that no `gs://` text appears in the bubble or the list, that the audio gets a `src` and `currentTime` advances, and that the transcript opens. |
| VOICE-X01 | The sidebar call-recording player plays. |
| VOICE-X02 / X03 | Test console Chat tab: talking as Ahmad, the reply mentions "Ahmad". Talking as Anonymous, it does not. |
| VOICE-X04 | Test console Phone tab: the "Call as" persona list. It never presses Call. |
| VOICE-X05 | Test console Demo tab: the seed status of each persona. This is read-only unless `--allow-demo-reset` is passed. |
| ESC-X01 | The conversation header's Escalate dialog (`specs/escalate-dialog.spec.ts`, needs the escalate-dialog deploy): on a `[TEST]` API-inbox case it picks a department and `dealer_testing` and cancels; with `--allow-escalation-send` it sends, then checks the alert, the private note, the "Escalated" button, the notified record and labels, and that reopening lists both under "Already notified" with nothing to send. |
| RM-X01..X05 | Phase 2 Reply modes (`specs/reply-modes.spec.ts`, needs the reply-modes deploy; Blocked while `TEAM_REPLY_ENABLED` is off or the Caddy route is missing): the composer's "Reply to dealer & team" toggle, a picker that never offers the customer's address, 422 for a non-allowed recipient, the forward route answering 404 on the CRM host, and (with `--allow-escalation-send`) a purple `team_message` note with no customer-visible message. Uses its own `[TEST]` case, or `E2E_REPLY_MODES_CONV=<id>` for an existing `[TEST]` one. |

## Production safety (live tenant)

- The suite is read-mostly. Everything it creates is named
  `[TEST] E2E <run id>`, or has a key or slug containing the run id.
  Conversations are created only on the **API inbox (1)** and carry the
  `audit_test` label.
- The run id is at least 8 lowercase letters or digits. It is generated by
  default, and an `E2E_RUN_ID` override that is shorter is refused.
- Each test deletes what it created. A sweep then deletes anything still
  carrying the run id when each worker ends and again in global teardown. It
  only matches the full run-scoped forms: a name starting with
  `[TEST] E2E <run id>`, or a key, slug, short code or email starting with
  `e2e<run id>`.
- After sweeping, the suite queries again and prints a `LEFTOVERS` banner
  listing anything run-created that is still there, and where to find it. It
  prints the same banner, with search hints, if teardown cannot reach the CRM
  (for example, because the session expired).
- Tests only open the run's own `[TEST]` conversations or the `[DEMO]` persona
  contacts, never a real customer's conversation. Before any Send or Add Note,
  the suite checks that the conversation is on the API inbox and was created
  by this run. If not, it skips the row.
- `[TEST]` knowledge content (FAQs, bulk FAQs, documents, scenarios, tools) is
  a meaningless `E2E-ZZ-<run id>` marker, so it can never answer a real
  customer.
- `@mention` (CONV-008) targets only the test agent of `--agent-profile`
  (without it the row stays manual).
- The Help Center portal and its article have to be public for HELP-001..003
  to check the public pages. The portal is deleted at the end of HELP-003 and
  again by the sweep.
- The suite never sends WhatsApp or email, except ESC-X01 with
  `--allow-escalation-send` (test mailbox only, see the flag table). Without `--allow-config-roundtrip`
  it never changes escalation routing, SLA policies, roles, account or inbox
  settings; with it, only the round trips in the flag table, each restored and
  re-checked. It never changes ladder `dry_run`, AI modes, lifecycle messages,
  account alert defaults or any feature flag.
  The only FAQs it uploads are `[TEST]` ones, and it deletes them.
- Two writes affect you personally:
  - With `--agent-profile`, WF-002 and WF-003 change the **test agent's**
    status instead (two Busy-type statuses, never Available, so its softphone
    never rings) and put its availability back in a `finally`. Without it:
  - WF-002 and WF-003 set your **own** status to Busy, then Break, so no
    conversation is routed to you. Before changing anything, they check that
    your current status can be set back from My status; if it cannot, they
    change nothing and report Needs manual. They always restore it in a
    `finally`. If the restore fails, the test fails and the terminal prints a
    loud banner.
  - ALRT-001 changes your **own** "new message" alert and always puts it back
    in a `finally`.
- No secret is ever printed or written. API calls run inside the browser, and
  only status codes and data come back to the test.

## Layout

```
playwright.config.ts   workers=1, headed via global setup, JSON + HTML reporters
lib/global-setup.ts    launches the one persistent headed Chromium and waits for your logins
lib/fixtures.ts        connects each worker to that browser over CDP; page, api, data, evidence
lib/tracker.ts         one test per sheet row; manual(), extras
lib/api.ts             in-browser Chatwoot and Proton-backend calls with your session
lib/data.ts            [TEST] conversation and contact helpers and the run-id sweep
lib/ui.ts              selectors and helpers (CRM and test console)
lib/customer.ts        acting as the customer on the API inbox: incoming media, CSAT rating on the public survey page
fixtures/              tiny media the customer sends (voice.wav 1.5 s, photo.png 320x240, clip.mp4 1.5 s H.264)
lib/results.ts         report-to-sheet mapping (pure; unit-tested in unit/)
specs/*.spec.ts        one file per tracker tab
scripts/run.mjs        `npm run e2e` wrapper (own flags become env vars)
scripts/publish.ts     writes K:M (dry run by default)
scripts/sync-tracker.py  refreshes data/tracker.json from the sheet (read-only)
scripts/softphone-call.ts      live call: console caller -> AI handoff -> softphone (VOICE-003/006)
scripts/hold-transfer-call.ts  live call with mute, hold/resume and transfer between two agents (VOICE-004)
scripts/agent-access.ts        what a true agent login can see and open (RBAC-003/004 and the admin pages)
scripts/merge-results.ts       merges several run reports plus data/overrides/<date>.json into one report for publish
```

The browser is launched in global setup, not in a worker. Playwright discards a
worker after every failing test, and a browser owned by a worker would close
with it and take the basic-auth sign-in with it. Workers connect to the shared
browser over CDP (`127.0.0.1:9339`) instead, so a failure costs nothing. Do not
run two copies at the same time. Run it on a **single-user Mac**: while a run
is going, any local process can attach to that debugging port and act in the
signed-in browser.

`npm run test:unit` runs the mapping tests. `npm run e2e:list` lists every test
without opening a browser.
