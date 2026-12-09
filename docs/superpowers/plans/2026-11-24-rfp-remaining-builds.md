# Proton RFP remaining builds Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the twelve RFP 2026_028 items that still need building (DMS/TSP integration excluded), so every one of them can be re-tested to Pass on the proton tenant.

**Architecture:** Each item is a small, flag-gated change on the existing seams: routing (`features/routing`), the phone handoff (`features/chat/phone` + `features/chat/router.py` dial-status webhooks), metrics (`features/metrics`), the agent lifecycle (`agent/app/services/lifecycle.py`), and new Chatwoot fork patches `0102`–`0106`. Nothing is rebuilt; the call queue reuses the existing fan-out, voicemail ingest and prompt wording, and every new flag defaults off and is switched on for proton in Task 16.

**Tech Stack:** Python 3.12 / FastAPI / SQLAlchemy async (backend), FastAPI agent service, Twilio Voice TwiML, BigQuery views, Vue 3 fork patches on Chatwoot v4.15.1.

**Spec:** `docs/analysis/2026-08-08-rfp-2026_028-gap-analysis.md` (requirement text and evidence) + the tracker sheet "Proton CRM Module Test Tracker" (`1mqZphjnBxU4BYUCwc0Nu-Lf0yYbqGEV590Oo_76uqDU`, tabs *RFP mapping*, *Fix plan*, *Reports*, *Voice & Phone*). The gap list it implements is items 1–9 of the 24 Nov compliance review, plus items 10–12 added on 24 Nov after Proton confirmed WhatsApp calls and voice notes for production:

| Item | RFP refs | Task(s) |
|---|---|---|
| 1 Auto-assignment ignores inbox membership | 3.1.6, 4.16 | 1 |
| 2 Phone call queue | 4.63, 4.64, 4.66, B-IVR-08/09, C1-02/03, FIX-60 | 2, 3, 5 |
| 3 Phone after-hours message + voicemail-to-case | 3.1.4, B-IVR-03, FIX-31 | 4 |
| 4 Tamil outbound + four languages on calls | 4.3, 4.26, FIX-13, FIX-21 | 10 |
| 5 Power BI live connection | 4.55, FIX-12 | 11 |
| 6 Email failure / invalid-address alerts | 4.39, CONV-031 | 8 |
| 7 AI vs human reporting | 4.56, REP-019 | 6 |
| 8 Customer card pop-up | 3.3.2, 4.44–4.46, C360-008 | 7 |
| 9 Satisfaction survey on social | B-SM-08 | 9 |
| 10 WhatsApp calls through Twilio (customer calls in, agent calls out) | 2.1.2 ("voice chat"), 4.5, 4.6, 4.7 | 12, 13 |
| 11 Agent understands WhatsApp voice notes, photos and videos | 2.1.2, 4.20, 4.5.1 | 14 |
| 12 WhatsApp alerts to PICs and dealers delivered outside the 24-hour window (approved templates) | 3.2.2, 4.33, 4.36, B-WA-17 | 15 |
| 13 Twilio bills recording storage for every call, forever (added 6 Dec) | cost; 4.84 retention stays in GCS | 17 |

## Revision 2026-12-06: scope and build order

Nothing in this plan was built before 6 Dec. The 27 Nov cost run-through and the user's 6 Dec decisions change it as follows.

**Scope changes**
- **Task 13 (agent calls a customer on WhatsApp): out of scope.** The customer always starts every call and chat (27 Nov). Do not build it.
- **Task 12 (customer calls in on WhatsApp): out of scope** (user, 6 Dec). There are no WhatsApp calls at all. Voice is the phone line only, connected to Proton's own carrier over **SIP trunking** (Twilio BYOC).
- **Task 15 (templates): trimmed.**
  - Keep `pic_alert`, `dealer_alert`, `sla_alert` and `agent_unavailable_alert`.
  - Drop `case_update` and `call_permission`, and drop the `agent/app/services/lifecycle.py` change and its test `test_case_update_uses_template_only_when_window_closed`. Nothing is sent to customers as a template.
- **New Task 17:** after a call recording is safely archived in GCS, delete Twilio's copy, and clear out the recordings already sitting on Twilio. Twilio's one-time recording charge (USD 0.0025/min) stays; the monthly storage charge goes. The GCS copy stays the 7-year record (RFP 4.84), and its lifecycle is untouched.
- **Not yet planned (from 27 Nov):**
  - **Dealer WhatsApp reminders at 2 h and 4 h with no reply.** The ladder (`escalation_ladder.py`) is email/phone only, and dealers have no WhatsApp number in `DealerStore`. It needs its own task after Task 15.
  - **Marketing WhatsApp (about 18,000 a month) and email marketing.** Build them only if Proton wants these in the CRM.
  - **SIP trunking (BYOC) for the phone line.** This is the chosen voice route (6 Dec). It is mostly Twilio configuration: a BYOC trunk plus the existing `/voice/phone/incoming` Voice URL. Plan it once Proton/TM confirm the SIP line details (SIP or IP-PBX, IPs or credentials, number format).

**Build order**

| Wave | Tasks | Why this order |
|---|---|---|
| 1 | **17** | Cost stops growing with every call. Backend only, so it ships on its own with a backend rebuild, not waiting for rc25. |
| 2 | 1, then 2 → 3 → 5, then 4 | Routing and the call queue are the largest failing RFP rows; Task 4 builds on the queue's no-answer path. The RSA number is needed only at deploy. |
| 3 | 14, then 6, 7, 8, 9 | Media understanding (confirmed 27 Nov, 4 media per chat, PDFs in scope), then reporting and CRM items. All are independent of each other. |
| 4 | 15 (trimmed) | Templates need Meta approval, which runs in parallel with the deploy. |
| 5 | 10, 11 | Each needs something from Proton: a Tamil reviewer for Task 10, and a Power BI workspace for Task 11. |
| — | 16 | rc25 deploy and re-test of waves 2–5. |

## Global Constraints

- Work on branch `dev-yuda`. Never merge to `main`. Never push unless asked.
- Every new behaviour sits behind a flag that **defaults off**; the flag goes in `backend/apps/backend/src/chatbot/platform/config.py` (backend) or `agent/app/config.py` (agent) **and** in `deploy/tenants/example.env`, with names matching verbatim.
- Background tasks and webhook handlers never raise for expected "nothing to do" cases; log and skip (repo CLAUDE.md invariant).
- A Twilio webhook must always answer valid TwiML on a live call; never a bare 200 or a 500.
- Every Twilio webhook verifies `X-Twilio-Signature` against `twilio_webhook_base_url + path` **without** a query string. A new stage gets its own path, never a `?stage=` parameter.
- Spoken prompts reuse `phone/ivr_prompts.py` wording (Appendix B, already verbatim). English first, then Bahasa Melayu.
- Fork patches: next free numbers are `0102`–`0106`; content tests live in `deploy/chatwoot-fork/tests/test_<name>_patch.py` and the chain is checked with `sh deploy/chatwoot-fork/tests/simulate_patch_chain.sh <file>`.
- No customer PII in logs: phone numbers go through `voicemail_ingest.mask_phone`, email recipients through the existing `mask_recipient`.
- Prod env edits, IAM changes and deploys are run **by the user** (auto mode blocks them); tasks produce scripts and runbook steps, not live changes.
- Plain-language copy in any UI string: no env names, no "API", no "webhook".

Test commands used below:
- Backend: `cd backend/apps/backend && uv run pytest <path> -q`
- Agent: `cd agent && pytest <path> -q`
- Fork: `cd deploy/chatwoot-fork && python3 -m pytest tests/<file> -q && sh tests/simulate_patch_chain.sh <changed file>`

## Review Focus

1. **A caller hangs up while on hold music** (not during a ring). Expect the queue visit to close as `abandoned` via the status callback, not to linger as "in queue" or count as answered. Pinned in Task 2 (`test_status_callback_closes_open_visit_as_abandoned`).
2. **Every agent who is online is not a member of the inbox** (Komang's case inverted). Expect no assignment to a non-member; fall back to the team assignment exactly as when nobody is online, never "assign anyway". Pinned in Task 1 (`test_no_member_online_returns_none`).
3. **An urgent (breakdown/accident) call after hours.** Expect it to ring available agents and then the RSA line, never the after-hours voicemail. Pinned in Task 4 (`test_urgent_call_after_hours_skips_voicemail`).
4. **Twilio redelivers the same queue retry or status callback.** Expect no second attempt count, no second voicemail note, no double "abandoned". Pinned in Task 2 (`test_close_is_idempotent`) and Task 3 (`test_retry_redelivery_does_not_double_count`).
5. **Customer pop-up for a viewer without `pii.view` or outside their data scope.** Expect the card to show the masked number and only in-scope rows (it must use the same search route, not a new unmasked one). Pinned in Task 7 (`test_card_uses_customer360_search_route_only`).
6. **An agent calls a WhatsApp customer who never gave call permission.** Meta refuses the call, and repeated refused attempts can get the business number's calling switched off. Expect the CRM to block the call before dialling and offer "ask for permission" instead. Pinned in Task 13 (`test_no_permission_blocks_dial_before_twilio`).
7. **A customer sends a long video or several voice notes in one burst.** Expect one note per message, an "attachment too large to read" note for anything over the budget, and never a failed or missing AI reply. Pinned in Task 14 (`test_oversize_video_posts_skip_note`, `test_burst_posts_one_note_per_message`).
8. **Two Twilio recordings on one call** (for example the AI call recording plus a voicemail `<Record>`). Both archive to `<date>/<CallSid>.mp3`, so the second overwrites the first in GCS. Expect the first recording's Twilio copy to be **kept**: deletion requires the archived object's `recording_sid` metadata to equal the recording being deleted. Pinned in Task 17 (`test_metadata_sid_mismatch_keeps_twilio_copy`, `test_backfill_legacy_call_with_two_recordings_is_ambiguous`).
9. **Twilio redelivers the `completed` recording callback after we already deleted its copy.** Expect the download to fail, nothing in GCS to be overwritten or emptied, and no error beyond a log line. Pinned in Task 17 (`test_redelivery_after_delete_leaves_archive_untouched`).
10. **The GCS upload reports success but the object is missing or truncated.** Expect the Twilio copy to be kept. Deletion re-reads the object and needs a size equal to the downloaded bytes. Pinned in Task 17 (`test_size_mismatch_keeps_twilio_copy`, `test_missing_object_keeps_twilio_copy`).

---

### Task 1: Only auto-assign agents who can open the conversation (item 1)

**Files:**
- Modify: `backend/apps/backend/src/chatbot/features/routing/presence.py` (add `role` to `AgentRecord`; add `fetch_inbox_member_ids`)
- Modify: `backend/apps/backend/src/chatbot/features/routing/service.py:220` (`pick_agent`)
- Modify: `backend/apps/backend/src/chatbot/features/routing/assigner.py:58` (add `resolve_inbox_id`)
- Modify: callers `features/routing/sweeper.py:208`, `features/routing/router.py:351`, `features/chat/adapters/chatwoot.py:203`
- Modify: `backend/apps/backend/src/chatbot/features/chat/phone/agent_client_resolver.py` (`_fanout_target`) and `features/chat/router.py` `_fanout_identities`
- Modify: `platform/config.py`, `deploy/tenants/example.env`
- Test: `backend/apps/backend/src/chatbot/features/routing/test_inbox_membership.py`

**Interfaces:**
- Produces: `AgentRecord.role: str = "agent"` (from `/agents` item `role`; `"administrator"` or `"agent"`).
- Produces: `PresenceFetcher.fetch_inbox_member_ids(inbox_id: int) -> set[int] | None`. It calls `GET /inbox_members/{inbox_id}` and reads `payload[*].id`. It returns `None` on any failure (fail-open) and caches each inbox for `routing_inbox_members_cache_seconds`.
- Produces: `RoutingService.pick_agent(conv_channel: str, inbox_id: int | None = None) -> int | None`.
- Produces: `RoutingAssigner.resolve_inbox_id(conversation_id: int) -> int | None`.
- Settings: `routing_inbox_membership_enabled: bool = False`, `routing_inbox_members_cache_seconds: int = 60`.

Rule: when the flag is on and `inbox_id` is given, an online agent is a candidate only if `role == "administrator"` or their id is in the member set. A `None` member set (the fetch failed) keeps today's behaviour, and the failure is logged as `routing_inbox_members_unavailable`.

- [x] **Step 1: Write the failing tests** in `test_inbox_membership.py`, using the existing fakes from `test_routing_fairshare.py`:
  - `test_skips_online_agent_not_in_inbox`: agents `[(1,"online","agent"), (2,"online","agent")]`, members `{2}` → `pick_agent("web", inbox_id=1) == 2`.
  - `test_administrator_counts_without_membership`: agents `[(7,"online","administrator")]`, members `set()` → `== 7`.
  - `test_no_member_online_returns_none`: agents `[(1,"online","agent")]`, members `{9}` → `is None`.
  - `test_member_fetch_failure_fails_open`: members `None` → returns `1`.
  - `test_flag_off_or_no_inbox_id_is_unchanged`: flag off with members `{9}` → `1`; flag on with `inbox_id=None` → `1`.
  - `test_fanout_identities_exclude_non_members`: phone fan-out for a conversation in inbox 3 with members `{2}` rings only agent 2's softphone identity.
  - `test_member_ids_cached_within_ttl`: two calls within 60 s → one HTTP request (respx call count `== 1`).
- [x] **Step 2: Run them and see them fail.** Run `uv run pytest src/chatbot/features/routing/test_inbox_membership.py -q`. Expected: FAIL (`unexpected keyword argument 'inbox_id'`).
- [x] **Step 3: Implement.** Apply the membership filter to `online` *before* tiering, so all three tiers see the same filtered set. Callers:
  - The sweeper and `/routing/assign` get `inbox_id` from `assigner.resolve_inbox_id`.
  - The chat adapter reads the conversation's `inbox_id` (`GET /conversations/{id}`), falling back to `settings.chatwoot_inbox_id`.
  - The phone fan-out filters identities with the conversation's inbox, so it gets the same rule.
- [x] **Step 4: Run the new tests and the routing suite.** Run `uv run pytest src/chatbot/features/routing src/chatbot/features/chat/phone -q`. Expected: PASS, with no change to existing tests.
- [x] **Step 5: Commit.** `git commit -m "fix(routing): only auto-assign agents who are members of the conversation's inbox"`

### Task 2: Call queue store, hang-up tracking and queue KPIs (item 2, data half)

**Files:**
- Create: `backend/apps/backend/src/chatbot/features/chat/phone/call_queue.py`
- Modify: `features/chat/router.py` (new route `/webhooks/phone/queue/status`; close visits in `phone_dial_status_webhook`)
- Modify: `features/metrics/insights_router.py` (`/metrics/callcenter` gains a `queue` block)
- Modify: `platform/config.py`, `deploy/tenants/example.env`, and `main.py` wiring (next to `build_abandon_store`)
- Test: `features/chat/phone/test_call_queue.py`, `features/metrics/test_callcenter_queue_block.py`

**Interfaces:**
- Produces: `CallQueueStore` (SQLAlchemy async, table `call_queue_visits`: `call_sid` PK, `entered_at`, `attempts`, `last_attempt_at` nullable, `urgent`, `outcome` nullable, `ended_at` nullable, `answered_after_seconds` nullable). Methods:
  - `enter(call_sid: str, *, urgent: bool, now: datetime | None = None) -> QueueVisit`. Idempotent: a second call returns the existing row.
  - `bump_attempt(call_sid: str, now=None) -> int`. It is a no-op that returns the current count when `last_attempt_at` is under 5 s old (a Twilio redelivery).
  - `close(call_sid: str, outcome: Literal["answered","abandoned","voicemail","timeout"], now=None) -> bool`. Returns False if the visit was already closed.
  - `get(call_sid) -> QueueVisit | None`
  - `daily_stats(start: date, end: date) -> list[dict]`. Keys: `day`, `offered`, `answered`, `answered_within_target`, `abandoned`, `voicemail`, `avg_queue_seconds`, `max_queue_seconds`.
- Produces: `build_call_queue_store(url: str, timezone: str) -> CallQueueStore`. When `phone_queue_database_url` is empty, it reuses `call_abandon_database_url`.
- Settings: `phone_queue_enabled: bool = False`, `phone_queue_database_url: str = ""`, `phone_queue_hold_seconds: int = 20`, `phone_queue_max_wait_seconds: int = 180`, `phone_queue_answer_target_seconds: int = 20` (B-IVR-09).
- Answered time = `close("answered")` time minus `entered_at`. **Final review C1 (6 Dec):** with `PHONE_QUEUE_ENABLED` on, the visit opens when the handoff FIRST rings (`entered_at` = ring start, the caller-leg status callback set at the same moment), not when the caller enters the hold queue after an unanswered ring. So every handoff that rings counts as offered, and a call answered on its first ring counts as answered with its real ring wait (pick-up = dial-status time minus `DialCallDuration`). Later laps reuse the same visit, so the wait always runs from the first ring. A visit still open after `phone_queue_max_wait_seconds + 120` counts as `abandoned` in `daily_stats`, without a write.

- [x] **Step 1: Write the failing tests:**
  - `test_enter_is_idempotent` (two `enter` → one row, `attempts == 0`).
  - `test_close_is_idempotent` (second `close` returns False and does not change the outcome).
  - `test_daily_stats_counts_answered_within_target`: answered at 15 s and at 40 s with a 20 s target → `answered == 2`, `answered_within_target == 1`.
  - `test_stale_open_visit_counts_abandoned`.
  - `test_status_callback_closes_open_visit_as_abandoned`: POST signed `CallStatus=completed` to `/webhooks/phone/queue/status` for an open visit → outcome `abandoned`. For an already answered visit → unchanged.
  - `test_status_callback_rejects_bad_signature` (401).
  - `test_completed_dial_closes_visit_answered`: the existing dial-status `completed` branch closes an open visit as `answered`.
  - `test_callcenter_includes_queue_block`: `/metrics/callcenter?from&to` returns `queue` rows when the store is wired, and omits the block when it isn't.
- [x] **Step 2: Run and see them fail.** Run `uv run pytest src/chatbot/features/chat/phone/test_call_queue.py src/chatbot/features/metrics/test_callcenter_queue_block.py -q`. Expected: FAIL (module not found).
- [x] **Step 3: Implement.** Follow `abandon_store.py`'s shape: its own `DeclarativeBase`, `init()` creates the table, and the timezone is used for `day`. Register the status route only when `phone_queue_enabled`. It authenticates exactly like `/webhooks/phone/dial-status` and answers `<Response/>`.
- [x] **Step 4: Run and see them pass.** Same command, expected PASS. Then run `uv run pytest src/chatbot/features/chat -q`, expected PASS.
- [x] **Step 5: Commit.** `git commit -m "feat(phone): call queue visits, hang-up tracking and queue KPIs (RFP 4.63/4.66, B-IVR-09)"`

### Task 3: Hold the caller and keep ringing, instead of hanging up (item 2, caller half)

**Files:**
- Modify: `features/chat/phone/handoff_target.py` (add `queue_hold_twiml`; lift `_within_business_hours` to a module function)
- Modify: `features/chat/router.py`. Three changes:
  - the unanswered branch of `phone_dial_status_webhook` (~line 2470) enters the queue instead of apologising;
  - new route `/webhooks/phone/queue/retry`;
  - the fan-out "nobody available" branch also enters the queue.
- Modify: `features/chat/phone/bridge.py:1532`. When `target is None` and the queue is on and it is within business hours, redirect the call into the queue instead of returning `"ticket_created"`.
- Test: `features/chat/phone/test_queue_loop.py`

**Interfaces:**
- Consumes: `CallQueueStore` (Task 2), `call_control.set_status_callback(call_sid, url) -> bool`, `fanout_twiml(...)`, `ivr_prompts.QUEUE_BUSY_EN / QUEUE_BUSY_MS`, `settings.phone_hold_media_url`.
- Produces: `queue_hold_twiml(settings: Settings, retry_url: str) -> str`. The TwiML speaks `QUEUE_BUSY_EN`, then `QUEUE_BUSY_MS` (voices `GOOGLE_VOICE_EN_US`/`GOOGLE_VOICE_MS_MY`), then `<Play>` the hold media, then `<Redirect method="POST">` to the retry URL. The hold length is capped by `phone_queue_hold_seconds`: use `<Pause>` padding when the media is shorter, and `loop="1"`.
- Produces: `async def within_business_hours(settings: Settings, log_port) -> bool` (same fail-open behaviour as today's method; the method now calls it).
- Retry route behaviour:
  1. `bump_attempt`.
  2. If elapsed ≥ `phone_queue_max_wait_seconds`, close as `timeout`. Then:
     - an urgent visit with `phone_ivr_rsa_number` set is dialled to the RSA line (`dial_twiml` with a `pstn` target);
     - otherwise, return Task 4's voicemail TwiML (reason `no_answer`) when voicemail is on;
     - otherwise, today's apology TwiML.
  3. Otherwise, ring the fan-out identities (Task 1 rule) with `action` = the **final** dial-status URL and timeout `phone_fanout_ring_timeout_seconds`.
  4. If nobody is available, return `queue_hold_twiml` again.
- The unanswered final branch:
  - flag on and (in hours **or** urgent): `enter(urgent=<conversation priority == "urgent">)`, `set_status_callback(call_sid, <base>/webhooks/phone/queue/status)`, then return `queue_hold_twiml`;
  - flag off: byte-identical to today.

- [x] **Step 1: Write the failing tests:**
  - `test_unanswered_enters_queue_and_plays_busy_prompt`: the TwiML contains the `QUEUE_BUSY_EN` text, `<Play>` of `phone_hold_media_url`, and `<Redirect` to `/webhooks/phone/queue/retry`. The store has an open visit, and `set_status_callback` was awaited once.
  - `test_flag_off_unanswered_is_unchanged`: the response equals today's `fallback_twiml` apology.
  - `test_retry_rings_available_agents_with_final_action`: the response contains `<Client>` nouns and `action="…/webhooks/phone/dial-status"`.
  - `test_retry_after_max_wait_goes_to_voicemail`: elapsed 181 s → `<Record`, visit outcome `timeout`.
  - `test_retry_redelivery_does_not_double_count`: two retries for the same `CallSid` within 1 s → `attempts == 1`. Debounce on `entered_at` + attempt timestamp; store `last_attempt_at`.
  - `test_bridge_no_target_in_hours_redirects_into_queue`: `resolve()` returns None, queue on, in hours → `call_control.redirect` receives `queue_hold_twiml`.
  - `test_out_of_hours_does_not_queue`: `within_business_hours` False and not urgent → no visit; the after-hours path in Task 4 takes over.
  - `test_urgent_timeout_dials_rsa_line`: an urgent visit past max wait with `phone_ivr_rsa_number="+60300000000"` → `<Number>+60300000000</Number>`.
- [x] **Step 2: Run and see them fail.** Run `uv run pytest src/chatbot/features/chat/phone/test_queue_loop.py -q`, expected FAIL.
- [x] **Step 3: Implement** the interfaces above. Keep every new await under the existing `_HOLD_HOOK_TIMEOUT_SECONDS`-style caps, so the webhook answers inside Twilio's 15 s.
- [x] **Step 4: Run and see them pass.** Run that file, then `uv run pytest src/chatbot/features/chat -q`, expected PASS.
- [x] **Step 5: Commit.** `git commit -m "feat(phone): hold the caller with the busy prompt and keep ringing agents (B-IVR-08, FIX-60)"`

### Task 4: Voicemail and after-hours on the AI phone path (item 3)

**Files:**
- Modify: `features/chat/phone/ivr_router.py`. Add `voicemail_only: bool = False` to `IvrRoutes.__init__`; when True, register only `ivr.PATH_VOICEMAIL`.
- Modify: `features/chat/router.py` (~line 690). When `phone_voicemail_ingest_enabled` is on and `phone_dtmf_menu_enabled` is off, build `IvrRoutes(..., voicemail_only=True)`.
- Modify: `features/chat/phone/after_hours.py`. Add `ai_path_after_hours_twiml(settings, base, lang, urgent: bool) -> str | None`.
- Modify: `features/chat/router.py` (the queue-entry decision from Task 3) and `bridge.py` (the no-target branch).
- Modify: `platform/config.py` comments for `phone_after_hours_enabled` / `phone_voicemail_ingest_enabled`. They are no longer "only reachable with the menu".
- Test: `features/chat/phone/test_ai_path_after_hours.py`

**Interfaces:**
- Consumes: `ivr.voicemail_twiml(settings, base, lang, cat, reason)`, `ingest_voicemail(...)` (unchanged), `within_business_hours` (Task 3), `settings.phone_rsa_after_hours_bypass`, `settings.phone_ivr_rsa_number`.
- `ai_path_after_hours_twiml` returns `None` when either flag is off (the caller keeps today's behaviour). Otherwise:
  - **Urgent:** if `phone_rsa_after_hours_bypass` is on, return `None` and the normal ring and queue run (Task 3 queues urgent calls at any hour, and its timeout step dials the RSA line).
  - **Not urgent:** speak the after-hours message (caller language first, then the other), then `voicemail_twiml(..., cat="unselected", reason="after_hours")`.
- `lang` comes from the call's detected language when the bridge has one, else `"en"`.

- [x] **Step 1: Write the failing tests:**
  - `test_after_hours_non_urgent_gets_message_then_voicemail`: the TwiML contains `AFTER_HOURS_EN`, `AFTER_HOURS_MS` and `<Record action="…/voice/phone/ivr/voicemail?lang=en&cat=unselected&reason=after_hours"`.
  - `test_urgent_call_after_hours_skips_voicemail`: the result is `None`, and the unanswered branch enters the queue (visit `urgent=True`) instead of speaking the after-hours message.
  - `test_voicemail_route_registered_without_menu`: menu off and ingest on → POST `/voice/phone/ivr/voicemail` (signed) returns goodbye TwiML and schedules `ingest_voicemail` once; `/voice/phone/ivr/menu` returns 404.
  - `test_flags_off_unchanged`: both off → incoming and handoff TwiML are byte-identical to before.
- [x] **Step 2: Run and see them fail.** Run `uv run pytest src/chatbot/features/chat/phone/test_ai_path_after_hours.py -q`, expected FAIL.
- [x] **Step 3: Implement** per the interfaces.
- [x] **Step 4: Run and see them pass.** Run that file, then the IVR suites `uv run pytest src/chatbot/features/chat/phone -q`, expected PASS.
- [x] **Step 5: Commit.** `git commit -m "feat(phone): after-hours message and voicemail-to-case on the AI phone path (RFP 3.1.4, B-IVR-03)"`

### Task 5: Call queue KPIs on the reports (item 2, report half)

**Files:**
- Create: `deploy/chatwoot-fork/patches/0102-call-queue-kpis.patch`. It adds `app/javascript/dashboard/routes/dashboard/settings/reports/components/proton/ProtonCallQueueSection.vue`, and mounts it where `ProtonCallCentrePlaceholder` is mounted (patch `0034`). The placeholder stays for the KPIs that are still missing.
- Modify: `0044-weekly-report.patch` only if the weekly call section lists abandon rate. In that case add "Answered within 20 s" next to it, via a follow-up hunk in `0102`, not by editing `0044`.
- Test: `deploy/chatwoot-fork/tests/test_call_queue_kpis_patch.py`

**Interfaces:**
- Consumes: the `/metrics/callcenter` `queue` block (Task 2) through the existing `protonMetrics.js` call-centre getter.
- Cards: **Calls offered**, **Answered within 20 seconds** (as %), **Abandoned in queue** (as %), **Average wait**, **Longest wait**, **Sent to voicemail**. Each card carries a one-line definition. When the block is absent, show "Queue figures start once call queueing is switched on."

- [x] **Step 1: Write the failing test.** `test_queue_cards_and_definitions` asserts the six titles, `queue` block access, no `v-html`, and the empty-state sentence in the added lines.
- [x] **Step 2: Run and see it fail.** Run `python3 -m pytest tests/test_call_queue_kpis_patch.py -q`, expected FAIL (patch missing).
- [x] **Step 3: Write the patch.**
- [x] **Step 4: Run the test and the chain.** Run `python3 -m pytest tests/test_call_queue_kpis_patch.py -q && sh tests/simulate_patch_chain.sh ProtonCallQueueSection.vue`. Expected: PASS / `ok 0102-…`.
- [x] **Step 5: Commit.** `git commit -m "feat(fork): call queue KPIs on the call-centre report (patch 0102)"`

### Task 6: Show AI vs human, escalation reasons and AI satisfaction (item 7)

The fork section (patch `0083`) already renders all eight 4.56 titles. On 10 Nov (REP-019) three of them showed nothing on proton: **AI vs Human Handling**, **AI Escalation Reasons** and **AI Response Satisfaction**. This is a diagnose-then-fix task. Use superpowers:systematic-debugging.

**Files:**
- Investigate: `features/metrics/query_adapter.py:775` (`_fetch_ai_performance_sync`), `AI_PERFORMANCE_VIEWS`, `bigquery_schema.py` (`v_ai_vs_human`, `v_ai_escalation_reasons`, `v_csat_by_resolution`), and `0083`'s `ProtonAiPerformanceSection.vue` render conditions.
- Modify: whichever of those holds the cause.
- Test: `features/metrics/test_ai_performance_blocks.py` (backend) and/or `deploy/chatwoot-fork/tests/test_ai_performance_section.py` (extend).

- [ ] **Step 1: Collect evidence (user-run, read-only).** On the VM, run `docker logs proton-backend 2>&1 | grep metrics_view_query_failed | tail`. Then `bq query --nouse_legacy_sql 'SELECT COUNT(*) FROM \`lv-playground-genai.proton_crm.v_ai_vs_human\`'` for each of the three views. Record which case applies: a view error, empty rows, or rows that the UI hides.
- [x] **Step 2: Write a failing test for the cause you found.** Examples:
  - `test_ai_vs_human_block_present_when_view_has_rows`: fake client rows → `blocks["ai_vs_human"]` non-empty.
  - `test_section_renders_block_with_zero_ai_cases`: added lines must not gate the card on `ai_resolved > 0`.
  - `test_csat_by_resolution_key_mapped`: `AI_PERFORMANCE_VIEWS` maps the satisfaction key to `v_csat_by_resolution`.
- [x] **Step 3: Run and see it fail.** Run the relevant backend or fork command, expected FAIL.
- [x] **Step 4: Fix the cause.** If it is a BigQuery view definition, change `bigquery_schema.py`; `ensure_views` recreates the view on the next boot.
- [x] **Step 5: Run the suite.** Run `uv run pytest src/chatbot/features/metrics -q` (and the fork test). Expected: PASS.
- [x] **Step 6: Commit.** `git commit -m "fix(metrics): AI vs human, escalation reasons and AI satisfaction reach the Bot report (RFP 4.56)"`

### Task 7: Customer pop-up card on a new contact and on call accept (item 8)

**Files:**
- Create: `deploy/chatwoot-fork/patches/0103-customer-popup-card.patch`. It adds `app/javascript/dashboard/components/proton/ProtonCustomerPopCard.vue`, and hooks it into:
  - `composables/useProtonInboundAlerts.js` (patch `0057`), on a new inbound alert for a conversation assigned to the viewer or unassigned in one of their inboxes;
  - `composables/useProtonSoftphone.js` (patch `0069`), on **Accept**.
- Test: `deploy/chatwoot-fork/tests/test_customer_popup_card_patch.py`

**Interfaces:**
- Consumes: the existing `GET /admin/customer360/search?q=<phone or plate>` through `protonAdmin.js`'s Customer 360 getter. **Add no new route**, so data scope, PII masking and the `customer360.view` permission all apply unchanged.
- Card content (RFP 3.3.2):
  - customer name, mobile (as returned, so masked when the viewer lacks `pii.view`), vehicle number, vehicle model;
  - last three conversations (channel + date);
  - open roadside incidents count.
- Buttons **Open conversation** and **Dismiss**. The card auto-hides after 20 s, and one card is shown at a time (the newest replaces the old one). When there is no match: "New customer — no earlier contact found". The vehicle and service sections say "Available once the dealer system is connected" (DMS is excluded from this plan).
- Gated by the custom-feature key `customer_popup_card` (the existing switchboard pattern from patch `0084`/custom features), default off.

- [x] **Step 1: Write the failing tests:**
  - `test_card_uses_customer360_search_route_only`: the added lines call the existing getter, and contain no new `/admin/` path.
  - `test_triggers_on_inbound_alert_and_softphone_accept`.
  - `test_card_copy_and_no_raw_html`: the copy strings above are present, and there is no `v-html`.
  - `test_feature_gate_key`: `customer_popup_card` is present.
- [x] **Step 2: Run and see them fail.** Run `python3 -m pytest tests/test_customer_popup_card_patch.py -q`, expected FAIL.
- [x] **Step 3: Write the patch.** Register `customer_popup_card` in the backend custom-feature registry (`features/tenant_config`), with its test in that package.
- [x] **Step 4: Run the tests and the chain.** Run that test, then `sh tests/simulate_patch_chain.sh ProtonCustomerPopCard.vue`, `sh tests/simulate_patch_chain.sh useProtonInboundAlerts.js` and `sh tests/simulate_patch_chain.sh useProtonSoftphone.js`, then `uv run pytest src/chatbot/features/tenant_config -q`. Expected: all PASS / `ok`.
- [x] **Step 5: Commit.** `git commit -m "feat(fork): customer pop-up card on new contact and call accept (patch 0103, RFP 3.3.2/4.45)"`

### Task 8: Email delivery problems: block bad addresses, flag failures (item 6)

**Files:**
- Modify: `backend/apps/backend/src/chatbot/features/chat/pic_admin_router.py` (PUT `/pics/{department}` and the dealer PUT): validate every address.
- Modify: `features/chat/escalation_notifier.py:251` (`_record_delivery`). On `ok=False`, also stamp the conversation custom attribute `escalation_send_failed_at` (ISO UTC), never overwriting.
- Modify: `features/chat/escalation_ladder.py:206` (`describe_in_flight`). Each row gains `delivery_problem: Literal["bounced","send_failed"] | None`, taken from the custom attributes `escalation_bounced_at` (stamped by `agent/app/services/bounce_handler.py`) or `escalation_send_failed_at`.
- Create: `deploy/chatwoot-fork/patches/0104-escalation-delivery-warning.patch`. The Overview tab (patch `0101`) shows a red "Email not delivered" badge and the reason; the overview summary shows a count.
- Test: `features/chat/test_pic_address_validation.py`, `features/chat/test_in_flight_delivery_problem.py`, `deploy/chatwoot-fork/tests/test_escalation_delivery_warning_patch.py`

**Interfaces:**
- Produces: `validate_email_address(addr: str) -> str | None` in `pic_admin_router.py`. It returns an error message or `None`. Regex `^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$`, and it rejects addresses listed in `EMAIL_BLOCKED_RECIPIENTS`. Add no new dependency (no DNS lookup; real failures are caught by the bounce handler).
- A PUT with any invalid address returns 422 `{"detail": "<address>: <reason>"}` and writes nothing.

- [x] **Step 1: Write the failing tests:**
  - `test_put_pic_rejects_malformed_address` (`"pic@"` → 422, store unchanged).
  - `test_put_pic_rejects_blocked_address`.
  - `test_put_pic_accepts_valid_list`.
  - `test_send_failure_stamps_attribute_once`.
  - `test_in_flight_reports_bounced_and_send_failed`.
  - The fork test asserts the badge text "Email not delivered" and no `v-html`.
- [x] **Step 2: Run and see them fail.** Run `uv run pytest src/chatbot/features/chat/test_pic_address_validation.py src/chatbot/features/chat/test_in_flight_delivery_problem.py -q`, expected FAIL.
- [x] **Step 3: Implement**, plus write the patch.
- [x] **Step 4: Run the tests and the chain.** Run the backend files above, `python3 -m pytest tests/test_escalation_delivery_warning_patch.py -q`, and `sh tests/simulate_patch_chain.sh ProtonEscalationRouting`. Expected: PASS.
- [x] **Step 5: Commit.** `git commit -m "feat(escalation): reject bad addresses and flag undelivered escalation email (RFP 4.39)"`
- [ ] **Step 6: Live check (in Task 16's re-test).** Run CONV-031: reply from inbox 5 to `nobody@<unregistered domain>.invalid`. Expect the bounce note on the case within 10 minutes, and the badge on Overview. Confirm `BOUNCE_HANDLING_ENABLED=true` on the proton agent first.

### Task 9: Satisfaction survey on Messenger and Instagram (item 9)

**Files:**
- Modify: `agent/app/services/lifecycle.py:536` (`on_human_resolved`)
- Modify: `agent/app/config.py`, `deploy/tenants/example.env`
- Test: `agent/tests/test_lifecycle_social_survey.py`

**Interfaces:**
- Consumes: `_inbox_channel(inbox_id) -> str | None` (existing).
- Setting: `lifecycle_social_window_hours: int = 23`. Meta's standard reply window is 24 h; one hour of margin.
- Rule: for `Channel::FacebookPage` and `Channel::Instagram`, post the survey only if the last *incoming* message is younger than the window. The time comes from `payload["messages"]` when present, else from `last_activity_at`. Otherwise skip, logging `lifecycle_survey_skipped_outside_social_window`, and close quietly. Every other channel is unchanged.

- [x] **Step 1: Write the failing tests:**
  - `test_facebook_resolve_inside_window_posts_survey`
  - `test_instagram_resolve_outside_window_skips_and_closes`
  - `test_whatsapp_unchanged_by_window`
- [x] **Step 2: Run and see them fail.** Run `cd agent && pytest tests/test_lifecycle_social_survey.py -q`, expected FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the tests and the suite.** Run `pytest tests/test_lifecycle_social_survey.py -q && pytest -q`, expected PASS.
- [x] **Step 5: Commit.** `git commit -m "feat(lifecycle): agent survey on Messenger/Instagram within Meta's reply window (B-SM-08)"`
- Live proof waits on FIX-45 (Proton grants Meta page admin access). Record it as Blocked, not Pass, until then.

### Task 10: Tamil replies and four-language calls (item 4)

The code is built and gated (`translation_outbound_tamil_enabled`, `translate_router.py:27`). What is missing is evidence good enough to switch it on, plus proof on real calls.

**Files:**
- Create: `backend/apps/backend/src/chatbot/features/chat/fixtures/calibration_sets/translation_ta.json`. It holds 30 agent replies (EN and BM sources, Proton service wording: warranty, service booking, roadside, complaint acknowledgement), with `id`, `source_lang`, `text`, and empty `reference_ta`.
- Create: `backend/apps/backend/scripts/translation_ta_eval.py`. It runs the real `/assist/translate` path for each row against live Gemini (credentials from the environment) and writes a CSV with columns `id, source, machine_ta, reviewer_score(1-5), reviewer_note`.
- Create: `docs/testing/2026-11-24-four-language-call-script.md`. It holds 4 languages × 3 scenarios (warranty question, service booking handoff, breakdown), the expected AI behaviour, and where to read `phone_turn_timing` / `phone_call_timing`.
- Test: `features/chat/test_translation_ta_set.py` (schema only: 30 rows, unique ids, `source_lang` in `{"en","ms"}`).

- [x] **Step 1: Write the schema test and see it fail.** Run `uv run pytest src/chatbot/features/chat/test_translation_ta_set.py -q`, expected FAIL.
- [x] **Step 2: Add the set and the script.** The schema test should PASS. The script needs `--dry-run`, which prints the rows without calling Gemini.
- [x] **Step 3: Commit.** `git commit -m "test(translate): Tamil reply evaluation set and runner; four-language call script"`
- [ ] **Step 4 (user and Proton):** run the script, and a Tamil-speaking Proton reviewer scores the CSV. Switch-on bar: average ≥ 4.0 with no row scored 1. If it passes, the user sets `TRANSLATION_OUTBOUND_TAMIL_ENABLED=true` in Task 16.
- [ ] **Step 5 (user):** run the 12 calls from the script on the Proton number. Log Pass/Fail per call in the *Voice & Phone* tab (VOICE-002). Any wrong-language reply becomes its own systematic-debugging task with the timing logs attached. Don't fix it blind.

### Task 11: Power BI live connection (item 5)

The data side exists (`features/metrics/docs/power-bi-runbook.md`, `proton-crm.pbids`, views in `proton_crm`). What's missing is a read-only identity, a published report and a refresh schedule. The `.pbix` itself has to be built in Power BI Desktop, which runs only on Windows. Whoever does that step needs Proton's Power BI workspace and licence.

**Files:**
- Create: `scripts/ops/proton_powerbi_reader_2026-11-24.sh` (user-run).
  - Creates the service account `proton-powerbi-reader@lv-playground-genai.iam.gserviceaccount.com`.
  - Grants `roles/bigquery.dataViewer` on dataset `proton_crm` only and `roles/bigquery.jobUser` on the project.
  - Prints the key file path. Never prints the key itself.
  - Has a `--revoke` mode.
- Modify: `features/metrics/docs/power-bi-runbook.md`.
  - Add a "Proton go-live" section: the identity, the 19 views and which RFP 4.55 cut each serves (channel, division, trend, PIC, reopen rate, SLA), Import mode with a refresh 4×/day (matching `METRICS_SYNC` cadence), and the owner of the workspace.
  - Remove any step that uses a personal Google login.
- Test: `features/metrics/test_powerbi_pbids.py`: `proton-crm.pbids` names dataset `proton_crm` and project `lv-playground-genai`, and contains no credentials.

- [x] **Step 1: Write the pbids test and see it fail.** Run `uv run pytest src/chatbot/features/metrics/test_powerbi_pbids.py -q`. Expected FAIL if the file still points at a demo dataset; otherwise PASS, and move on.
- [x] **Step 2: Fix the `.pbids`** if needed, and write the script and the runbook section.
- [x] **Step 3: Commit.** `git commit -m "ops(powerbi): read-only reader identity and Proton go-live runbook (RFP 4.55)"`
- [ ] **Step 4 (user, Proton, Windows owner):** run the script, hand the key to Proton through their secret channel, build and publish the report from the runbook, and set the refresh. Pass = REP rows for 4.55 show today's numbers in Proton's Power BI.

### Task 12: Customers call us on WhatsApp, answered by the AI phone line (item 10, incoming)

> **Out of scope (6 Dec revision).** There are no WhatsApp calls, and voice runs over the phone line through SIP trunking. Do not build it.

Twilio's WhatsApp business calling delivers a WhatsApp call to the sender's Voice URL like an ordinary call, with `From=whatsapp:+60…`. Point it at the existing `/voice/phone/incoming`, and the call gets the same treatment as a phone call: AI answer, caller lookup, handoff to the softphone, queue (Tasks 2–3), after-hours (Task 4), recording and transcript. Nothing about the call flow is rebuilt. The work is recognising the caller, labelling the call as a WhatsApp call, and reporting it separately.

`usable_caller_id` already turns `whatsapp:+60…` into `+60…`, but only by accident (the digits start with `60`). A non-Malaysian WhatsApp number would be refused. Make the parsing explicit and test it.

**Files:**
- Modify: `features/chat/phone/caller_context.py`.
  - Add `call_origin(raw_from: str) -> Literal["pstn", "whatsapp", "client", "unknown"]`.
  - `usable_caller_id` accepts `whatsapp:+<8–15 digits>` for any country.
  - Add the constant `SOURCE_WHATSAPP_CALL = "whatsapp_call"`.
- Modify: `features/chat/router.py::_caller_from_form`. When the flag is on, a `whatsapp` origin returns `(call_sid, phone, SOURCE_WHATSAPP_CALL)`.
- Modify: the phone ticket/conversation writer that `bridge.py` uses for the phone inbox.
  - Set the custom attribute `call_channel` (`phone` | `whatsapp`) and the label `whatsapp_call` on WhatsApp calls.
  - The conversation stays in the phone inbox, so call KPIs and the queue cover it.
- Modify: `features/chat/phone/call_queue.py::daily_stats` (Task 2). Add a `by_channel` split. The Task 5 KPI cards show "of which WhatsApp calls".
- Modify: `platform/config.py` + `deploy/tenants/example.env`: `phone_whatsapp_calls_enabled: bool = False`.
- Test: `features/chat/phone/test_whatsapp_calls.py`.

- [ ] **Step 0 (spike, no code; record the answers at the top of this task before Step 1).** Check Twilio's current WhatsApp business calling documentation for four things:
  - (a) the exact `From`/`To` format on an incoming WhatsApp call;
  - (b) whether `<Connect><Stream>` (Media Streams) and dual-channel recording work on a WhatsApp call;
  - (c) whether `<Dial><Client>` to the softphone works from a WhatsApp call leg;
  - (d) whether Malaysia is a supported country and the per-minute price.

  If (b) or (c) is "no", stop and bring it back to the user before building. The design depends on both.
- [ ] **Step 1: Write the failing tests.**
  - `test_call_origin_whatsapp`: `"whatsapp:+60123456789"` returns `"whatsapp"`; `"client:agent_3"` returns `"client"`; `"+60312345678"` returns `"pstn"`.
  - `test_whatsapp_from_any_country_is_trusted`: `"whatsapp:+6591234567"` returns `"+6591234567"`.
  - `test_whatsapp_call_tagged_on_conversation`: the label is `whatsapp_call` and `call_channel == "whatsapp"`.
  - `test_flag_off_whatsapp_call_unchanged`: with the flag off, the existing behaviour is byte-identical.
  - `test_pstn_call_unchanged`.
  - `test_queue_stats_split_by_channel`.

  Run `uv run pytest src/chatbot/features/chat/phone/test_whatsapp_calls.py -q`. Expected: FAIL.
- [ ] **Step 2: Implement.** Expected: PASS, and the whole `phone/` folder still passes.
- [ ] **Step 3: Commit.** `git commit -m "feat(phone): answer WhatsApp calls on the AI phone line (RFP 2.1.2 voice chat)"`
- [ ] **Step 4 (user).** In the Twilio console:
  - enable calling on the Proton WhatsApp sender;
  - set its Voice URL to `<twilio_webhook_base_url>/voice/phone/incoming` (POST);
  - set `PHONE_WHATSAPP_CALLS_ENABLED=true` in Task 16.

  Pass: a WhatsApp call from a test handset is greeted by name, handed to the softphone, recorded, and appears with the `whatsapp_call` label.

### Task 13: Agent calls a customer on WhatsApp from the CRM softphone (item 10, outgoing)

> **Out of scope (6 Dec revision).** Customers always start calls and chats, and agents never call out. Do not build it. The task is kept below only for the record.

Meta lets a business call a WhatsApp user only after that user has given **call permission**. The customer gives it either by accepting a permission request the business sends, or by calling the business first. Without permission the call is refused, and repeated refused attempts put the number's calling at risk. So the dial is gated on a stored permission, and the CRM offers to send the request instead.

The softphone today only receives calls. This task adds the first outgoing call, for WhatsApp only. Ordinary phone dial-out is not in scope.

**Files:**
- Create: `features/chat/phone/whatsapp_call_permission.py`. `WhatsAppCallPermissionStore` follows the SQL pattern of `abandon_store.py`.
  - Table `whatsapp_call_permissions`: `phone_e164` PK, `granted_at`, `expires_at`, `source` (`request_accepted` | `customer_called`).
  - Methods: `grant(phone, source, ttl)`, `is_granted(phone, now) -> bool`, `revoke(phone)`.
  - A WhatsApp call in from a number (Task 12) calls `grant(..., "customer_called")`.
- Create: `features/chat/phone/whatsapp_outbound_router.py`.
  - `POST /voice/phone/whatsapp/request-permission`. It needs a Chatwoot session and permission `conversation.reply`. It sends Meta's call-permission request through Twilio to the conversation's contact and adds a private note: "Call permission requested".
  - `POST /voice/phone/whatsapp/outbound`. This is the TwiML App voice URL for softphone dial-out and verifies the Twilio signature. It reads `To`, which must be the contact of a conversation the agent can open, and never a free-typed number.
    - Permission granted: return `<Dial callerId="whatsapp:<sender>" record="record-from-answer-dual"><Number>whatsapp:+…</Number></Dial>`, using the exact form from the Task 12 spike.
    - Permission not granted: return `<Say>` "This customer has not allowed WhatsApp calls yet." followed by `<Hangup/>`.
- Modify: the permission-reply handler on `/webhooks/twilio-whatsapp`. Store the grant when the customer accepts the request, and the revoke when they decline it or revoke it later.
- Modify: `phone/agent_token.py`. Add `outgoing_application_sid` to the agent's VoiceGrant only when `phone_whatsapp_outbound_enabled`.
- Create: `deploy/chatwoot-fork/patches/0105-whatsapp-call-button.patch`. On a WhatsApp conversation header it adds:
  - a "Call on WhatsApp" button when permission is granted;
  - an "Ask to call" button otherwise.

  Both are gated by custom feature `whatsapp_calling`. They use the existing softphone Device. Hold and transfer (`hold_transfer.py`) work unchanged once the call is up.
- Modify: `platform/config.py` + `example.env`:
  - `phone_whatsapp_outbound_enabled: bool = False`;
  - `twilio_twiml_app_sid: str = ""`;
  - `whatsapp_call_permission_days: int = 7`. Confirm the length against Meta's current rule in the Task 12 spike.
- Test: `features/chat/phone/test_whatsapp_outbound.py`, `deploy/chatwoot-fork/tests/test_whatsapp_call_button_patch.py`.

- [ ] **Step 1: Write the failing tests.**
  - `test_no_permission_blocks_dial_before_twilio`: no `<Dial>` in the TwiML, and no Twilio call is made.
  - `test_permission_granted_dials_whatsapp_number_with_recording`.
  - `test_expired_permission_blocks_dial`.
  - `test_customer_call_in_grants_permission`.
  - `test_to_must_be_contact_of_openable_conversation`: a free-typed number is refused.
  - `test_bad_signature_rejected`.
  - `test_flag_off_routes_not_mounted`.
  - `test_agent_token_has_outgoing_app_only_when_enabled`.
  - Patch test: the button renders only for `Channel::Whatsapp`/Twilio-WhatsApp inboxes and is hidden when the custom feature is off.

  Run them. Expected: FAIL.
- [ ] **Step 2: Implement** the store, the router, the token change and the patch. Expected: PASS, and the chain check passes.
- [ ] **Step 3: Commit.** `git commit -m "feat(phone): agent dials WhatsApp customers who gave call permission"`
- [ ] **Step 4 (user).** In Twilio:
  - create a TwiML App whose voice URL is `/voice/phone/whatsapp/outbound`;
  - set `TWILIO_TWIML_APP_SID` and `PHONE_WHATSAPP_OUTBOUND_ENABLED=true` in Task 16;
  - switch on `whatsapp_calling` in Custom features.

  Pass:
  - "Ask to call" reaches the handset;
  - after it is accepted, "Call on WhatsApp" rings the handset;
  - the call is recorded;
  - hold and transfer work.

### Task 14: Agent sees what a voice note, photo or video says (item 11)

> **Extended (6 Dec revision): PDFs too.** PDF reading was confirmed in scope on 27 Nov, at 4 media items per chat.
> - Add `kind == "document"` for `application/pdf`. It returns `summary` and `likely_issue`, with no `transcript`/`english`.
> - Note format: "📄 Document: … Likely issue: …".
> - Add the test `test_pdf_returns_summary_without_transcript`.
> - A PDF over `assist_media_max_bytes` is skipped like a video.

Media already reaches the AI: the agent-bot transcribes voice notes and sends photos and videos to Gemini (`agent/app/services/media.py` → `orchestrator._apply_media_budget`). "Suggest a reply" can also read them when `ASSIST_MEDIA_UNDERSTANDING_ENABLED` is on. The **agent** still has to play every voice note and open every video, and Bahasa Melayu or Chinese voice notes are slow for a non-speaker. RFP 4.20 also asks the AI to identify the problem in a photo or video and suggest follow-up questions.

This task posts one private note under each customer attachment:

- **Voice note:** the language, what was said word for word, and an English version when it wasn't in English.
- **Photo or video:** what it shows, the likely problem (for example a warning light, a flat tyre, a charging error on screen), and up to three follow-up questions the agent could ask.

**Files:**
- Create: `backend/apps/backend/src/chatbot/features/assist/media_describe.py`. `describe_attachment(part, kind, lang_hint) -> MediaNote` with fields `kind`, `language`, `transcript`, `english`, `summary`, `likely_issue`, `follow_ups: list[str]`. Use one Gemini call with a structured-output schema, and reuse `assist_gemini_model`.
- Create: `features/assist/media_describe_router.py`, `POST /assist/describe-media` (`x-api-key` = `PROTON_BACKEND_KEY`).
  - The body is `{conversation_id, message_id}` only.
  - Attachment bytes are fetched with the existing `collect_media_parts`, so URLs come from the Chatwoot API and never from the body (the SSRF boundary in `assist_media.py`).
  - It returns a list of `MediaNote`. An oversized or unreadable attachment returns `{kind, skipped: "too_large" | "unreadable"}` and never an error.
- Create: `agent/app/services/media_notes.py`, a background task on `message_created`. It runs only for an incoming message with attachments, on a WhatsApp inbox.
  - It calls the endpoint through `ProtonConfigClient` and posts the private notes.
  - Note format: "🎙 Voice note (Bahasa Melayu): '…' / In English: '…'"; "📷 Photo: … Likely issue: … Ask: …".
  - It is idempotent per `message_id`, keyed on `media-note:<message_id>` in `processed_deliveries`.
  - It is fail-open: a failure posts nothing and never delays the bot reply.
- Modify: `agent/app/routers/chatwoot.py`: dispatch `media_notes` next to the existing `message_created` handling.
- Modify: `agent/app/clients/proton.py`: add `describe_media(conversation_id, message_id)`.
- Modify: flags.
  - `agent/app/config.py` + `example.env`: `media_agent_notes_enabled: bool = False`.
  - Backend: `assist_media_describe_enabled: bool = False`.
  - Video beyond `assist_media_max_bytes` is skipped with a note.
- Test: `features/assist/test_media_describe.py`, `agent/tests/test_media_notes.py`.

- [x] **Step 1: Write the failing tests.**
  - Backend:
    - `test_voice_note_returns_transcript_and_english`: the stub Gemini returns Malay, `language == "ms"`, and `english` is non-empty.
    - `test_english_voice_note_has_no_translation`.
    - `test_photo_returns_issue_and_at_most_three_follow_ups`.
    - `test_oversize_video_posts_skip_note`: `skipped == "too_large"` and Gemini is not called.
    - `test_attachment_urls_from_chatwoot_api_only`: a URL in the body is ignored.
    - `test_flag_off_route_not_mounted`.
  - Agent:
    - `test_voice_note_posts_one_private_note`.
    - `test_burst_posts_one_note_per_message`.
    - `test_redelivery_posts_once`.
    - `test_outgoing_and_text_only_messages_ignored`.
    - `test_non_whatsapp_inbox_ignored`.
    - `test_backend_down_posts_nothing_and_does_not_raise`.

  Run them. Expected: FAIL.
- [x] **Step 2: Implement.** Expected: PASS.

  Also run `agent/tests/test_media_registry_parity.py` and the backend parity test. Both should still PASS, because the registries are unchanged.
- [x] **Step 3: Commit.** `git commit -m "feat(assist): private notes that transcribe voice notes and read photos/videos for the agent (RFP 4.20)"`
- [ ] **Step 4 (user).** Set three flags in Task 16:
  - `MEDIA_AGENT_NOTES_ENABLED=true`;
  - `ASSIST_MEDIA_DESCRIBE_ENABLED=true`;
  - `ASSIST_MEDIA_UNDERSTANDING_ENABLED=true` (for "Suggest a reply").

  Pass: from a test handset, send a Malay voice note, a dashboard-warning photo and a 20-second video. Each gets one note within about 15 seconds, and the bot still replies.

### Task 15: Approved WhatsApp templates for alerts and late updates (item 12)

> **Trimmed (6 Dec revision).** Build it for the four alert keys only.
> - `TEMPLATE_KEYS = {"pic_alert", "dealer_alert", "sla_alert", "agent_unavailable_alert"}`.
> - Skip the `agent/app/services/lifecycle.py` change and its test.
> - `whatsapp-templates.md` lists only these four templates.

Every WhatsApp message the system starts goes out as free text through `TwilioChannelAdapter.send_message`. This covers PIC and dealer alerts (`escalation_notifier.py:502`), SLA alerts (`sla.py:657`, `sla.py:767`) and presence alerts (`routing/presence_thresholds.py:270`). No `ContentSid` is used anywhere.

WhatsApp rejects free text outside the recipient's 24-hour window (Twilio error 63016). PICs and dealers rarely write to the Proton number, so in production these alerts would not be delivered. Proton requires the alerts on WhatsApp as well as email (RFP 3.2.2, 4.33, 4.36; Appendix B).

**Files:**
- Create: `backend/apps/backend/src/chatbot/features/chat/whatsapp_templates.py`.
  - `TemplateMessage(content_sid: str, variables: dict[str, str])`.
  - `TEMPLATE_KEYS = {"pic_alert", "dealer_alert", "sla_alert", "agent_unavailable_alert", "case_update", "call_permission"}`.
  - `resolve(key) -> str | None` reads the content SIDs from `whatsapp_template_sids_json`.
  - Variables are cut to 1,024 characters, and line breaks are removed, because WhatsApp rejects both.
- Modify: `adapters/twilio_channel.py`. Add `send_template(to: str, template: TemplateMessage) -> None`, which posts `ContentSid` + `ContentVariables` (JSON) and no `Body`. Log the Twilio error code on failure, as `send_message` does.
- Modify: the four alert call sites listed above. When the key resolves, use `send_template`. When it doesn't, fall back to today's `send_message` and log `whatsapp_template_missing`. The email path is untouched.
- Modify: `agent/app/services/lifecycle.py`, for customer case updates sent more than 24 hours after the customer's last message. Use the `case_update` template when the window is closed and free text when it is open. The window is read from the conversation's last incoming message time.
- Create: `deploy/twilio/whatsapp-templates.md`. It gives the wording of each template in English and Bahasa Melayu, the Meta category (all are **utility**), and the variable order. Keep the customer's phone number and full name out of PIC templates (case number, category, dealer and the CRM link only).
- Modify: `platform/config.py` + `example.env`: `whatsapp_template_sids_json: str = ""`. Empty keeps today's behaviour.
- Test: `features/chat/test_whatsapp_templates.py`, `adapters/test_twilio_channel.py`.

- [x] **Step 1: Write the failing tests.**
  - `test_send_template_posts_content_sid_and_variables_without_body`.
  - `test_pic_alert_uses_template_when_configured`.
  - `test_missing_template_falls_back_to_text_and_logs`.
  - `test_variables_strip_newlines_and_cap_length`.
  - `test_pic_template_variables_exclude_customer_phone`.
  - `test_case_update_uses_template_only_when_window_closed` (agent).
  - `test_empty_config_is_byte_identical`.

  Run them. Expected: FAIL.
- [x] **Step 2: Implement.** Expected: PASS, and the whole `features/chat` and `agent/tests` suites still pass.
- [x] **Step 3: Commit.** `git commit -m "feat(whatsapp): send alerts and late case updates as approved templates (RFP 3.2.2, 4.33)"`
- [ ] **Step 4 (user and Proton).**
  - Create the templates in the Twilio Content Template Builder from `whatsapp-templates.md` and submit them for Meta approval. Approval usually takes from minutes up to a day.
  - Put the approved SIDs in `WHATSAPP_TEMPLATE_SIDS_JSON` in Task 16.

  Pass: a PIC handset that hasn't messaged the Proton number for 2 days receives the escalation alert on WhatsApp.

### Task 17: Delete Twilio's copy of a recording once it is safe in Cloud Storage (item 13)

> Numbered 17 so earlier references stay valid. **Build it first** (wave 1) and ship it on its own (Step 7).

Today Twilio records every call, and so does the voicemail `<Record>`. `process_recording` downloads the audio once, then transcribes it and archives it to `gs://<bucket>/<prefix>/<YYYY-MM-DD>/<CallSid>.mp3`. The CRM player reads only GCS. Twilio's copy is never deleted, so Twilio bills storage on it every month, forever.

This task deletes the Twilio copy only after the GCS object has been read back and proven to be this recording's audio. A one-off backfill clears the recordings already on Twilio. Deleting is irreversible, so every doubt keeps the Twilio copy: a failed check, a missing object, a size mismatch, a different recording SID in the metadata, the flag off, or an unrecognised SID.

Not touched:
- `retention.py`. That job is about deleting the customer's recording under a retention period. This task removes only a duplicate.
- The GCS lifecycle.

**Files:**
- Modify: `features/chat/phone/call_control.py`. Use the same fail-open shape as `start_recording`.
  - `delete_recording(recording_sid: str) -> bool`.
    - Calls `client.recordings(recording_sid).delete()`.
    - Returns True when deleted, or when Twilio answers 404 (`TwilioRestException.status == 404`, already gone).
    - Returns False on any other error. Never raises.
  - `list_recordings(created_before: datetime, limit: int) -> list[dict[str, str]] | None`.
    - Calls `client.recordings.list(date_created_before=created_before, limit=limit)`.
    - Each item is `{"sid", "call_sid", "date_created"}`, with `date_created` as ISO 8601 UTC.
    - Returns None on failure.
- Modify: `features/chat/phone/recording_archive.py`.
  - `archive_call(..., recording_sid: str = "")` adds `recording_sid` to the object metadata when given. Existing keys are unchanged.
  - Add `async def read_archived_object(settings: Settings, object_name: str) -> tuple[int, dict[str, str]] | None`.
    - Runs `blob.reload()` via `asyncio.to_thread` and returns `(blob.size, blob.metadata or {})`.
    - Returns None when the object is missing or the read fails.
- Create: `features/chat/phone/twilio_recording_cleanup.py`. The module docstring states the "every doubt keeps the Twilio copy" rule above.
  - `recording_sid_from_url(url: str) -> str`. Matches `/Recordings/(RE[0-9a-fA-F]{32})` and returns the SID, or `""`.
  - `async def remove_twilio_copy(settings, recording_sid: str, audio_object: str, expected_size: int, control: CallControl | None = None) -> bool`.
    - Deletes only when all of these hold:
      - `phone_recording_twilio_delete_enabled` is on;
      - the SID matches `^RE[0-9a-fA-F]{32}$`;
      - `expected_size > 0`;
      - `read_archived_object` returns a size equal to `expected_size`;
      - the object's metadata `recording_sid` equals `recording_sid`.
    - Logs `twilio_recording_deleted`, or `twilio_recording_delete_skipped` with a `reason` (`flag_off` | `bad_sid` | `object_missing` | `size_mismatch` | `sid_mismatch` | `delete_failed`). Never raises.
  - `async def backfill(settings, *, apply: bool, older_than_hours: int = 24, limit: int = 5000, control: CallControl | None = None, archived: dict[str, list[dict]] | None = None) -> dict[str, int]`.
    - Lists Twilio recordings created before `now - older_than_hours`.
    - When `archived` is None, lists GCS audio objects under `<prefix>/` (suffix `.<phone_recording_archive_format>`), keyed by the CallSid in the file name. Each entry is `{"name", "size", "recording_sid"}`, where `recording_sid` comes from metadata and may be `""`.
    - Decides per recording:
      - **Match:** an archived object for its `call_sid` with `size > 0` and metadata `recording_sid` equal to its SID.
      - **Legacy match** (object has no `recording_sid` metadata): only when that `call_sid` has exactly one Twilio recording and exactly one archived audio object with `size > 0`.
      - Anything else is `ambiguous` or `not_archived`, and is kept.
    - With `apply=False` it deletes nothing (`would_delete` counts). With `apply=True` it calls `delete_recording`.
    - Returns the counts `listed`, `deleted`, `would_delete`, `not_archived`, `ambiguous`, `failed`.
    - The `phone_recording_twilio_delete_enabled` flag is **not** required. The backfill is an explicit operator action, and `--apply` is the gate.
  - `main(argv: list[str] | None = None) -> int`.
    - argparse flags: `--apply`, `--older-than-hours` (default 24), `--limit` (default 5000).
    - Prints the counts as one JSON line. No phone numbers; SIDs only inside the logs.
    - Exits 0, or 1 when `failed > 0`.
    - Run as `python -m chatbot.features.chat.phone.twilio_recording_cleanup`.
- Modify: `features/chat/phone/recording_transcriber.py::process_recording`.
  - New keyword `recording_sid: str = ""`, passed to `archive_call`.
  - When `uris.get("audio")` and `audio` are present, call `remove_twilio_copy(settings, recording_sid or recording_sid_from_url(recording_url), _object_name(settings, uris["audio"]), len(audio))` after the note and the attributes are written.
  - The return value is unchanged.
- Modify: `features/chat/router.py::phone_recording_status_webhook`. Pass `recording_sid=params.get("RecordingSid", "")` to the queued `process_recording`.
- Modify: `features/chat/phone/ivr_router.py::_ingest`.
  - Call `process_recording` when transcription **or** archive is enabled. Today voicemails are archived only when transcription is on, so with transcription off their Twilio copy could never be removed.
  - Pass `recording_sid=params["RecordingSid"]`.
- Modify: `features/chat/phone/voicemail_ingest.py`. When `phone_recording_twilio_delete_enabled` is on, the note's `Recording:` line reads `Recording: play it from the call recording on this conversation` instead of the Twilio link, which would stop working once deleted. With the flag off, the note is byte-identical to today's.
- Modify: `platform/config.py`.
  - Add `phone_recording_twilio_delete_enabled: bool = False` after `phone_recording_archive_format`, with a comment covering the why and the "only after a verified archive" rule.
  - Update the `phone_recording_archive_enabled` comment, which says storage is billed forever, to point at the new flag.
  - Same name in `deploy/tenants/example.env` (next to the archive block) and `backend/apps/backend/.env.example`.
- Create: `scripts/ops/proton_deploy_twilio_recording_cleanup.sh`.
  - Copy the shape of `proton_deploy_phone_gaps_2026-11-16.sh`: `--dry-run`/`--apply`/`--rollback`, backend image tag `platform-backend:proton-twilio-rec-cleanup`, rollback tag `platform-backend:pre-twilio-rec-cleanup`, backup `/backups/predeploy-twilio-rec-cleanup-<date>`.
  - Backend only; agent and Chatwoot are untouched.
- Test:
  - `features/chat/phone/test_twilio_recording_cleanup.py` (new).
  - `test_call_control.py`, `test_recording_archive.py`, `test_recording_transcriber.py`, `test_voicemail_ingest.py`, `test_ivr.py`.

**Interfaces:**
- Consumes: `CallControl(settings, client=None)`, `archive_call`, `_object_name` (`recording_transcriber.py`), and `Settings.phone_recording_archive_bucket` / `_prefix` / `_format`.
- Produces: `CallControl.delete_recording`, `CallControl.list_recordings`, `read_archived_object`, `remove_twilio_copy`, `backfill`, `recording_sid_from_url`, and the flag `phone_recording_twilio_delete_enabled` / `PHONE_RECORDING_TWILIO_DELETE_ENABLED`.

- [x] **Step 1: Write the failing tests.** `RE…` below means a valid 34-character SID, `"RE" + "a" * 32`. Fakes: a `CallControl` stub that records `delete_recording` calls, and `read_archived_object` patched to return `(size, metadata)` or None.
  - `test_call_control.py`:
    - `test_delete_recording_returns_true_on_success`.
    - `test_delete_recording_treats_404_as_already_gone`.
    - `test_delete_recording_returns_false_on_error_never_raises`.
    - `test_list_recordings_maps_sid_call_sid_and_date`.
  - `test_recording_archive.py`:
    - `test_archive_writes_recording_sid_metadata`. Metadata is `{"call_sid": "CA9", "conversation_id": "7", "recording_sid": RE…}`.
    - `test_archive_without_recording_sid_keeps_todays_metadata`.
  - `test_twilio_recording_cleanup.py`:
    - `test_flag_off_never_deletes`.
    - `test_deletes_after_size_and_sid_match`. `(1234, {"recording_sid": RE…})` with `expected_size=1234` gives True and one delete.
    - `test_size_mismatch_keeps_twilio_copy`.
    - `test_missing_object_keeps_twilio_copy`.
    - `test_metadata_sid_mismatch_keeps_twilio_copy`.
    - `test_bad_sid_keeps_twilio_copy`, for `""` and `"CA…"`.
    - `test_zero_expected_size_keeps_twilio_copy`.
    - `test_recording_sid_from_url` covers `https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/RE….mp3` → `RE…`, and `""` → `""`.
  - `test_twilio_recording_cleanup.py`, backfill:
    - `test_backfill_dry_run_deletes_nothing`. One matching recording gives `would_delete == 1`, `deleted == 0` and no delete calls.
    - `test_backfill_apply_deletes_matches_only`.
    - `test_backfill_skips_unarchived` gives `not_archived == 1`.
    - `test_backfill_legacy_single_recording_is_deleted`.
    - `test_backfill_legacy_call_with_two_recordings_is_ambiguous`.
    - `test_backfill_only_lists_older_than_cutoff`. `list_recordings` is called with `created_before == now - 24h`.
    - `test_backfill_main_exit_code_on_failure`.
  - `test_recording_transcriber.py`:
    - `test_archived_recording_removes_twilio_copy`. `remove_twilio_copy` is called with `(RE…, "<prefix>/<date>/CA9.mp3", len(audio))`.
    - `test_failed_archive_keeps_twilio_copy`. `archive_call` returns `{}`, so it is not called.
    - `test_failed_transcription_still_removes_twilio_copy_once_audio_archived`.
    - `test_recording_sid_falls_back_to_url`.
    - `test_redelivery_after_delete_leaves_archive_untouched`. The download returns None, so `archive_call` writes no audio and `remove_twilio_copy` is not called.
  - `test_ivr.py`:
    - `test_voicemail_archived_when_only_archive_enabled`.
    - `test_voicemail_passes_recording_sid`.
  - `test_voicemail_ingest.py`:
    - `test_voicemail_note_drops_twilio_link_when_delete_enabled`.
    - `test_voicemail_note_unchanged_when_delete_disabled`.

  Run `cd backend/apps/backend && uv run pytest src/chatbot/features/chat/phone -q`. Expected: the new tests FAIL (import errors and missing attributes), and the existing ones pass.
- [x] **Step 2: Implement** `call_control.py`, `recording_archive.py`, `twilio_recording_cleanup.py` and the config flag. Run the cleanup, call-control and archive tests. Expected: PASS.
- [x] **Step 3: Wire the callers**: `recording_transcriber.py`, `router.py`, `ivr_router.py`, `voicemail_ingest.py`, and the env docs. Run `uv run pytest src/chatbot/features/chat -q`. Expected: all PASS, with the flag off by default.
- [x] **Step 4: Commit.** `git commit -m "feat(phone): delete Twilio's copy of a recording once it is verified in Cloud Storage"`
- [x] **Step 5: Write the deploy script** (shape above), then commit it: `git commit -m "ops(proton): deploy script for Twilio recording cleanup"`.
- [ ] **Step 6 (user): Dry-run the backfill on proton before enabling anything.**
  - Run `docker compose -p proton -f docker-compose.tenant.yml --env-file tenants/proton.env exec backend python -m chatbot.features.chat.phone.twilio_recording_cleanup` with no `--apply`.
  - Expected: one JSON line. Read `would_delete`, `not_archived` and `ambiguous`. `not_archived` covers recordings made before archiving was on; they stay on Twilio and need a separate decision.
- [ ] **Step 7 (user): Deploy and switch on.**
  - Run the script with `--dry-run`, then `--apply`.
  - Add `PHONE_RECORDING_TWILIO_DELETE_ENABLED=true` to `proton.env` and recreate the backend.
  - Make one test call. Expected:
    - backend log `twilio_recording_deleted` for its RecordingSid;
    - the CRM player still plays the call;
    - the recording is gone from Twilio Console → Monitor → Recordings.
  - Then run the backfill with `--apply`. Expected: `deleted` equals the dry run's `would_delete`, and `failed == 0`.
  - Repeat Steps 6–7 in every Twilio sub-account that recorded calls: test and production.

### Task 16: Build, deploy and re-test (all items)

**Files:**
- Create: `scripts/ops/proton_deploy_rc25_2026-11-24.sh`. Follow the pattern of `proton_deploy_rc23` (`--dry-run`, `--apply`, `--rollback`, backup to `/backups/predeploy-rc25-<date>`). It does three things:
  - backend + agent image rebuild on the VM;
  - Chatwoot `v4.15.1-custom-rc25` pulled from Artifact Registry (built by Cloud Build with `deploy/chatwoot-fork/cloudbuild.yaml`, never on the VM, never on a Mac);
  - env additions listed below.
- Modify: `docs/superpowers/plans/2026-11-24-rfp-remaining-builds.md` (tick the boxes) and the tracker sheet's *Fix plan* and *RFP mapping* rows.

> **As built (6 Dec, scripts only).** The script differs from the rc23 pattern in four ways:
> - **Clean source.** It builds proton's backend and agent from a `git archive` tarball of one named commit, unpacked into a fresh build dir. It never builds from or writes to `/opt/platform`, which holds other merged work (Logisly UC1 for the default tenant).
> - **Dropped-file gate.** It compares that tree with the code in proton's running containers. `--apply` stops if a file exists only in the running image (a VM-only change the new image would drop), unless `RC25_ALLOW_DROPPED=1`.
> - **Image tags.** The images are tagged `platform-{backend,agent}:proton-rc25`. Only proton's `backend`/`agent`/`chatwoot-rails`/`chatwoot-sidekiq` are re-created. The shared `latest` tags are put back even on failure, and `--apply` checks that the aeon360 and default image ids are unchanged.
> - **No env edits.** The script never writes `proton.env`. That includes `CHATWOOT_IMAGE`: the user sets it before `--apply`, and back before `--rollback`.
>
> - **Stale-pin warning.** Every mode ends with a WARNING, and the exact line to put back, when `proton.env`'s `CHATWOOT_IMAGE` differs from the image rails runs. This catches an `--apply` that stopped early, and a rollback where Chatwoot never moved.
> - **Task 17 ownership.** After rc25 is applied, only rc25's `--recreate`/`--rollback` manage proton's backend. Task 17's script refuses `--apply`/`--recreate`/`--rollback` while an rc25 `applied` marker exists (override `RC25_OVERRIDE=1`); its backfill modes still work.
>
> The modes are `--dry-run` (the default), `--apply`, `--recreate` (re-read env after the user's edits) and `--rollback`. The header holds the exact Cloud Build line, the tarball commands and the env list. Env values are only ever reported as true/false/set/unset.

Env additions for proton (the user edits `proton.env`):
`ROUTING_INBOX_MEMBERSHIP_ENABLED=true`, `PHONE_QUEUE_ENABLED=true`, `PHONE_AFTER_HOURS_ENABLED=true`, `PHONE_VOICEMAIL_INGEST_ENABLED=true` (`PHONE_DTMF_MENU_ENABLED` stays `false`, per the 9 Nov decision), `PHONE_IVR_RSA_NUMBER=<Proton RSA line, from Proton>`, `LIFECYCLE_SOCIAL_WINDOW_HOURS=23`, `ASSIST_MEDIA_DESCRIBE_ENABLED=true`, `ASSIST_MEDIA_UNDERSTANDING_ENABLED=true` (backend) and `MEDIA_AGENT_NOTES_ENABLED=true` (agent), `WHATSAPP_TEMPLATE_SIDS_JSON=<approved SIDs from Task 15>`. `TRANSLATION_OUTBOUND_TAMIL_ENABLED=true` goes in only after Task 10 Step 4 passes. The custom feature `customer_popup_card` is switched on in the Custom features page. (6 Dec revision: the WhatsApp-call env vars and the `whatsapp_calling` feature are gone with Tasks 12–13. `PHONE_RECORDING_TWILIO_DELETE_ENABLED` ships earlier, in Task 17.) The complete list is in "Proton rc25 env additions" below.

- [x] **Step 1: Run the whole suites.** Run `cd backend/apps/backend && uv run pytest -q`, `cd agent && pytest -q`, and `cd deploy/chatwoot-fork && python3 -m pytest tests -q`. Expected: all PASS.
  - 6 Dec: backend 4607 passed, 2 skipped; agent 645 passed; fork 171 passed.
  - The backend was green after `6f301746`, which fixed a test fixture address that Task 8's validation rightly rejected.
- [ ] **Step 2: Cloud Build the rc25 image.** From a clean checkout of the commit you deploy, run `gcloud builds submit deploy/chatwoot-fork/ --config deploy/chatwoot-fork/cloudbuild.yaml --project lv-playground-genai --substitutions _REGISTRY=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images,_TAG_SUFFIX=-rc25,_BUILD_SHA=$(git rev-parse --short HEAD)`. Expected: SUCCESS, pushing `proton-chatwoot:v4.15.1-custom-rc25`. (`cloudbuild.yaml` takes `_TAG_SUFFIX`, not `_TAG`.)
  - Patch `0102`'s `AgentReportsIndex.vue` hunk applies to an upstream file, so `simulate_patch_chain.sh` can't check it. Only this build proves it.
  - Task 5 also flagged two things to watch in the build log: lint on long definition strings, and whether the patch applies.
- [ ] **Step 3: Deploy (user).** Make and copy the source tarball (script header, step B). Then:
  1. `--dry-run`;
  2. set `CHATWOOT_IMAGE` to the rc25 image;
  3. `--apply`;
  4. the env edits;
  5. `--recreate`.

  Expected: health 200, aeon360 untouched (image pins unchanged).
- [ ] **Step 4: Re-test (user + Proton).** Run the rows in "Proton rc25 re-test" below, and write the results to the tracker.
- [x] **Step 5: Commit** the deploy script and the ticked plan: `git commit -m "ops(proton): rc25 deploy script and env list — remaining RFP builds"`

#### Proton rc25 env additions

The user edits `/opt/platform/deploy/tenants/proton.env`; the script never does. Both services read the whole file (`env_file`), so one line serves the backend and the agent alike. After editing, run the script with `--recreate`.

| Variable | Service | Need | Default | Proton value | Task |
|---|---|---|---|---|---|
| `CHATWOOT_IMAGE` | Chatwoot | required, **before** `--apply` | rc24 today | `…/proton-chatwoot:v4.15.1-custom-rc25` | 16 |
| `ROUTING_INBOX_MEMBERSHIP_ENABLED` | backend | required | `false` | `true` | 1 |
| `ROUTING_INBOX_MEMBERS_CACHE_SECONDS` | backend | optional | `60` | leave | 1 |
| `PHONE_QUEUE_ENABLED` | backend | required | `false` | `true` | 2, 3 |
| `PHONE_QUEUE_DATABASE_URL` | backend | optional (required if `CALL_ABANDON_DATABASE_URL` is empty) | empty = reuse `CALL_ABANDON_DATABASE_URL` | leave empty | 2 |
| `PHONE_QUEUE_HOLD_SECONDS` | backend | optional | `20` | leave | 3 |
| `PHONE_QUEUE_MAX_WAIT_SECONDS` | backend | optional | `180` | leave until Proton agrees the limit | 3 |
| `PHONE_QUEUE_ANSWER_TARGET_SECONDS` | backend | optional | `20` | leave (B-IVR-09) | 2 |
| `PHONE_QUEUE_HOLD_MEDIA_URL` | backend | optional | empty = busy prompt, then a pause | a ~20 s clip, once Proton supplies one | 3 |
| `PHONE_AFTER_HOURS_ENABLED` | backend | required | `false` | `true` | 4 |
| `PHONE_VOICEMAIL_INGEST_ENABLED` | backend | required | `false` | `true` | 3, 4 |
| `PHONE_DTMF_MENU_ENABLED` | backend | keep | `false` | `false` (9 Nov: AI-first, no menu) | — |
| `PHONE_RSA_AFTER_HOURS_BYPASS` | backend | required | `true` | `true` | 4 |
| `PHONE_IVR_RSA_NUMBER` | backend | required | empty | Proton's RSA line (from Proton) | 3, 4 |
| `ASSIST_MEDIA_DESCRIBE_ENABLED` | backend | required | `false` | `true` | 14 |
| `ASSIST_MEDIA_UNDERSTANDING_ENABLED` | backend | required | `false` | `true` ("Suggest a reply") | 14 |
| `MEDIA_AGENT_NOTES_ENABLED` | agent | required | `false` | `true` | 14 |
| `LIFECYCLE_SOCIAL_WINDOW_HOURS` | agent | optional | `23` | leave | 9 |
| `CRM_PUBLIC_URL` | backend | required before templates | empty (alert links show "-") | proton's public https CRM origin | 15 |
| `WHATSAPP_TEMPLATE_SIDS_JSON` | backend | optional until Meta approves | empty = today's free text | `{"pic_alert": …, "sla_alert": …, "agent_unavailable_alert": …}` | 15 |
| `TRANSLATION_OUTBOUND_TAMIL_ENABLED` | backend | gated | `false` | `true` only after the Task 10 review passes | 10 |
| `BOUNCE_HANDLING_ENABLED` | agent | for the CONV-031 re-test | `false` | `true` (check it is on) | 8 |

Not env: switch on **Customer pop-up card** (`customer_popup_card`) in the Custom features page.

Already set, checked by the script: `LIFECYCLE_SURVEY_ENABLED` (agent) defaults to **on**, so Task 9's window applies to Messenger/Instagram resolves unless proton sets it to `false`.

Dependencies between them (`--dry-run` and `--recreate` warn on each):
- **After-hours.** On the AI phone path it needs `PHONE_QUEUE_ENABLED`, plus `PHONE_VOICEMAIL_INGEST_ENABLED` (the message asks for a voicemail).
- **Queue prerequisites.** The queue needs `PHONE_HANDOFF_ENABLED=true` and a database URL; without one the queue silently stays off. It re-rings softphone agents only (`PHONE_AGENT_SOFTPHONE_ENABLED`).
- **Urgent night calls.** These queue, then ring `PHONE_IVR_RSA_NUMBER`, only while `PHONE_RSA_AFTER_HOURS_BYPASS=true`. The empty-number warning fires once both `PHONE_QUEUE_ENABLED` and `PHONE_AFTER_HOURS_ENABLED` are on. With the bypass off, an urgent caller is treated like any other after-hours caller.
- **Working hours.** The AI path decides "after hours" from the Chatwoot **phone inbox's working hours**, not from the `PHONE_IVR_*` menu hours. Set them to match the spoken SOP hours.
- **`dealer_alert`** stays out of `WHATSAPP_TEMPLATE_SIDS_JSON` and unsubmitted to Meta. It is reserved until dealer WhatsApp reminders are built. Set `CRM_PUBLIC_URL` before the templates.
- **Media notes.** `MEDIA_AGENT_NOTES_ENABLED` does nothing without `ASSIST_MEDIA_DESCRIBE_ENABLED`.
- **Tamil.** Switch it on only after the Task 10 Step 4 review passes (average ≥ 4.0, no row scored 1).

Live as soon as the rc25 code runs, with no flag (safety fixes, by design):
- Task 8: PIC/dealer address validation, the send-failed stamp and the "Email not delivered" badge.
- Task 9: the Messenger/Instagram survey window, wherever `LIFECYCLE_SURVEY_ENABLED` is on. That is the agent's default.
- Task 6: the BigQuery view-setup fix and the "unavailable" caption.
- Task 5: the call-queue cards' empty state.

#### Proton rc25 re-test

From the brief:
- **Komang scenario:** an agent who is not an inbox member never gets an automatic case.
- **VOICE-009 and the new queue rows:**
  - hold;
  - hang up while on hold (counted abandoned);
  - answered after the second ring;
  - answered on the first ring (counted as offered and answered, wait under 20 s);
  - caller hangs up first after an agent answered (counted answered, not abandoned);
  - max-wait voicemail.
- **After-hours calls,** urgent and not urgent.
- **REP-019, C360-008, CONV-031, AI-006 and VOICE-002.**
  - REP-019: first run Task 6's read-only prod checks (`task-6-report.md`).
  - CONV-031: confirm `BOUNCE_HANDLING_ENABLED=true` on the proton agent first (Task 8 Step 6).
  - VOICE-002: the 12 calls in `docs/testing/2026-11-24-four-language-call-script.md`.
- **New WhatsApp rows:** a voice note, a photo, a video and a PDF, each getting its own note, and the bot still replies.

Added 6 Dec:
- **Queue max wait with the DTMF menu off:** a caller nobody answers for `PHONE_QUEUE_MAX_WAIT_SECONDS` ends in voicemail. The voicemail becomes a case note, and the queue report counts it under "Sent to voicemail".
- **Urgent after-hours call:** a breakdown call outside the phone inbox's working hours waits in the queue, then reaches the RSA line (`PHONE_IVR_RSA_NUMBER`), never voicemail.
- **PIC WhatsApp alert link:** the CRM link in a PIC alert (template or text) opens the case on a phone, so it is a public address, not an internal one.
- **Undelivered escalation email badge:** an escalation to a bad or bouncing address shows "Email not delivered", with the reason, on Escalation Routing → Overview, and the summary count goes up.
- **Customer pop-up card:** it appears on a new inbound chat (assigned to the viewer, or unassigned in their inbox) and when a call is accepted in the softphone. It shows a masked number for a viewer without PII access.

#### Build record (6 Dec run, `cd99dffc..f847a8a2` on `dev-yuda`)

| Task | Commits | Notes |
|---|---|---|
| 1 | `b95efcae` | The IVR menu fan-out has no conversation, so it stays unfiltered. |
| 2 | `bf5737a7`, `18892db5` | Answer time excludes talk time. |
| 3 | `785c2d85`, `925f0c24`, `039da22b` | Max-wait voicemail records `voicemail`. New `PHONE_QUEUE_HOLD_MEDIA_URL`. |
| 5 | `bd53e5b4` | Patch `0102`. |
| 4 | `1e8396a8`, `080ff347` | |
| 14 | `53dc2222` | PDFs included. |
| 6 | `faa298e1` | Patch **`0103`** (caption). Step 1 (prod evidence) is still the user's. |
| 7 | `d651f793` | Patch **`0104`** (the plan said `0103`). |
| 8 | `112f3746`, `36d8ec99` | Patch **`0105`** (the plan said `0104`). |
| 9 | `acd5281c`, `adc875af` | Live proof is Blocked on FIX-45. |
| 15 | `d5a9ace7`, `b9127446` | Trimmed. New `CRM_PUBLIC_URL`. `dealer_alert` is reserved. |
| 10 | `3b7a9e3f` | The phone path serves en/ms/zh only (see Dependencies). |
| 11 | `87b21f06`, `f847a8a2` | Dataset-level read also exposes raw tables; disclosed in the runbook, user decision. |

---

## Dependencies on Proton (tracked, not built here)

- RSA line number for after-hours urgent calls (Task 4/15).
- A Tamil-speaking reviewer (Task 10).
- **Spoken Tamil on calls: a scope question for Proton.** The phone path serves English, Bahasa Melayu and Chinese only; a Tamil caller is asked to repeat (`caller_context.build_language_instruction`). Task 10 covers Tamil *written* replies. If Proton expects spoken Tamil on the phone line, that needs its own new task.
- A Power BI workspace, licence and a Windows machine owner (Task 11).
- Meta page admin access for the live social survey proof (Task 9, FIX-45).
- Meta approval of the WhatsApp alert templates (`pic_alert`, `sla_alert`, `agent_unavailable_alert`; `dealer_alert` stays reserved and unsubmitted), and Proton's sign-off on their wording (Task 15).
- Proton's public CRM address for `CRM_PUBLIC_URL`, so alert links open on a phone. It must be set before the templates (Task 15).
- Agreement on the hold wait limit (180 s default) and a short queue hold clip, about 20 s, for `PHONE_QUEUE_HOLD_MEDIA_URL`. Without the clip a queued caller hears the busy prompt, then a pause. Agent-hold music (`phone_hold_media_url`, currently Twilio's default) is separate (Task 3).
