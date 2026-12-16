# PRONET Feedback Roadmap (MOM 10 Dec 2026) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Phase 1 has its own step-level plan; expand each later phase into one the same way before building it.

**Goal:** Turn every action and feedback point in the PRONET showcase MOM into scheduled, testable work, starting with the escalation rework Proton sees on Monday 14 Dec 2026.

**Architecture:** Six phases. Each ships as a backend patch layer plus, where the UI changes, a Chatwoot fork patch in the next `proton-rcNN` image. Every feature sits behind a default-off flag so a phase can be rolled back without touching the next. Items that need Proton's answers wait in Phase 6 with the answer they need named.

**Tech Stack:** FastAPI backend (`backend/apps/backend`), FastAPI agent (`agent/`), Chatwoot v4.15.1 fork via patches (`deploy/chatwoot-fork/patches`), Gemini (text: `gemini-4-hydrogen`, phone: `gemini-3.8-live`), Twilio, Firestore, pgvector, BigQuery.

**Spec:** MOM "PRONET Showcase: Minutes of Meeting" (Google Doc `1iTM21pecw5J0CUuY2St9Cfw_V0o6ItjAFhHzBVZNq5k`, 40 feedback rows, actions A1 to A24). Design canvas for escalation and replies: https://claude.ai/artifact/J67xqfh9Wo3PipWGxDnAS3. Code maps behind this plan came from three read-only surveys on 10 Dec (file:line references below).

## Decisions already made

| Decision | Source |
|---|---|
| Agents escalate through an **Escalate dialog** (option A), not only labels | Yuda, 10 Dec, after the canvas |
| "Reply to dealer & team" works on **every** case: email, WhatsApp, phone, social | Yuda, 10 Dec |
| Dealers **must reply all**; the CRM forwards a reply to anyone it left out | Yuda, 10 Dec |
| The AI only suggests an escalation; an agent confirms it | MOM decision 6 |
| Escalation Routing is the only place for PIC and WhatsApp numbers | MOM decision 5 |
| Duplicate detection matches on phone and vehicle number, never name | MOM decision 4 |
| AI summary covers the last 3 conversations, in the right sidebar; contact panel open by default | MOM decisions 2, 3 |
| Syncing a changed phone number and AI form filling are future phase | MOM decision 7 |

## Global Constraints

- Branch `dev-yuda`; never merge or push to `main`. Worktrees per phase.
- Every new behaviour is behind a default-off flag; flag off = byte-identical behaviour. New env vars go in the service's `config.py` and `deploy/tenants/example.env`, names verbatim.
- Nothing internal (CRM links, history, dealer replies, private notes) ever reaches the customer.
- All user-supplied text is escaped before it enters HTML.
- Never print or store secret values. Prod env edits are handed to Yuda as commands.
- Backend patches go to the VM as hunks via `scripts/ops/proton_deploy_backend_patch.sh` (never copy a whole file to `/opt/platform`); use `--recreate`, not a plain `compose up`.
- The Chatwoot image is built with Cloud Build, never on the VM or on the Mac.
- E2E uses test logins only, never the four Proton staff accounts; the tracker sheet is updated through Chrome after a Playwright re-test.
- Commits end with the Co-Authored-By and Claude-Session lines used in this repo.

## Review Focus

1. **Internal content leaking to the customer.** Any path that sends to the customer (acknowledgement, "Reply to customer", WhatsApp update) must never carry history, dealer text, notes or CRM links. Each phase that sends adds a test asserting the customer-bound payload contains none of them (Phase 1 Task 6, Phase 2 R4/R5).
2. **Duplicate sends from webhook echoes.** Every write the CRM makes to a conversation (labels, attributes, notes) fires `conversation_updated` back into the agent. Each new sender has an echo test (Phase 1 Task 8, Phase 2 R5).
3. **Arbitrary recipients.** "Reply to dealer & team" and reply-all forwarding must only reach Escalation Routing contacts and CRM staff; a typed outside address is refused (Phase 2 R4 test).
4. **Agents seeing more than their scope.** New lookups run with the backend's admin-level Chatwoot token; each one applies the caller's data scope (Phase 4 M1, M2 tests).
5. **Cost and latency of AI on every conversation open.** Summaries and typing suggestions are cached and debounced; each has a test that a second open or keystroke within the window makes no second model call (Phase 4 M2, M3).

---

## Phase overview

| Phase | Scope (MOM actions / rows) | Target | Effort | Ships as |
|---|---|---|---|---|
| 1 Escalation rework | A1, A2, A3, A4, A7 / #14, #16, #17, #23, #24 | Mon 14 Dec run-through | ~3.5 days | backend `escalate-dialog`, image rc29 (0110, 0111) |
| 2 Reply modes | A5, A13 / #25, #26, #27 | Fri 18 Dec | ~5 days | backend `reply-modes`, image rc30 |
| 3 Agent quick wins | A8, A10 (panel), A11, A12, A16 (tagging), A23 build / #1, #3, #9, #10, #11, #18, #35 | Fri 18 Dec, parallel to 2 | ~3 days | backend `quick-wins`, image rc30 |
| 4 Search, sidebar AI, knowledge | A9, A10 (summary), A15 / #4, #5, #7, #8, #28, #37, #38 | week of 21 Dec | ~6 days | backend `workspace-ai`, image rc31 |
| 5 Phone | A14 / #30, #31, #32 | week of 21 Dec | ~2.5 days | backend `phone-dec` |
| 6 Needs Proton or Meta | A6, A16 (Facebook), A17, A18, A19 to A24 / #2, #6, #12, #13, #15, #20, #29, #33, #34, #40 | as inputs arrive | varies | per item |

### Build status (10 Dec 2026, 23:30 MYT)

Four branches off `dev-yuda` at `d2c668e2`; none merged, pushed or deployed yet.

| Phase | Branch | Status |
|---|---|---|
| 1 Escalation rework | `worktree-escalate-dialog` (head `e30674e8`) | Tasks 1-10 and 11a built; final whole-branch review clean; 11b (proton deploy + rehearsal) waits for Yuda. Runbook `docs/runbooks/proton-escalate-dialog-deploy.md`. |
| 2 Reply modes | none | R1-R8 not started. |
| 3 Quick wins | `quick-wins` (head `db87775c`) | Built: Q1 (patch 0115; role grant is an ops step in `docs/runbooks/proton-quick-wins-dec.md`), Q2 (0113), Q3, Q4 (env + 0112), Q5, Q10 (0114). Q6 is a runbook automation rule (keywords still to confirm with Proton). Q9 waits for A23. |
| 4 Search, sidebar AI, knowledge | `workspace-ai` (head `0e6e849f`, last commit 23:09, may still be in progress) | Built: M1 (Customer 360 name search + 0116), M2 (`/assist/contact-summary` + 0117), M3 (expiry/active/SOP + 0118, 0119; needs `scripts/ops/kb_alter_2026-12.sql` on proton's pgvector). |
| 5 Phone | `phone-dec` (head `f1bb285e`) | Built: P1, P2, P3, P4. |
| 6 Needs Proton or Meta | none | Blocked on A19-A24 as listed below. |

Integration check (10 Dec night, read-only):
- Every pair of the four branches merges without a conflict (`git merge-tree`).
- Fork patch numbers do not collide: 0110-0111 (phase 1), 0112-0115 (phase 3), 0116-0119 (phase 4).
- Two Chatwoot files are patched by two branches: `ConversationHeader.vue` (0110, 0115) and `ContactPanel.vue` (0113, 0117). Rebuilt from pristine v4.15.1 plus 0094/0099, the combined order applies cleanly.
- Q5 calls `whatsapp_templates.crm_case_link`, which phase 1 keeps as a wrapper over the shared `crm_links.crm_case_link`, so the two agree.
- Phase 4's new endpoints sit under `/assist`, `/admin` and `/kb`, which Caddy already routes to the backend.
- Phases 3-5 were built without an SDD ledger in their worktrees, so there is no per-task review record for them; give each a whole-branch review before its deploy.

Order: Phase 1 now; then Phases 2 and 3 in parallel (Phase 3 items are independent and suit one subagent each); then Phase 5 (small, phone rehearsal needed); then Phase 4; Phase 6 items start the day their input arrives.

## Coverage: every feedback row

| # | Row | Where |
|---|---|---|
| 1 | Agents see own + unassigned cases | 3 / Q1 |
| 2 | Case ID format | 6 / E6 (needs A19) |
| 3 | Case to conversation link, open/close clarity | 3 / Q1 |
| 4 | One search box | 4 / M1 |
| 5 | Search by date range | 4 / M1 |
| 6 | Customer 360 data source (DMS) | 6 / E5 (open question) |
| 7 | AI customer summary | 4 / M2 |
| 8 | Latest cases in the sidebar | 4 / M2 |
| 9 | Contact panel open by default | 3 / Q2 |
| 10 | Sound and desktop notification | 3 / Q4 |
| 11 | Duplicate detection on phone and vehicle | 3 / Q3 |
| 12 | Several WhatsApp numbers per department | 6 / E1 |
| 13 | WhatsApp ladder reminders | 6 / E1 |
| 14 | WhatsApp number in two places | 1 / Task 10 |
| 15 | PIC contacts typed by hand | Proton A20; no build now |
| 16 | Escalation email link, case number, format | 1 / Tasks 2, 3 |
| 17 | Image missing from escalation email | 1 / Task 1 |
| 18 | Ladder timer format | 3 / Q9 (after A23) |
| 19 | Does the ladder restart on reply | Answered; no build |
| 20 | Dealer assignment | Proton A21, then 6 / E8 |
| 21 | AI escalating a phone change | Decided: AI suggests (1 / Task 7 shows it); no build |
| 22 | Form requests, AI form fill | Future phase; Proton to decide; no build |
| 23 | Label picker search and grouping | 1 / Task 9 (dealer search in the dialog); 3 / Q10 for the right-click menu |
| 24 | Simplify escalation | 1 |
| 25 | Reply to customer / Reply to dealer | 2 / R1 to R6 |
| 26 | Case number in customer emails | 2 / R7 |
| 27 | Email thread order and repeated history | 2 / R8 |
| 28 | Seeing previous cases by other agents | Answered; 4 / M2 improves it |
| 29 | Historical data migration | 6 / E4 (needs A22) |
| 30 | Phone transcript background noise | 5 / P1 |
| 31 | Phone transcript translation | 5 / P2 |
| 32 | X50 caller told about the X70 | 5 / P3 |
| 33 | Cross-channel cases, merge | 6 / E3 |
| 34 | Facebook replies outside the CRM | 6 / E2 |
| 35 | Contest tagging | 3 / Q6 |
| 36 | Outbound on WhatsApp/Facebook | Answered (Meta rules); no build |
| 37 | FAQ/SOP active status and expiry | 4 / M3 |
| 38 | FAQ suggestions while typing | 4 / M3 |
| 39 | Why several Assistants | Answered; no build |
| 40 | Reporting requirements | Proton A24, then 6 / E7 |

---

## Phase 1: Escalation rework (Monday 14 Dec)

Step-level plan: `docs/superpowers/plans/2026-12-10-escalation-rework.md` (Tasks 1 to 11). Summary:

| Task | What | Flag |
|---|---|---|
| 1 | Attach the customer's photo: read Chatwoot `content_type`, real file names (`escalation_attachments.py:135`) | none (bug fix) |
| 2 | Shared `crm_case_link()` | none |
| 3 | HTML escalation email, `[CASE-n]` always, CRM link, agent message; `send()` returns a real result | `ESCALATION_HTML_EMAIL_ENABLED` |
| 4 | Structured case content from Chatwoot | none |
| 5 | Notified-targets record + `notify_targets()` | none |
| 6 | `GET/POST /escalation/dialog/{id}` (only new people emailed, labels added, note posted) | `ESCALATE_DIALOG_ENABLED` |
| 7 | Agent stores the AI-suggested department | none |
| 8 | Hand-added labels email only the new person (may slip past Monday) | `ESCALATE_DIALOG_ENABLED` |
| 9 | Fork 0110: Escalate button and dialog | backend flag (button hides on 404) |
| 10 | Fork 0111: drop the WhatsApp field from SLA Policies | none |
| 11 | Deploy, flags, e2e spec, rehearsal | — |

---

## Phase 2: Reply modes (MOM #25, #26, #27)

Design (canvas row D): the composer gets three modes. "Reply to customer" sends only the new message on the customer's channel. "Reply to dealer & team" emails To/CC chosen from Escalation Routing and CRM staff, with the full case history under the message, newest first. Their replies come back to the case as dealer replies and never reach the customer. Works on every channel. Dealers must reply all.

### R1: Reply-To that reaches the CRM (ops + config)

- [ ] Choose the address: `ESCALATION_REPLY_TO_TEMPLATE` = the E.Mas Centre inbox with plus addressing (`<local>+case{conv_id}@<domain>`). Send a test to `dealer_testing` and confirm the relay keeps the `+case` part; if it strips it, use the bare inbox address and rely on the `[CASE-n]` subject fallback (`agent/app/services/escalation_replies.py:61`).
- [ ] Confirm the reply lands, links to the case and is not answered by the inbox auto-ack (`LIFECYCLE_*` settings).
- [ ] Hand Yuda the env line; recreate the backend.

### R2: Marked notes the history can trust

- Files: `backend/.../escalate_dialog_router.py` (escalation note), `agent/app/services/escalation_replies.py:311-398` (dealer reply note), new team-reply note (R4).
- Each of these notes carries a marker: `content_attributes.proton_kind` ∈ {`escalation_sent`, `dealer_reply`, `team_message`} plus `recipients` (list of masked-free addresses) on `team_message` and `escalation_sent`. First check on proton that Chatwoot keeps `content_attributes` on API-created private notes; if it drops them, use a fixed first line (`[Dealer reply]`, `[To dealer & team]`, `[Escalation sent]`) as the marker instead, and say which in the code comment.
- Tests: `test_dealer_reply_note_is_marked`, `test_escalation_note_is_marked_with_recipients`.

### R3: Case history builder

- Create `backend/.../features/chat/case_history.py`: `async def build_history(chatwoot_request, conv_id, *, settings) -> list[HistoryEntry]` (`HistoryEntry(at, who, to, text, kind)`), newest first. Includes public messages and marked notes; excludes unmarked private notes and activity rows; attachment-only messages become "sent a photo (name)"; strips quoted trails from incoming emails with the same markers as `strip_quoted_trail`.
- Tests: `test_history_newest_first`, `test_unmarked_private_notes_excluded`, `test_dealer_reply_and_escalation_included`, `test_quoted_trail_removed`, `test_pages_past_twenty_messages` (Chatwoot returns 20 per page; page with `before=<id>` until 50 entries).

### R4: Team reply endpoint

- Create `backend/.../features/chat/team_reply_router.py`, flag `TEAM_REPLY_ENABLED`, permission `cases.manage` with identity.
  - `GET /escalation/team-reply/{id}/recipients` → `{"suggested_to": [...], "suggested_cc": [...], "allowed": [{"email","name","kind"}]}`: suggested from notified targets (dealer → dealer emails, department → PIC; CCs from their records); allowed = Escalation Routing contacts (same scan as `/escalation/contacts`) plus Chatwoot agents' emails.
  - `POST /escalation/team-reply/{id}` body `{to: list[str], cc: list[str], message: str (<=5000), include_history: bool = True}`. Every address must be in `allowed` → else 422 naming it. Sends one HTML email (`render_team_reply(content, history, message, agent)` in `escalation_email.py`): subject `[CASE-n] Re: Escalation: <dept> · <customer> · <model>`, Reply-To from R1, footer "Reply all so everyone keeps the same history. Your reply is added to case #n and is not sent to the customer." Posts a `team_message` note with `recipients`.
- Tests: `test_outside_address_refused`, `test_history_included_only_when_asked`, `test_customer_address_never_allowed` (even if it is also a staff address), `test_note_records_recipients`, `test_works_for_whatsapp_and_phone_cases`.

### R5: Reply-all enforcement

- Modify `agent/app/services/escalation_replies.py` (after a dealer reply is linked): read the reply's From/To/CC (`content_attributes.email`), the latest `team_message`/`escalation_sent` note's `recipients`; `missing = recipients − (to ∪ cc ∪ from)`; when non-empty call new backend `POST /escalation/forward-reply/{id}` (`x-api-key` auth) with the reply text and `missing`.
- Backend forwards with subject `[CASE-n] Fwd: <reply subject>` and the line "Forwarded by Proton CRM because the reply did not include you. Please reply all."; never to the customer; once per reply message id (idempotent on `X-Chatwoot-Delivery`/message id).
- Tests: `test_reply_all_needs_no_forward`, `test_reply_to_sender_only_forwards_to_the_rest`, `test_customer_never_forwarded`, `test_forward_sent_once_per_reply`.

### R6: Composer mode (fork patch, next free number)

- `ReplyTopPanel.vue` (already patched by 0055 and later; check the chain) gains "Reply to dealer & team" between Reply and Private note on every inbox when `TEAM_REPLY_ENABLED` answers (probe as in 0110). Mode shows To/CC chips from `recipients`, "+ Add" picker limited to `allowed`, the subject line, "Include case history" (ticked), a hint line, and "Send to dealer & team" (calls R4, not Chatwoot's message API).
- Marked notes render purple: "Reply from <dealer> · not sent to the customer" for `dealer_reply`, "To dealer & team · <recipients>" for `team_message` (message bubble patch keyed on the marker).
- Patch tests: mode label present, no Chatwoot `sendMessage` call in dealer mode, `v-html` absent, chips limited to the allowed list.

### R7: Case number in customer emails (#26)

- Fork Rails patch on `app/views/mailers/conversation_reply_mailer/*.erb`: footer "Your case number is #n. Reply to this email to continue." on email-channel replies. Subject suffix ` [Case #n]` only behind `CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED`, enabled only after a Gmail and Outlook test shows the thread stays together.
- Tests: patch content test; manual threading check recorded in the tracker.

### R8: Thread order and repeated history (#27)

- [ ] Reproduce first (systematic-debugging): a 6-email exchange on a test email case, recording what order the CRM shows against the mails' `Date` headers, and where dealer-reply notes land.
- [ ] Default the email inbox's quoted reply off (fork: `email_quoted_reply_enabled` default false, toggle hidden) so agents stop re-sending the whole thread to the customer.
- [ ] Collapse quoted trails in incoming email bubbles with the R3 markers.
- Fix the ordering bug the reproduction shows; test it at the layer it lives in.

---

## Phase 3: Agent quick wins (run in parallel with Phase 2)

Each item is one subagent task with its own tests and commit.

| Item | What | Files | Tests | Effort |
|---|---|---|---|---|
| Q1 (#1, #3) | Grant `chatwoot.conversation_unassigned_manage` on the agent roles in Roles & Permissions (ops, with a live smoke on a test agent: sees mine + unassigned only). Cases page gets Mine / Unassigned / All chips (pass `assigneeType` to `ConversationApi.get`; default Mine for agents). Conversation header shows "Case #n · Open/Resolved" with a link back to the Cases page; tooltip "Resolve closes the case". | fork patch on `ProtonCasesTable.vue` (0043 chain) and on the 0110 header button area | patch tests; e2e: agent login sees no other agent's case | S |
| Q2 (#9) | Contact panel open on first visit: treat `is_contact_sidebar_open === undefined` as open in `ConversationSidebar.vue` (upstream lines 19-26, 57-64); "Previous conversations" accordion open by default. | fork patch | patch test; e2e fresh user sees the panel | S |
| Q3 (#11) | Duplicate detection: reword `_REASON_CONTACT` ("same contact record") and the other reason texts to say which key matched ("same phone number", "same plate DMO 1101"); new `DUPLICATE_DETECTION_KEYS` (default `contact,phone,email,plate,chassis`; proton set to `phone,plate`). Data check: count proton contacts with `phone_number` and `vehicle_no`. | `agent/app/services/duplicate_detection.py:148, 231-247`, `agent/app/config.py`, `example.env` | `test_keys_flag_limits_signals`, `test_reason_names_the_key` | S |
| Q4 (#10) | Alerts: `new_inbound` default channels from `INBOUND_ALERT_DEFAULT_CHANNELS` (proton `sound,desktop,toast`); Web Audio `ctx.resume()` on the first click/keypress; a one-time "Turn on sound and desktop alerts" banner that asks the browser permission. Verify proton is served over HTTPS end to end. | `rules_store.py`, fork 0057 helper (`protonAlerts.js`) via a new patch | update the toast-only test; `test_default_channels_from_env`; patch test for `resume()` | S |
| Q5 | SLA and tier-2 alert emails carry `[CASE-n]` and the CRM link | `features/chat/sla.py:711-717, 807-813` | `test_sla_alert_has_case_tag_and_link` | S |
| Q6 (#35) | Contest tagging: a Chatwoot automation rule (message created, content contains the contest keywords Proton confirms, e.g. "contest", "peraduan", "giveaway") → add label `contest`. No code; record the rule in the runbook. | ops | manual: test message gets the label | S |
| Q7 (#32 quick) | See Phase 5 P3; can ride here if Phase 5 slips | — | — | — |
| Q8 (#30 quick) | See Phase 5 P1 env part | — | — | — |
| Q9 (#18) | Ladder timers: after Proton picks (A23), accept that format in the ladder settings page and API (minutes, or `DD:HH:MM`), stored as minutes; existing hour values migrate as `hours*60`. | `escalation_policy.py`, `ladder_policy_*`, fork 0071 chain | parse/round-trip tests | S |
| Q10 (#23) | Right-click "Assign label" gets a search box and Departments / Dealers / Other groups, for agents who still label by hand. | fork patch on upstream `contextMenu/Index.vue:333-353` and `LabelDropdown.vue` | patch tests | M |

---

## Phase 4: Search, sidebar AI, knowledge

### M1: One search box and date range (#4, #5)

- Backend `customer360_router.py:588-711`: add a name branch. A query that is neither phone (`_PHONE_RE`) nor plate-shaped goes to Chatwoot `/contacts/search`; more than one match returns a pick list (name, masked phone, vehicle) instead of guessing. Apply the caller's data scope.
- Open the lookup to agents: grant `customer360.view` to the agent roles only after PII masking is on for that role (`features/privacy/access.py`).
- Cases page: one search box (routes phone / plate / name the same way) and a From–To date filter on `created_at` (client-side over the loaded pages, plus `/conversations/filter` with `created_at` when more than the loaded pages are needed).
- Tests: `test_name_query_uses_contact_search`, `test_ambiguous_name_returns_choices`, `test_agent_scope_applied`; patch tests for the date inputs.

### M2: AI customer summary and latest cases (#7, #8, #28)

- Backend `GET /assist/contact-summary?conversation_id=` (`features/assist/`, permission `cases.view`): the contact's last 3 conversations, reusing `resolved_case_summaries` rows where they exist and summarising the rest with `gemini-4-hydrogen`; cache per contact keyed on the newest message id; "No earlier cases" when there are none. Also returns the latest 5 cases (id, status, category, date, link).
- Fork: a "Customer summary" card at the top of the contact panel with the summary and "Latest cases" list; loads after the conversation renders; no call when the card is collapsed.
- Tests: `test_summary_cached_until_new_message`, `test_uses_stored_resolve_summaries`, `test_scope_applied`, `test_no_model_call_for_new_customer`.

### M3: Knowledge status, expiry, suggestions while typing (#37, #38)

- FAQ (`LiveFaqEntry`, `features/chat/ports.py:85-99`): add `valid_until: datetime | None`; search excludes expired (in code after the Firestore query, so no composite index); CSV bulk gains `active` and `valid_until` columns (`faq_admin_router.py:171+`); admin form gets a date field (0010 chain).
- pgvector KB (`kb_db.py:30-49`): add `active bool default true`, `valid_until timestamptz null`, `doc_type text default 'document'` (values `document`, `sop`); write `scripts/ops/kb_alter_2026-12.sql` (create_all never alters); search filters `active and (valid_until is null or valid_until > now())`; UI toggles and an SOP filter.
- Suggestions while typing: the composer watches its draft (debounce 600 ms, at least 12 characters, not in private-note mode) and calls `/kb/suggest?q=&limit=3`; shows suggestions with score ≥ 0.65 in the existing 0056 strip; clicking inserts the answer.
- Tests: `test_expired_faq_not_returned`, `test_csv_reads_valid_until`, `test_kb_inactive_document_not_searched`, patch test for the debounce and minimum length.

---

## Phase 5: Phone (#30, #31, #32)

| Item | What | Files | Tests |
|---|---|---|---|
| P1 noise (#30) | Env: `GEMINI_LIVE_VAD_PREFIX_PADDING_MS=900` (from 600), re-check the VAD values on `gemini-3.8-live` with one office-noise rehearsal call. Prompt: both transcriber prompts (`recording_transcriber.py:60-82`, `recording_glossary.py:37-52,108-126`) add "Transcribe only the main speaker on each channel; mark other voices as [background]". | config, two prompt modules | prompt snapshot tests; `test_live_config` updated for the new default if the default changes |
| P2 translation (#31) | After a transcript note is written, when `PHONE_TRANSCRIPT_TRANSLATE_TO` is set (proton `en`) and the transcript is not in that language, post "[Translation ms → en]" as a second private note using `translate_text()` (`translate_router.py:137-153`), chunked at 6,000 characters so long calls are not cut off; CUSTOMER:/AGENT: labels kept verbatim. | `recording_transcriber.py:249-252`, config | `test_translation_note_posted_when_language_differs`, `test_long_transcript_chunked`, `test_labels_preserved` |
| P3 model (#32) | When the caller has exactly one known car, add its model to every `kb_search` query (`bridge.py:1435-1440`) and add the instruction line "When the caller says 'my car', they mean their <model>." (`contact_context/personal.py:171-172`). Two or more cars: unchanged (the AI asks which). Then check the 10 Dec recording to confirm the cause. | `bridge.py`, `personal.py` | `test_single_car_model_added_to_query`, `test_two_cars_query_unchanged` |
| P4 optional | Point the phone's knowledge port at the merged CRM FAQ + pgvector port (`main.py:1059/1093`) so phone answers match chat answers; measure the added latency on a rehearsal call before enabling (`PHONE_KB_MERGED_ENABLED`). | `router.py:2279`, `main.py` | port-selection test |

---

## Phase 6: Needs Proton, Meta or a connected page

| Item | What it needs | Plan once unblocked |
|---|---|---|
| E1 WhatsApp ladder reminders and several numbers (A6, #12, #13) | Meta approval of a `ladder_reminder` template (Devoteam submits through Twilio Content API); PIC and dealer WhatsApp numbers (A20) | `pic_whatsapp` → list with back-compatible parsing (`pic_store.py:42`, `pic_registry.py:27`, `pic_admin_router.py:95,230`, drawers in 0101); WhatsApp numbers per dealer role; ladder step `channels: ["email","whatsapp"]` (`escalation_policy.py:40-41,54,144-146`) and a WhatsApp branch in `escalation_ladder.py:403-438` using the approved template; `notify_targets` also WhatsApps PICs when their number is set. Roll out with `ESCALATION_POLICY_DRY_RUN=true` first. |
| E2 Facebook replies outside the CRM (A16, #34) | A Facebook page connected to proton | Test whether Chatwoot imports the page's own replies ("echo") as outgoing messages; if yes, mark the case answered (`answered_outside_crm`) and stop SLA reminders; if not, document the limit for Proton. |
| E3 Master and child cases (A17, #33) | Proton accepts the proposal | Write the proposal first (one page: master is the source of truth; closing it closes the children; children don't count in reports). Build: `parent_case_id` attribute, "Link as child" action, parent panel listing children, cascade resolve endpoint + webhook, cycle check, report exclusion. L. |
| E4 Historical cases (A18, A22, #29) | 1 to 2 sample cases from Proton, and their choice on history vs fresh start | Adapter under `deploy/scripts/import_cases/` reusing `seed_demo_data/client.py:create_case` (693-801) and `backdate.py`; import into a dedicated API inbox with automations off (bot, SLA, duplicate detection, categorise); never a WhatsApp inbox. |
| E5 Customer 360 data (#6) | Which system holds vehicle/owner/service data and whether the CRM can read it | Spike the named system's API, then a read-only adapter behind the existing 0099 DMS card. |
| E6 Case ID format (A19, #2) | The format | A `case_ref` attribute generated on `conversation_created` (agent), shown in the header, Cases page and emails; `[CASE-n]` stays the numeric reply-matching token. |
| E7 Reports (A24, #40) | Requirements and visual preferences | Plan after the requirements arrive; data is already in BigQuery. |
| E8 Dealer routing (A21, #20) | Customer/vehicle-to-dealer mapping data | Pre-select the dealer in the Escalate dialog from the mapping; optionally let the AI ask the customer on low and medium priority cases. |

## Proton actions and what they unblock

| Action | Unblocks |
|---|---|
| A19 Case ID format | E6 |
| A20 PIC and dealer contacts incl. WhatsApp numbers | E1, and real recipients in Phase 1/2 emails |
| A21 Customer-to-dealer mapping | E8 |
| A22 1 to 2 sample historical cases | E4 |
| A23 Ladder timer format | Q9 |
| A24 Reporting requirements | E7 |
| Open: DMS / data source | E5 |
| Open: master/child accepted? | E3 |
| Open: form requests in CRM or email form | future AI form filling |

## Deploy cadence

- Each phase: backend hunks via `proton_deploy_backend_patch.sh NAME=<phase>` (`--dry-run`, `--apply`, `--rollback`; roll back in reverse order), flags handed to Yuda, then a Chatwoot image `proton-rcNN` from Cloud Build when fork patches changed (rollback = previous tag).
- After each deploy: the phase's e2e specs, a manual rehearsal on a test case, the tracker sheet's Fix plan tab updated through Chrome, and a memory note with flags and rollback paths.
- After Monday's run-through: restore the escalation ladder and recipients staged for the demo, then do FIX-85 (sign out all sessions, rotate the webhook token).
