# PRONET MOM: Complete Re-plan Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every one of the 40 points and 24 actions in the PRONET MOM (10 Dec 2026) is either working on proton the way an agent like Nazatul would see it, or is waiting on one named input from Proton or Meta with everything on our side already built.

**Architecture:** Same shape as the earlier phases: backend/agent patch layers deployed with the `scripts/ops/` kits, Chatwoot fork patches shipped in the next `v4.15.1-custom-rcNN` image (Cloud Build, `--project lv-playground-genai`), every new behaviour behind a default-off flag. What changes from the last plan is the definition of done: a task is done when an **agent login** sees the result on proton, checked by an acceptance spec, not when the code merges.

**Tech Stack:** Chatwoot v4.15.1 fork (Vue 3, vitest), FastAPI `backend/` (pytest, uv), FastAPI `agent/` (pytest), Playwright e2e (`e2e/specs/`).

**Spec:** PRONET Showcase MOM, Google Doc `1EBaP1Bk0Lss3IsxoQRURbGOON_s-Se-yBGucOj_S6z0` (text copy read 11 Dec); `docs/proposals/2026-12-11-master-child-cases.md` for #33; `docs/superpowers/plans/2026-12-10-pronet-feedback-roadmap.md` for what each earlier phase built.

## What went wrong last time (why this plan exists)

1. MOM #1 was read as "add a Mine tab". The MOM says agents should **see only** their own and unassigned cases. The control for that (the role's "Chatwoot access" = `chatwoot.conversation_unassigned_manage`) was built but never applied to proton's agent role.
2. MOM #3 / decision 1 ("Cases is the agents' main working view") was never built: sign-in still lands on Conversations.
3. #33 master and child cases was parked behind a proposal instead of built with sensible defaults.
4. Several features were deployed with their switch left off or an admin step undone, so they look missing (FAQ suggestions while typing, contest label, reply-all forwarding, case number in the email subject, WhatsApp alerts).
5. Items blocked on Proton were left unbuilt even where our side could be built ahead (case ID format, CSV import of routing contacts and of customer-to-dealer mapping, the historical-case importer).

## Status of every MOM point (11 Dec, proton rc30 + dec-all)

Legend: **Seen** = seen working on proton today · **Live, not checked** = deployed, not yet seen working by an agent · **Built, off** = deployed but switched off / admin step missing · **Not built** · **Proton** = waits on Proton's input (our side noted).

| # | Point | Status | Task |
|---|---|---|---|
| 1 | Agents see only own + unassigned | **Not applied** (role setting) / list views partly | T1, T2, T3, T4 |
| 2 | Proton case ID format | **Proton** (A19); generator not built | T15 |
| 3 | Cases is the main view; case vs conversation clear | **Not built** (landing), header link Seen | T2, T3, T5 |
| 4 | One search box plate/phone/name | Seen (Cases search) | T3 keeps it |
| 5 | Date range search | Live, not checked (time zone unverified) | T10 |
| 6 | Customer 360 data from Proton's system (DMS) | **Proton** (source unknown) | T19 (spike when named) |
| 7 | AI customer summary, last 3 conversations | Seen | T20 acceptance |
| 8 | Latest cases in sidebar | Seen | T20 |
| 9 | Contact panel open by default | Seen | T20 |
| 10 | Sound + desktop notification | Live, not checked by an agent | T20 |
| 11 | Duplicates on phone + vehicle | Live, not checked | T20 |
| 12 | Several WhatsApp numbers per department | Seen (field); sending **Built, off** (Meta) | T11 |
| 13 | WhatsApp ladder reminders | **Built, off** (Meta template) | T11 |
| 14 | WhatsApp number in one place | Seen (SLA moved into Escalation Routing) | — |
| 15 | PIC/dealer contacts typed by hand | **Proton** (A20); CSV import not built | T16 |
| 16 | Escalation email: link, case number, format | Live, not checked end to end | T9 |
| 17 | Customer image missing in escalation email | Live, not checked end to end | T9 |
| 18 | Ladder duration format | Seen (30m / 1h 30m / DD:HH:MM) | — |
| 19 | Ladder restart on reply | Answered, no build | — |
| 20 | Who decides the dealer | AI ask **Live, not checked** with Gemini; mapping **Proton** (A21) | T12, T17 |
| 21 | AI escalates simple requests | Decided: AI suggests (Seen in dialog) | — |
| 22 | AI-filled request forms | Future phase, Proton decides | — (listed in T21 report) |
| 23 | Label search + grouping | Seen | — |
| 24 | Escalate once, add people later, message to dealer | Seen (dialog) | T9 |
| 25 | Reply to customer / Reply to dealer & team | Seen; reply-all forwarding **Built, off** | T8 |
| 26 | Case number in customer emails | Body line live; subject **Built, off** | T8 |
| 27 | Email thread order / repeated history | Live, not checked | T8 |
| 28 | Seeing past cases by other agents | Seen (Previous conversations, Latest cases) | — |
| 29 | Historical cases | **Proton** (A22); importer not built | T18 |
| 30 | Transcript background noise | Live, not checked on a real call | T13 |
| 31 | Transcript translation | Live, not checked | T13 |
| 32 | X50 vs X70 answer | Live, not checked | T13 |
| 33 | Master and child cases | **Not built** (in progress on a side branch) | T6, T7 |
| 34 | Facebook replies made outside the CRM | **Not tested** (needs a connected page) | T14 |
| 35 | Contest tagging | **Built, off** (automation rule not created) | T12 |
| 36 | Outbound WhatsApp/Facebook | Answered (Meta rules), no build | — |
| 37 | FAQ/SOP status + expiry | Seen | — |
| 38 | FAQ suggestions while typing | **Built, off** (custom-feature toggle) | T12 |
| 39 | Why several Assistants | Answered | — |
| 40 | Reporting requirements | Already in the RFP (4.48-4.70, Appendix C1 monthly, C2 weekly). Weekly page Seen; **Monthly report not built**; AI reports (4.56) not visible | Phase 6 (from the reporting audit) |

## Global Constraints

- Every new behaviour ships behind a flag that defaults off; flags are env vars added to `app/config.py`/backend config **and** `deploy/tenants/example.env` (and `tests/conftest.py` when read at import).
- Fork patch numbers: 0135 (built), 0136, 0137, 0138 (master/child, side branch), 0139-0142 as assigned below. Patches apply in order on upstream v4.15.1 (`97bb8ec`).
- Chatwoot images build only in Cloud Build: `gcloud builds submit deploy/chatwoot-fork/ --project lv-playground-genai --config deploy/chatwoot-fork/cloudbuild.yaml --substitutions _REGISTRY=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images,_TAG_SUFFIX=-rcNN,_BUILD_SHA=<sha>`.
- Proton image swap: `scripts/ops/proton_deploy_chatwoot_image.sh`; the `proton.env` edit is run by Yuda. Backend/agent: patch kits + `--recreate`, never a plain `compose up` of the agent.
- No test may email or WhatsApp a real person. Departments `cs`, `engineer`, `pre_sales` route to real staff: never pick them in a test. Only `[TEST]`/`[DEMO]` cases.
- Never use the four Proton staff logins; Yuda signs in; never type passwords.
- Customer-facing copy: "Your request has been resolved under case #N." (child close message); "Handled under master case #N" (child banner).
- Nothing is pushed or merged to `main`; `dec-next` → `dev-yuda` only when Yuda asks.

## Review Focus

1. An agent opens a case from Cases that is **not** theirs (unassigned) → the conversation must still open and be selectable; the list on the left must not hide it (T5 test `opens a case outside My cases`).
2. Admin with no assigned cases signs in → Cases shows "No cases yet" with the Show menu, not an error or a blank page (T3 test `empty My cases`).
3. A master is resolved while one child is already resolved and one is snoozed → only open/pending/snoozed children are resolved, each exactly once, even if the webhook is delivered twice (T6 test `cascade is idempotent`).
4. CSV with a BOM, Windows line endings or a trailing blank row → imports the same as a clean file (T16, T17 test `csv_variants`).
5. Case ref counter under two simultaneous `conversation_created` events → two different refs, never the same (T15 test `concurrent refs are unique`).

---

## Phase 1: What an agent sees after sign-in (MOM #1, #3)

### Task 1: Apply "own + unassigned" visibility to proton's agent roles

**Files:** none (ops), plus `docs/runbooks/proton-agent-visibility.md` (create).

- [ ] **Step 1:** In Chrome as Yuda, open Roles & Permissions and record, per role, its "Chatwoot access" and member count (agent, proton_team, Supervisor, any other). Save as the runbook's "before" table.
- [ ] **Step 2:** For every role whose members are Chatwoot **agents** and are front-line agents (agent, proton_team, Supervisor excluded), set Chatwoot access to "Unassigned + own" (`chatwoot.conversation_unassigned_manage`). Never on a role with administrator members (memory: a custom role replaces `administrator`).
- [ ] **Step 3:** Supervisor role: set Chatwoot access to "All conversations" (it already is) and add its members when Yuda names them.
- [ ] **Step 4: Verify** with Yuda signed in as the test agent `devotech`: Conversations → All tab and Cases → All cases show only cases assigned to devotech or unassigned. Record counts in the runbook.
- [ ] **Step 5:** Commit the runbook. Rollback line: set the role back to its "before" value.

### Task 2: Sign-in lands on Cases (fork patch 0136, part 1)

**Files:**
- Modify: `app/javascript/v3/helpers/AuthHelper.js` (`getLoginRedirectURL`)
- Modify: `app/javascript/dashboard/routes/index.js` (the `!to.name` redirect)
- Test: `app/javascript/v3/helpers/specs/AuthHelper.spec.js`

**Interfaces:** Produces: sign-in URL `/app/accounts/:id/proton/cases` (route `proton_cases`). The sidebar's Conversations entry keeps `/dashboard`.

- [ ] **Step 1:** Change the two existing expectations in `AuthHelper.spec.js` to `'/app/accounts/7500/proton/cases'` and `'/app/accounts/7501/proton/cases'`; keep the SSO-conversation case expecting `/conversations/<id>`.
- [ ] **Step 2:** Run `npx vitest run app/javascript/v3/helpers/specs/AuthHelper.spec.js` → FAIL (still `/dashboard`).
- [ ] **Step 3:** Return `${accountPath}/proton/cases` from `getLoginRedirectURL`; in `routes/index.js` use target `'proton/cases'` when not onboarding.
- [ ] **Step 4:** Re-run → PASS.
- [ ] **Step 5:** Commit (tree in scratch, patch regenerated into `deploy/chatwoot-fork/patches/0136-cases-landing-and-my-cases.patch`).

### Task 3: Cases becomes a clean "My cases" view (fork patch 0136, part 2)

**Files:**
- Modify: `app/javascript/dashboard/views/ProtonCasesPage.vue`
- Modify: `app/javascript/dashboard/components/widgets/ProtonCasesTable.vue` (new `compact` and `showAgent` props; the Weekly Report keeps the full layout)
- Test: `app/javascript/dashboard/components/widgets/specs/ProtonCasesTable.spec.js` (create), `app/javascript/dashboard/views/specs/ProtonCasesPage.spec.js` (create)

**Interfaces:**
- Consumes: `fetchAllCases({ assigneeType, sortBy, dateFrom, dateTo, currentUserId, isStale })` from `dashboard/api/protonCases.js` (unchanged).
- Produces: `<ProtonCasesTable :cases compact :show-agent>`; page title `My cases` / `Unassigned cases` / `All cases`.

Layout decided: header row = title + count + "Show" select (My cases, Unassigned, All cases) + "Sort" select; toolbar = one search box ("Search case #, plate, phone or name"), Status select (default **Open**), "More filters (n)" button revealing Created from/to, Division, Case type, Channel, Dealer; Reset; columns = Case (#id + channel), Customer (name + plate), Concern, Escalated to, Agent (hidden on My cases), Status pill, Age (`3d`, tooltip = created date). Whole row opens the case. The page's explanatory paragraph is removed.

- [ ] **Step 1: Write failing tests**
  - `ProtonCasesPage.spec.js`: `starts on My cases for an agent` and `starts on My cases for an administrator` → `fetchAllCases` called with `assigneeType: 'me'`, heading text `My cases`; `empty My cases` → with `[]` rows shows `No cases yet.` and the Show select.
  - `ProtonCasesTable.spec.js`: `compact defaults to Open` (3 rows open/resolved/pending → 1 row rendered); `more filters are hidden until asked` (no `#proton-cases-from` until the button is clicked; button text `More filters (1)` after setting a division); `agent column follows showAgent`; `full layout unchanged` (without `compact`, the `Purchased From` header still renders).
- [ ] **Step 2:** Run both specs in the `cwbuild` tree → FAIL.
- [ ] **Step 3:** Implement as decided above (the draft in `scratchpad/edit0136.py` is a starting point, not tested).
- [ ] **Step 4:** Specs PASS; `npx eslint` clean on both files.
- [ ] **Step 5:** Commit; regenerate patch 0136.

### Task 4: Conversations open filtered to the signed-in agent (fork patch 0135, built)

**Files:** `deploy/chatwoot-fork/patches/0135-open-on-my-conversations-filter.patch` (exists, commit `91bfc6f9`).

- [ ] **Step 1:** Add the Task 1 role setting to its acceptance: with "own + unassigned", Clear filters shows Mine/Unassigned tabs and the All tab contains only own + unassigned.
- [ ] **Step 2:** No code change; ships in the same image as 0136/0137.

### Task 5: Case ↔ conversation is clear (fork patch 0137)

**Files:**
- Modify: `app/javascript/dashboard/components/widgets/conversation/ConversationHeader.vue` (header already shows "Case #n • Open" from 0115)
- Modify: `app/javascript/dashboard/components/widgets/ProtonCasesTable.vue` (row link adds `?from=cases`)
- Create: `app/javascript/dashboard/helper/caseNavigation.js` — `backToCasesLink(route): RouteLocation | null`
- Test: `app/javascript/dashboard/helper/specs/caseNavigation.spec.js`

**Interfaces:** Produces `backToCasesLink(route)` → `{ name: 'proton_cases', params: { accountId } }` when `route.query.from === 'cases'`, else `null`.

- [ ] **Step 1: Failing tests:** `returns the Cases route when opened from Cases`; `returns null otherwise`; ChatList test `opens a case outside My cases` — mounting ChatList with route `conversation_id=999` whose conversation is unassigned while the 0135 filter is on: the conversation is fetched and selected (the filter is skipped when the URL names a conversation).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Header shows "← Cases" (router-link) when `backToCasesLink` is non-null; the Resolve button label reads "Resolve case"; in ChatList's `resetAndFetchData`, skip `myConversationsFilter` when `route.params.conversation_id` is set.
- [ ] **Step 4:** PASS + eslint.
- [ ] **Step 5:** Commit; patch `0137-case-conversation-link.patch`.

**Deploy Phase 1:** image rc32 = 0001-0137 (0135, 0136, 0137); Yuda edits `proton.env`; Task 1 role change the same hour; acceptance T20 rows #1, #3, #4.

## Phase 2: Master and child cases (MOM #33)

### Task 6: Master/child backend, agent cascade and fork UI (side branch, in progress)

Built from the proposal's defaults by a background agent in its own worktree: `master_case_id` custom attribute on the child; backend `GET /cases/{id}/links`, `POST/DELETE /cases/{id}/master` (`cases.manage`, flag `MASTER_CHILD_CASES_ENABLED`); agent cascade on master resolve (note on each child; customer message "Your request has been resolved under case #N." behind `MASTER_CHILD_NOTIFY_CUSTOMER_ENABLED`); children skipped by SLA reminders and the ladder; children excluded from report counts; fork patch 0138 (Link to master action, child banner, Child cases panel, possible-duplicate suggestion); kit `scripts/ops/patches/{backend,agent}-master-child.patch` + `docs/runbooks/proton-master-child-deploy.md`.

- [ ] **Step 1:** When the agent reports, run the subagent-driven task review on its branch (spec = proposal + this task); tests must include `cascade is idempotent` (Review Focus 3), `one level only`, `cannot be own master`, `unlink after resolve is refused`.
- [ ] **Step 2:** Rebase its fork patch onto 0137 (renumber nothing; 0138 is reserved).
- [ ] **Step 3:** Merge into `dec-next`.

### Task 7: Master/child shown on Cases (fork patch 0139)

**Files:** `ProtonCasesTable.vue`, `dashboard/api/protonCases.js` (`mapConversationToCaseRow` adds `masterCaseId: number | null`), spec `ProtonCasesTable.spec.js`.

- [ ] **Step 1: Failing tests:** `child rows show "Child of #N"` under the case number; `masters show "N children"`; `My cases hides children by default` with a "Show child cases" checkbox in More filters.
- [ ] **Step 2-4:** Implement, PASS, eslint.
- [ ] **Step 5:** Commit; patch `0139-cases-master-child.patch`. **Deploy Phase 2:** backend + agent kits, image rc33, flags on in this order: `MASTER_CHILD_CASES_ENABLED=true`, then (after a `[DEMO]` master/child round trip) `MASTER_CHILD_NOTIFY_CUSTOMER_ENABLED=true`.

## Phase 3: Finish what is built but switched off or unchecked

### Task 8: Email reply modes end to end (#25, #26, #27)

- [ ] **Step 1:** Run `e2e/specs/reply-modes.spec.ts` against proton with `--allow-escalation-send` on a `[TEST]` case to the Komang/Yuda test mailboxes (never `cs`/`engineer`/`pre_sales`). Expected: dealer email has history; customer email has none; "Your case number is #n".
- [ ] **Step 2:** Gmail + Outlook threading test for `CUSTOMER_EMAIL_CASE_SUBJECT`: two replies on one case thread together in both clients → Yuda turns it on.
- [ ] **Step 3:** Dealer round trip leaving one recipient out → `TEAM_REPLY_FORWARD_ENABLED=true` forwards it to the missing one; check once, then Yuda turns it on.
- [ ] **Step 4:** Long thread (5 replies) → each new email shows only the new reply with earlier ones collapsed (#27). Record results in the tracker.

### Task 9: Escalation rehearsal with a photo (#16, #17, #24)

- [ ] **Step 1:** On a `[TEST]` WhatsApp case with a customer photo, escalate to `aftersales` + `Testing Dealer` with a message; expected: one HTML email per recipient, `[CASE-n]` subject, CRM link opens the case, photo attached, message at top.
- [ ] **Step 2:** Reopen dialog, add `apps` → only `apps` PIC emailed ("Send to 1 new").
- [ ] **Step 3:** Hand-add a `dealer_<slug>` label → only that dealer emailed. Record in the tracker.

### Task 10: Date range time zone (#5)

**Files:** `ProtonCasesTable.vue` / `protonCases.js` date filter; spec `protonCases.spec.js`.
- [ ] **Step 1: Failing test** `a case created 23:30 MYT on 10 Dec is inside From=To=10 Dec` (epoch for 2026-12-10T15:30:00Z with the browser zone Asia/Kuala_Lumpur).
- [ ] **Step 2-4:** Fix if it fails (send `created_at` bounds as MYT day bounds converted to UTC); PASS.
- [ ] **Step 5:** Commit into patch 0136 (Phase 1 ships 0136 with this fix included).

### Task 11: WhatsApp staff alerts in mock mode until Proton's Meta Business is connected (#12, #13)

Yuda, 11 Dec: the templates must live under **Proton's own Meta Business / WhatsApp Business Account**, so nothing is submitted from our Twilio. Build a mock first, so Proton can see every alert the CRM would send, on the case itself, without Meta.

Approved template text (kept for when Proton's account is connected):
- `pic_alert`: "Proton CRM: case #{{1}} ({{2}}) has been escalated to you. Dealer: {{3}}. Open the case here: {{4}} and reply to the escalation email when done."
- `ladder_reminder`: "Proton CRM reminder, stage {{1}}: case #{{2}} (dealer {{3}}) has been waiting {{4}} working hours for a reply. Open it here: {{5}} and reply to the escalation email."

**Files:** `backend/.../features/chat/whatsapp_templates.py` (built-in draft bodies per key + `render(key, variables) -> str`), a new mock sender (`whatsapp_mock.py`) with the same `send_template` / `send_message` surface the escalation legs use, wiring in `main.py`, `platform/config.py` + `deploy/tenants/example.env` (`WHATSAPP_ALERTS_MOCK_ENABLED=false`), tests beside them.

Behaviour with `WHATSAPP_ALERTS_MOCK_ENABLED=true`: every **staff** WhatsApp alert (pic_alert, dealer_alert, sla_alert, agent_unavailable_alert, ladder_reminder, and the free-text fallback) calls Twilio **never**; instead one private note on the case: `📱 WhatsApp alert — MOCK, not sent (waiting for Proton's Meta approval)` / `To: <role> <masked number, last 3 digits>` / `Template: <key>` / the rendered text. Templates resolve without SIDs in mock mode. Customer-facing WhatsApp is untouched. No customer data in the note beyond what the template carries.

- [ ] **Step 1: Failing tests:** `mock sends nothing to Twilio` (stub Twilio asserts zero calls) ; `mock posts one private note with the rendered pic_alert text`; `number is masked to the last 3 digits`; `mock off leaves today's behaviour byte-identical`; `customer replies on WhatsApp are not mocked`; `ladder reminder in mock renders all five variables`.
- [ ] **Step 2-4:** Implement; PASS; backend suite green.
- [ ] **Step 5:** Commit + kit patch; on proton set `WHATSAPP_ALERTS_MOCK_ENABLED=true` and `ESCALATION_WHATSAPP_ENABLED=true` (Yuda edits env) and check one `[TEST]` escalation shows the mock note.
- [ ] **Later (needs Proton):** Proton connects its Meta Business to Twilio (their WABA as sender); templates submitted there with the text above; SIDs into `WHATSAPP_TEMPLATE_SIDS_JSON`; test to Yuda's own number; mock off. Trap kept: a `pic_alert` SID sends from the AI escalation path regardless of the flag.

### Task 12: Admin steps never done (#20, #35, #38)

- [ ] **Step 1:** Custom features → turn on `faq_typing_suggestions`; verify typing "charging" in a reply shows FAQ chips.
- [ ] **Step 2:** Create the contest automation rule (keywords: contest, peraduan, giveaway, cabutan bertuah, win, menang; Yuda confirms the list) → label `contest`; verify on a `[TEST]` message.
- [ ] **Step 3:** #20 real Gemini check: a `[TEST]` WhatsApp low-priority service question → AI asks which dealer; the named dealer appears as "AI suggests" in the Escalate dialog.

### Task 12b: FAQ suggestions while typing show up for ordinary wording (#38, fork patch 0142)

Found when T12 step 1 was checked on proton: generic drafts score 0.57-0.61 on `/kb/suggest` and the threshold is 0.65, so "how long does charging take for an EV" shows nothing; the chip text is cut off; the chip stays after the draft is cleared.

**Files:** the composer component changed by patch `0118-faq-typing-suggestions.patch` (`FAQ_TYPING_MIN_CHARS`, the score threshold, the chip markup) and its spec.

- [ ] **Step 1: Failing tests:** `shows a suggestion scoring 0.59` (stub `/kb/suggest` returning score 0.59 → chip rendered); `hides a suggestion scoring 0.57`; `clears the chip when the draft drops below 12 characters`; `chip shows the full question in its title attribute`.
- [ ] **Step 2-4:** threshold constant `0.58`; chip text wraps to two lines max with the full question as `title`; clear the suggestion when the draft is shorter than `FAQ_TYPING_MIN_CHARS`. PASS + eslint.
- [ ] **Step 5:** Commit; patch `0142-faq-typing-threshold.patch`; ships with Phase 1's image.

### Task 13: Phone checks on a real call (#30, #31, #32)

- [ ] **Step 1:** Yuda places one call from a noisy room speaking Malay and asks "how much is the service for my car" (caller has an X50 on record). Expected: transcript marks `[background]`, a second note with the English translation, answer about the X50. Record in the tracker.

### Task 14: Facebook replies made outside the CRM (#34)

- [ ] **Step 1:** Yuda connects a Devoteam test Facebook page to proton (OAuth is Yuda's action).
- [ ] **Step 2:** Message the page from a test profile, reply in Facebook's own inbox; check whether Chatwoot imports the reply as outgoing.
- [ ] **Step 3:** If yes: build `answered_outside_crm` (agent marks the case answered, SLA stops) with a test; if no: write the limitation for Proton.

## Phase 4: Build ahead of Proton's inputs

### Task 15: Proton case ID generator (#2, ready before A19)

**Files:**
- Create: `agent/app/services/case_ref.py` — `format_case_ref(pattern: str, seq: int, now: datetime) -> str`; `async assign_case_ref(payload: dict) -> None`
- Modify: `agent/app/db/models.py` (table `case_ref_counters(period TEXT PK, last INT)`), `agent/app/routers/chatwoot.py` (dispatch on `conversation_created`), `agent/app/config.py` + `deploy/tenants/example.env` (`CASE_REF_PATTERN`, default empty = off)
- Fork patch 0141: show `custom_attributes.case_ref` beside `#n` in the header and the Cases table
- Test: `agent/tests/test_case_ref.py`

Pattern tokens: `{yyyy}`, `{yy}`, `{mm}`, `{seq:N}` (zero-padded, resets per `{yyyy}{mm}` period when the pattern contains `{mm}`, else per year). Example `PRT-{yy}{mm}-{seq:5}` → `PRT-2612-00042`.

- [ ] **Step 1: Failing tests:** `format_case_ref("PRT-{yy}{mm}-{seq:5}", 42, 2026-12-11) == "PRT-2612-00042"`; `empty pattern assigns nothing`; `concurrent refs are unique` (two `assign_case_ref` calls in `asyncio.gather` on sqlite → different refs); `never overwrites an existing case_ref`.
- [ ] **Step 2-4:** Implement (counter increment via `UPDATE ... RETURNING` / insert-or-update in one transaction), PASS.
- [ ] **Step 5:** Commit + agent kit `scripts/ops/patches/agent-case-ref.patch`. `[CASE-n]` stays the reply-matching token in email subjects.

### Task 16: CSV import of departments and dealers (#15, ready before A20)

**Files:** `backend/.../features/chat/pic_admin_router.py` (`POST /admin/escalation/departments/bulk`, `POST /admin/escalation/dealers/bulk`, `escalation.manage`, same all-or-nothing + `?partial=true` contract as `faq_admin_router.py:201`); fork patch 0140 adds "Import CSV" to the Departments and Dealers tabs; tests `test_pic_admin_router.py`.

Columns: departments `slug,pic_name,pic_email,whatsapp_numbers,cc_emails,tier2_email` (lists `;`-separated); dealers `slug,name,emails,whatsapp_numbers,region`.

- [ ] **Step 1: Failing tests:** `imports two departments`; `rejects the whole file on one bad email` (422 lists row numbers); `partial imports the valid rows`; `csv_variants` (BOM, CRLF, trailing blank row = same result); `requires escalation.manage`.
- [ ] **Step 2-4:** Implement via `PicStore`/`DealerStore` upserts; PASS.
- [ ] **Step 5:** Commit; send Proton the two CSV templates with A20.

### Task 17: Customer-to-dealer mapping (#20, ready before A21)

**Files:** `pic_store.py` (new `CustomerDealerStore`: key = normalised phone or plate → dealer slug), `pic_admin_router.py` (`POST /admin/escalation/customer-dealers/bulk`, columns `phone,plate,dealer_slug`), `escalate_dialog_router.py:387-413` (when `suggested_dealer` is empty, look up the contact's phone/plate in the mapping; response gains `suggested_dealer_source: "ai" | "mapping"`); fork 0140 shows "From customer records" vs "AI suggests".

- [ ] **Step 1: Failing tests:** `mapping pre-selects the dealer when the AI has none`; `AI suggestion wins over the mapping`; `unknown dealer slug in the CSV is rejected`; `csv_variants`.
- [ ] **Step 2-5:** Implement, PASS, commit.

### Task 18: Historical case importer (#29, ready before A22)

**Files:** `deploy/scripts/import_cases/` (`importer.py`, `format.md`, `tests/`), reusing `seed_demo_data/client.py:create_case` and `backdate.py`; imports into a dedicated API inbox with bot, SLA, duplicate detection and categorisation off; `--dry-run` default.

- [ ] **Step 1:** Write `format.md` (one JSON object per case: case_id, created_at, customer {name, phone, plate}, messages [{at, from: customer|agent, text, attachments}], status, agent_email). Send to Proton with A22.
- [ ] **Step 2: Failing tests:** `dry run creates nothing`; `one case with 20 messages keeps order and timestamps`; `refuses a WhatsApp inbox`.
- [ ] **Step 3-5:** Implement, PASS, commit.

### Task 19: Customer 360 data source (#6)

- [ ] **Step 1:** Once Proton names the system, a half-day spike of its API; then a read-only adapter behind the existing DMS card (patch 0099). No build before that.

## Phase 5: Acceptance and hand-over

### Task 20: MOM acceptance spec, as an agent

**Files:** Create `e2e/specs/mom-acceptance.spec.ts`; tracker rows updated in Chrome.

- [ ] **Step 1:** One test per MOM row marked Seen/Live in the status table, signed in as the test agent: sign-in lands on My cases (#3); Cases lists only own + unassigned (#1); search by plate/phone/name (#4); date range (#5); summary card + latest cases + panel open (#7-#9); alert banner then sound (#10); duplicate note (#11); Escalate dialog flows (#16, #23, #24) without sending; reply modes visible (#25); FAQ expiry fields (#37); typing suggestions (#38); master/child link and banner on two `[DEMO]` cases (#33).
- [ ] **Step 2:** Run against proton; every row green or filed back as a task.
- [ ] **Step 3:** Refresh the "How to use the new features" tab with the new screens (Cases landing, My cases, master/child).

### Task 21: Proton action list

- [ ] **Step 1:** One page for Proton: A19 case ID format (with our pattern tokens), A20 routing CSV templates, A21 mapping CSV template, A22 import format, A23 done, A24 reporting requirements, #6 system name, #22 form-fill decision. Each with the exact file or answer needed.

## Phase 6: Reports the RFP asks for (MOM #40)

Source: `docs/analysis/2026-12-11-rfp-reporting-audit.md` (87 rows: 25 met, 56 partial, 6 gaps). The RFP (4.48–4.82) and Appendix C1 (monthly) / C2 (weekly) are the spec; Proton's sample decks are the layout reference. Report pages follow the existing Weekly Report page's components. Every task's acceptance: the figure appears on a report page for a chosen period and matches a hand count on `[DEMO]` data.

### Task 22: Reopen rate is never zero by mistake (4.60, 4.55, 4.56-5) — a bug
**Files:** `backend/.../metrics/mapping.py:446` (read `reopen_count` from `custom_attributes`, fall back to `additional_attributes`), `metrics/test_mapping.py`; one-off backfill note in the runbook.
- [ ] Failing test `reopen_count is read from custom_attributes` (a conversation with `custom_attributes.reopen_count=2` maps to 2); `old additional_attributes value still read`. Fix; PASS; commit + kit.

### Task 23: Check proton's SLA bucket targets (C1-S7)
- [ ] On proton's Weekly Report, "SLA Compliance by Bucket" shows `<24 / 24-48 / 48-72 / >72` labels, not blanks. If blank, Yuda removes the empty `RESOLUTION_SLA_TARGETS_JSON=` line from `proton.env`; `example.env:613` gets the default value instead of blank (commit).

### Task 24: One period and filter bar on every report page (4.81, 4.51)
**Files:** fork patch 0143: a shared `ReportFilterBar` (period: this week / last week / this month / last month / custom range; channel; division; agent; dealer) used by Weekly, Departments, Case lifecycle, Agents, Bot, RSA; every `/metrics/*` call passes `from`/`to` and the chosen filters (backend already accepts them, `filter_query.py`).
- [ ] Failing specs: `every report request carries from and to`; `changing the period refetches`; `filters appear in the query string`. Implement; PASS.

### Task 24b: Channel and agent filters on reports (4.51) — added from the T24 review
**Files:** `bigquery_schema.py` (add `channel` / `agent_id` to the views that can carry them: case aging, department/PIC performance, dealer escalation, SLA, lifecycle), `metrics/filter_query.py` `VIEW_COLUMNS`, fork `reportQuery.js` accepted-filter map (the bar shows a control only where an endpoint accepts it).
- [ ] Failing tests: `case aging filters by channel`; `department performance filters by agent`; `an endpoint without the column still answers 400`. Implement; PASS; the fork map gains the new entries and the controls appear.

### Task 25: Monthly Report page (Appendix C1, 4.78)
**Files:** fork patch 0144 `ProtonMonthlyReport.vue` + sidebar entry "Monthly Report"; backend: `/metrics/control-items` rows redefined to C1's 15 summary rows with actuals and YTD; monthly bundle (PDF/XLSX) in `export_router.py` and a monthly cron in `scheduler.py` (flag `MONTHLY_REPORT_EMAIL_ENABLED=false`).
Sections, in C1 order: channel summary + channel × type matrix; incoming calls (WH / non-WH, % in 20 s); AQT and AHT trends (AHT after T30); inquiry / complaint / feedback trend and analysis tables (after T27); escalated to dealer / HQ / N/A; dealer complaint trend; dealer turnaround with slowest cases and reasons; WIP list with delay reason; temp-close list (after T29); RSA call + case tables; the 15-row scorecard (month + YTD vs target).
- [ ] Failing tests: backend `control items return C1's 15 rows with month and ytd actuals`; fork `monthly report renders every C1 section title`; `month picker sets from/to to the calendar month`. Implement section by section; a section whose data is not captured yet shows "Not captured yet — see Task N" instead of a zero.

### Task 26: Weekly Report matches Appendix C2
**Files:** fork patch 0145 on `ProtonWeeklyReport.vue`, `protonCases.js` row fields, `ProtonCasesTable` full layout.
- [ ] Failing specs: `inquiries by channel shows 4 weeks with week-over-week %`; `inquiries by division shows per-division change`; `WIP list has channel, customer, model, delay reason, action taken, next action`; `outstanding by aging × division chart`. Implement; PASS.

### Task 26b: Agents can fill the WIP fields (C1-11, C2-11) — added from the T26 review
**Files:** backend boot step (same pattern as master/child's `master_case_id` definition): ensure Chatwoot conversation custom-attribute definitions `delay_reason` (list, values from `case_fields.py`), `wip_action_taken` (text), `wip_next_action` (text) exist, behind `WIP_FIELDS_DEFINITIONS_ENABLED=false`; tests beside it.
- [ ] Failing tests: `missing definitions are created once`; `existing definitions are left alone`; `flag off creates nothing`. Implement; PASS; agents then fill the fields in Chatwoot's own conversation sidebar and the Weekly/Monthly WIP columns stop showing "—".

### Task 27: Concern × vehicle-model pivot (C1-6/7, C2-3/8)
**Files:** `bigquery_schema.py` new view `v_concern_model_pivot` (day, case_type, division, category, subcategory, vehicle_model, count), endpoint `/metrics/concern-pivot?from&to&case_type`, query adapter keeps `case_detail`; fork table on Monthly and Weekly.
- [ ] Failing tests: `pivot groups by division, category and model`; `case_type filter returns complaints only`. Implement; PASS.

### Task 28: Dealer and department response ranking (4.59, C1-9/10)
**Files:** `mapping.py` + BQ schema map `escalation_notified_at`, `escalation_replied_at`, `escalation_notified_targets`; view `v_escalation_response` (2-working-hour first response rate, resolution rate, resolution time per dealer and department); endpoint; ranked table on Departments and Monthly; dealer views gain case_type and delay_reason.
- [ ] Failing tests: `reply within 2 working hours counts as on time`; `ranking orders by rate then volume`; `complaint filter`. Implement; PASS.

### Task 29: Temp-closed state and escalated-to-HQ (4.77, C1-8, C1-12)
**Files:** fork action "Temp close" on the case (writes `case_state=TEMP_CLOSED` with a reason); `chat/router.py:228` maps it; `escalated_to` gains `hq` (set when the Escalate dialog picks an internal department with no dealer); endpoint for `v_case_state_trend`; fix the state-trend overwrite (patch 0020:695).
- [ ] Failing tests: `temp close writes TEMP_CLOSED`; `escalation to a department only is HQ`; `state trend keeps every division`. Implement; PASS.

### Task 30: Call data for the call-centre reports (4.69-1, C1-3/4/5/13, S4/S5/S10/S12)
**Files:** `chat/phone/call_queue.py` visit row gains `answered_at`, `hangup_at`, `talk_seconds`, `agent_id`, `in_working_hours`, `is_rsa`, `misdial`; written from dial-status `DialCallDuration`, conference caller-status, queue entry (RSA line by inbox/number), and a softphone "Misdial" end-of-call choice; aggregation for AHT, AQT in working hours, abandon in working hours, % answered in 20 s.
- [ ] Failing tests: `talk seconds stored from DialCallDuration`; `call outside working hours flagged`; `RSA number flags is_rsa`; `misdial excluded from AQT`. Implement; PASS.

### Task 31: Survey after a human-handled call (4.63, 4.72)
**Files:** `bridge.py:2388` path extended: after an agent-handled call ends, the same NPS/CSAT survey runs (flag `PHONE_HUMAN_SURVEY_ENABLED=false`); `v_csat_by_agent` endpoint + Agents page column.
- [ ] Failing tests: `human-handled call gets the survey when the flag is on`; `rating is attributed to the agent`. Implement; PASS.

### Task 32: Ranking, bands and percentages from data we hold (4.70, 4.69-3, C1-S8, 4.65)
**Files:** BQ: complaint-only ranking and peak hours with day; per-channel response attainment view; fork: resolution distribution in day bands (same day / 1–2 / 3–5 / 5+ days), % resolved within target, stale "call-centre metrics not built" placeholder removed, agent names instead of ids, "Bot vs Agent" relabelled.
- [ ] Failing tests per view/section. Implement; PASS.

### Task 33: AI report gaps (4.56-4, -5, -8)
**Files:** agent: export `ai_actions` handoff reason and suggest-mode draft acceptance (sent as-is / edited / discarded) to BigQuery; backend: log agent KB searches; views for escalation reasons, accuracy, KB gaps ("many agents searched X, no FAQ").
- [ ] Failing tests per export and view. Implement; PASS.

### Task 34: Agent attendance and after-call work over a period (4.73, 4.69-2)
**Files:** fork hook posting login/logout events to the presence store; `/workforce/history?from&to` (working days, first login, last logout, minutes per status, ACW minutes); Workforce page tab "History".
- [ ] Failing tests: `login and logout recorded`; `ACW minutes summed over a range`. Implement; PASS.

### Task 35: Exports and live anomaly (4.82, 4.79, 4.80)
**Files:** period-aware CSV/XLSX export button on every report section; hourly anomaly tile + alert emitter (thresholds editable in the admin page instead of env); by-tag report page.
- [ ] Failing tests per export route and emitter. Implement; PASS.

## Order and deploys

1. Phase 1 (T1-T5) → rc32, same day.
2. Phase 3 checks T8, T9, T12, T13 in parallel with Phase 2 build (they need no code).
3. Phase 2 (T6-T7) → backend/agent kits + rc33.
4. T11 (WhatsApp mock) after T6 merges; Phase 4 (T15-T18) → kits + rc34; T14 when the test page allows.
5. Phase 6 (T22-T35): T22-T23 first (bug + check), then T24-T26 (filters, Monthly, Weekly), then data capture T28-T31, then T32-T35.
6. T20 after each deploy; T21 now.
