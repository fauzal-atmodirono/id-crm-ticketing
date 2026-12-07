# Phone L1 → L2 Team Transfer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let an L1 agent on a live CRM-softphone call ring a whole Chatwoot team ("L2 Support") or one chosen L2 member, or escalate to an offline L2 member for callback. When L2 doesn't answer, the caller returns to L1 automatically and the conversation is assigned to L2 for a callback.

**Architecture:** This extends FIX-15's conference-based `HoldTransferController` (`features/chat/phone/hold_transfer.py`):
- The session's `transfer` holds a SET of ringing legs. The first answer wins through the existing compare-and-set.
- The Chatwoot side-effects (assign, label, note) are best-effort background jobs returned to the webhook router.
- Team membership comes from Chatwoot's Teams API through a small cached `TeamDirectory`.
- The softphone panel (fork patch 0069) gets a grouped picker, an escalate-for-callback action, and a 2 s state poll in a new patch 0106.

**Tech Stack:**
- Backend: Python 3.12, FastAPI, Twilio REST via `CallControl`, Firestore-backed `CallSessionStore`, httpx (Chatwoot), pytest + respx.
- Fork: Vue 3 Chatwoot fork patches (`deploy/chatwoot-fork/patches/`), with the fork's python patch tests.

**Spec:** `docs/superpowers/specs/2026-12-07-phone-l2-team-transfer-design.md`. Read it; its "Edge rules" section is binding.

## Global Constraints

- New behaviour sits behind `PHONE_TEAM_TRANSFER_ENABLED` (backend, default `false`). It requires `PHONE_HOLD_TRANSFER_ENABLED`. With the flag off, every response, TwiML and side effect is byte-identical to today, including the `transfer-targets` response `{"agents": [...]}`.
- `PHONE_L2_CALLBACK_LABEL` (backend, default `l2_callback`). Settings validation rejects the value `escalate` (case-insensitive), because that label triggers the email escalation flow.
- New settings go in both `platform/config.py` and `deploy/tenants/example.env`, with names verbatim.
- Live-call rules:
  - TwiML is always valid.
  - Every await on a Twilio webhook is bounded, and the worst case stays well under 15 s.
  - Background tasks never raise.
  - No PII in logs: caller numbers go through `caller_context.mask`.
- Hold/transfer webhook signatures keep `hold_transfer.py::_verified`'s existing rule: base + path **plus** query string.
- Agent eligibility to ring = registered softphone AND Chatwoot `online`, minus the asker (today's `transfer_targets` rule). It is re-checked at transfer time.
- Ring timeout per leg = existing `PHONE_AGENT_RING_TIMEOUT_SECONDS` (default 20).
- Chatwoot writes (assign, label, note) are best-effort: log and continue, never fail a call action or a webhook.
- Sessions written by the current code (`transfer` = `{target_agent_id, target_leg_sid, mode, from_agent_id}`) must still be read correctly after deploy.
- Backend tests: from `backend/apps/backend`, run `GOOGLE_API_KEY=test-key-not-real uv run pytest <path> -q`. Fork tests: `cd deploy/chatwoot-fork && python3 -m pytest tests -q` plus `sh tests/simulate_patch_chain.sh <file>`.
- Commits end with:
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
  `Claude-Session: https://claude.ai/code/session_01G1vXq4x8bQcB9en2gAnrbN`
- No push, no merge, no prod access during the build.

## Review Focus

1. **Two L2 agents answer within the same second.** Exactly one joins the caller. The other gets hang-up TwiML, and the conversation is assigned to the winner only. Pinned in Task 3: `test_two_answers_same_moment_one_wins`.
2. **L1 hangs up while the team is still ringing, then nobody answers.** The caller hears today's apology and the call ends. The callback assignment still happens. Pinned in Task 4: `test_unanswered_after_l1_left_apology_and_callback`.
3. **L1 presses Resume while the team rings.** Every ringing leg is cancelled, the caller is back with L1, and no callback assignment is made. The later `canceled` status callbacks are ignored. Pinned in Task 4: `test_resume_cancels_all_legs_without_callback`.
4. **A session written by the old code is mid-transfer at deploy time.** Answer, no-answer and resume still work on the old `{target_leg_sid,…}` shape. Pinned in Task 3: `test_legacy_transfer_shape_still_answers`.
5. **Chatwoot is down during a transfer.** The transfer and the caller's return to L1 still work. The picker falls back to today's flat list, and the callback assignment logs a failure without raising. Pinned in Task 2: `test_team_directory_fail_open_returns_empty`. Pinned in Task 4: `test_callback_job_swallows_chatwoot_failure`.

---

### Task 1: SIP-format caller numbers

**Files:**
- Modify: `backend/apps/backend/src/chatbot/features/chat/phone/caller_context.py` (`usable_caller_id`, ~line 181)
- Test: `backend/apps/backend/src/chatbot/features/chat/phone/test_caller_context.py`

**Interfaces:**
- Produces: `usable_caller_id(raw: str | None) -> str | None`. The signature is unchanged. It now reads the user part of a `sip:`/`sips:` URI.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("raw,expected", [
    ("sip:+60123456789@proton.pstn.twilio.com", "+60123456789"),
    ("sips:+60123456789@carrier.example;transport=tls", "+60123456789"),
    ("sip:0123456789@10.0.0.5:5060", "+60123456789"),
    ("<sip:+60123456789@host>", "+60123456789"),
])
def test_sip_uri_caller_is_read(raw, expected):
    assert usable_caller_id(raw) == expected

@pytest.mark.parametrize("raw", ["sip:anonymous@host", "sip:reception@pbx.local", "sip:@host", "client:agent_3"])
def test_non_number_sip_or_client_stays_unknown(raw):
    assert usable_caller_id(raw) is None
```

- [ ] **Step 2: Run them and watch them fail.** Run `GOOGLE_API_KEY=test-key-not-real uv run pytest src/chatbot/features/chat/phone/test_caller_context.py -q -k "sip_uri or non_number"`. Expected: the four `test_sip_uri_caller_is_read` cases FAIL (they return None).
- [ ] **Step 3: Implement.** Strip surrounding `<>`. For a `sip:`/`sips:` prefix, take the text between the scheme and the first `@`, then drop any `;params`, and pass that through the existing `normalise_mobile`. `client:` and the withheld values are unchanged.
- [ ] **Step 4: Run the whole file.** Expected: all pass.
- [ ] **Step 5: Commit** with `fix(phone): read the caller number inside a SIP address`.

### Task 2: Settings, Chatwoot team calls and `TeamDirectory`

**Files:**
- Modify: `backend/apps/backend/src/chatbot/platform/config.py` (beside `phone_hold_transfer_enabled`, ~line 704, and the validator block ~line 1802)
- Modify: `deploy/tenants/example.env`
- Modify: `backend/apps/backend/src/chatbot/features/chat/adapters/chatwoot.py`
- Create: `backend/apps/backend/src/chatbot/features/chat/phone/team_directory.py`
- Test: `backend/apps/backend/src/chatbot/features/chat/phone/test_team_directory.py`, `backend/apps/backend/src/chatbot/features/chat/adapters/test_chatwoot_teams.py`

**Interfaces:**
- Produces, settings:
  - `phone_team_transfer_enabled: bool = False`.
  - `phone_l2_callback_label: str = "l2_callback"`. The validator raises when `.strip().lower() == "escalate"`, and when `phone_team_transfer_enabled` is on without `phone_hold_transfer_enabled`.
- Produces, `ChatwootAdapter`. All are fail-open: they return `[]` / `False` and log on any error.
  - `async def list_teams(self) -> list[dict[str, Any]]` → `[{"id": int, "name": str}]` from `GET /api/v1/accounts/{account}/teams`.
  - `async def list_team_member_ids(self, team_id: int) -> list[int]` from `GET /api/v1/accounts/{account}/teams/{team_id}/team_members`.
  - `async def assign_conversation(self, conversation_id: str, *, assignee_id: int | None, team_id: int | None) -> bool`. This is `POST /conversations/{id}/assignments`. Send `{"team_id": team_id}` when a team is given, then `{"assignee_id": assignee_id}`; `assignee_id=None` with a team clears the assignee by sending `{"assignee_id": null}`.
  - `async def add_labels(self, conversation_id: str, labels: list[str]) -> None`, which wraps the existing `_post_labels_union`.
  - The existing `add_private_note(ticket_id, text)` is reused.
- Produces, `team_directory.py`:
  - `@dataclass(frozen=True) class Team: id: int; name: str; member_ids: tuple[int, ...]`.
  - `class TeamDirectory: __init__(self, crm, *, ttl_seconds: float = 60.0, clock=time.monotonic)`.
  - `async def teams(self) -> list[Team]`. It returns only teams with at least one member, sorted by name (case-insensitive). It caches successes only, and returns `[]` on any failure.

- [ ] **Step 1: Write the failing tests.**
  - `test_chatwoot_teams.py` (respx):
    - `test_list_teams_parses_id_and_name`;
    - `test_list_team_member_ids_returns_user_ids`;
    - `test_assign_conversation_team_then_clear_assignee`, which asserts the two POST bodies in order: `{"team_id": 4}` then `{"assignee_id": None}`;
    - `test_list_teams_returns_empty_on_500`.
  - `test_team_directory.py`:
    - `test_empty_teams_are_hidden_and_sorted`;
    - `test_cache_reused_within_ttl` (one `list_teams` call across two reads);
    - `test_team_directory_fail_open_returns_empty` (the crm raises, so the result is `[]` and nothing is cached).
  - In the config tests next to the existing hold-transfer validator test:
    - `test_l2_callback_label_rejects_escalate`;
    - `test_team_transfer_requires_hold_transfer`.
- [ ] **Step 2: Run them and watch them fail.**
- [ ] **Step 3: Implement.** Add the two settings with docstring comments and the validator lines. Add to `example.env`, commented, under the hold/transfer block:

  ```
  PHONE_TEAM_TRANSFER_ENABLED=false
  PHONE_L2_CALLBACK_LABEL=l2_callback
  ```

  Then add the adapter methods (using `_request`) and `team_directory.py`.
- [ ] **Step 4: Run the new files and the config tests.** Expected: all pass.
- [ ] **Step 5: Commit** with `feat(phone): team directory and Chatwoot team calls for L2 transfer`.

### Task 3: Team-aware targets, team ringing, first answer wins

**Files:**
- Modify: `backend/apps/backend/src/chatbot/features/chat/phone/hold_transfer.py` (`transfer_targets`, `transfer`, `_transfer_answer_once`, `on_transfer_answer`, `_teardown`, the webhook router's `/webhooks/phone/transfer/answer`)
- Modify: `backend/apps/backend/src/chatbot/main.py` (~line 929, `HoldTransferController(...)`)
- Test: `backend/apps/backend/src/chatbot/features/chat/phone/test_hold_transfer.py`

**Interfaces:**
- Consumes: `TeamDirectory.teams()`, `Team`, the `ChatwootAdapter` methods from Task 2, and `presence.fetch_agents()` (`AgentRecord.id/name/availability_status`).
- Produces:
  - **Constructor:** gains keyword args `teams: TeamDirectory | None = None` and `crm: Any | None = None`. `main.py` passes `teams=TeamDirectory(chatwoot_client)` and `crm=chatwoot_client` only when `settings.phone_team_transfer_enabled`; otherwise it passes `None`.
  - **Session `transfer` shape (new writes):**

    ```
    {"kind": "agent"|"team", "targets": {leg_sid: agent_id}, "team_id": int|None,
     "mode": "cold"|"warm", "from_agent_id": int}
    ```

    Add `CallSession.last_transfer: dict[str, Any] | None = None`, read in `from_dict`. It holds `{"outcome": "answered"|"unanswered", "agent_id": int|None, "at": float}`.
  - **Normaliser:** `def transfer_legs(t: dict[str, Any] | None) -> dict[str, int]`. It returns `targets` when present. For the legacy shape it returns `{target_leg_sid: target_agent_id}`, and `{}` for None.
  - **`transfer_targets(agent_id)`:** with no `teams`, it is unchanged (a list). With `teams` it returns:

    ```
    {"teams": [{"id","name","ringable_count","members": [{"id","name","status": "ringable"|"callback_only"}]}],
     "agents": [ringable agents in none of the teams]}
    ```

    The asker is excluded everywhere.
  - **Router:** `/voice/agent/call/transfer-targets` returns the dict as is when `teams` is set; otherwise it returns `{"agents": list}` as today (Task 5 wires this).
  - **`transfer`:** `async def transfer(self, agent_id, call_sid, target_agent_id: int | None = None, mode="cold", *, target_team_id: int | None = None) -> dict[str, Any]`.
    - Exactly one target is allowed, else 422 `"Choose one agent or one team"`.
    - A team requires `teams` (404 `"Team transfer is disabled"`) and rings each currently ringable member.
    - Members whose `create_client_call` returns None are skipped. If none started, it raises 502 `"Could not ring that team"`.
    - The custom parameters add `team_id` for a team ring.
    - It returns `{"state": "transferring", "mode": mode, "target_agent_ids": [...], "team_id": int|None}`. For an agent ring it also keeps `"target_agent_id"`.
  - **`on_transfer_answer`:** `async def on_transfer_answer(self, caller_sid, leg_sid) -> tuple[str, list[int], CallbackJob | None]`.
    - The winner's leg must be in `transfer_legs(s.transfer)`; otherwise it gets hang-up TwiML.
    - After a successful save, every other ringing leg gets `end_call(leg, ringing=True)`.
    - It sets `last_transfer = {"outcome": "answered", "agent_id": winner, ...}`.
    - The job assigns the conversation to the winner, plus the team for a team transfer. It is None when there is no conversation or no `crm`.
  - **`CallbackJob`:**

    ```
    @dataclass(frozen=True) class CallbackJob:
        conversation_id: str; assignee_id: int | None; team_id: int | None
        label: str | None; note: str | None
    ```

  - **`async def run_job(self, job: CallbackJob | None) -> None`:** best-effort, never raises. It calls `assign_conversation`, then `add_labels([label])` if a label is set, then `add_private_note` if a note is set. The webhook router schedules it with `BackgroundTasks`.
  - **`_teardown`:** cancels every leg in `transfer_legs(s.transfer)`.

- [ ] **Step 1: Write the failing tests** in `test_hold_transfer.py`, reusing the file's existing fakes (dict-backed store, fake `CallControl`, fake registry and presence). Add a `FakeTeams` that returns `[Team(4, "L2 Support", (21, 22, 23))]`, and a `FakeCrm` that records calls.
  - `test_targets_grouped_by_team_with_callback_only_offline`: 21 and 22 are online and registered, and 23 is offline. The test expects:

    ```
    {"teams":[{"id":4,"name":"L2 Support","ringable_count":2,"members":[...21 ringable, 22 ringable, 23 callback_only]}],"agents":[<online non-team agents>]}
    ```

  - `test_targets_unchanged_without_team_directory`: the result is a list, equal to today's output.
  - `test_team_transfer_rings_every_ringable_member`: `create_client_call` is called for 21 and 22 with `team_id=4` in the query. The session's `transfer.targets` has two legs, and `kind == "team"`.
  - `test_team_transfer_skips_members_that_fail_to_ring` and `test_team_transfer_502_when_none_ring`.
  - `test_transfer_requires_exactly_one_target` (422).
  - `test_first_answer_wins_and_cancels_the_rest`: answer leg A, then assert `end_call(B, ringing=True)`, the caller redirected into the room, the job `CallbackJob(conv, assignee_id=21, team_id=4, label=None, note=None)`, and `last_transfer.outcome == "answered"`.
  - `test_two_answers_same_moment_one_wins` (Review Focus 1): A and B answer concurrently through `asyncio.gather` against the CAS store. One gets room TwiML and the other gets `_HANGUP`. There is exactly one job.
  - `test_legacy_transfer_shape_still_answers` (Review Focus 4): a session saved with `{target_agent_id: 7, target_leg_sid: "CA…", mode: "cold", from_agent_id: 3}` answers correctly.
  - `test_agent_transfer_answer_assigns_conversation`: a single-agent ring with `crm` set gives a job with `assignee_id=7` and `team_id=None`.
- [ ] **Step 2: Run them and watch them fail.**
- [ ] **Step 3: Implement.** Follow the Interfaces block. Update the webhook router's transfer-answer handler to schedule `run_job` (and ACW as today) after building the TwiML. Wire `main.py`.
- [ ] **Step 4: Run** `test_hold_transfer.py`, `test_softphone_router.py` and the whole `features/chat/phone` folder. Expected: all pass, and the existing FIX-15 tests are unchanged.
- [ ] **Step 5: Commit** with `feat(phone): ring an L2 team on transfer; first answer wins`.

### Task 4: No answer → back to L1 with callback; Resume; escalate for callback; call state

**Files:**
- Modify: `backend/apps/backend/src/chatbot/features/chat/phone/hold_transfer.py` (`on_transfer_status`, `_transfer_status_once`, `resume`, new `escalate_callback`, new `call_state`, the webhook router's `/webhooks/phone/transfer/status`)
- Test: `backend/apps/backend/src/chatbot/features/chat/phone/test_hold_transfer.py`

**Interfaces:**
- Consumes: `transfer_legs`, `CallbackJob`, `run_job`, `last_transfer` (Task 3).
- Produces:
  - **`on_transfer_status`:** `async def on_transfer_status(self, caller_sid, leg_sid, status) -> CallbackJob | None`.
    - An unanswered status (`_UNANSWERED`) removes that leg from `targets`. While others ring, nothing else happens.
    - When the last leg ends:
      - `transfer = None` and `last_transfer = {"outcome": "unanswered", ...}`.
      - If `s.legs` (L1 still on), the caller is moved into the room (`_mark_in_room` + redirect to `_room_twiml`).
      - Otherwise, today's apology redirect and session delete.
    - It returns the callback job in both cases.
    - A status for a leg not in `targets` (stale, e.g. our own cancels after an answer or a resume) is ignored and returns None.
  - **The callback job on no answer:**
    - Team ring: `assignee_id=None`, `team_id=<team>`.
    - Agent ring: `assignee_id=<agent>`, `team_id=<that agent's first team or None>`.
    - `label=settings.phone_l2_callback_label`.
    - `note="L2 callback requested by {from_name} for {target_name} (transfer not answered)."`, where `target_name` is the team name or the agent name, and names come from presence/teams with `"Agent #<id>"` / `"Team #<id>"` as fallback.
    - It is None when there is no `conversation_id` or no `crm`.
  - **`resume`:** cancels every leg in `transfer_legs`, clears `transfer`, and makes no job.
  - **`escalate_callback`:** `async def escalate_callback(self, agent_id, call_sid, *, target_agent_id: int | None = None, target_team_id: int | None = None, reason: str = "") -> tuple[dict[str, Any], CallbackJob]`.
    - It uses `_authorise`. A new (not yet converted) session is NOT saved: the call is untouched.
    - Exactly one target, else 422 `"Choose one agent or one team"`.
    - No conversation: 409 `"No conversation is linked to this call"`.
    - `crm` None: 404 `"Team transfer is disabled"`.
    - `reason` is stripped and capped at 200 chars.
    - Note: `"L2 callback requested by {from_name} for {target_name}."` plus `" Reason: {reason}"` when one is given. Same assignee/team rule as no-answer.
    - It returns `({"state": "escalated", "assignee_id": ..., "team_id": ...}, job)`.
  - **`call_state`:** `async def call_state(self, agent_id, call_sid) -> dict[str, Any]`.
    - No alias for the leg gives `{"state": "none"}`.
    - The leg belongs to another agent: 403 `"Not your call"`.
    - Otherwise:

      ```
      {"state": "transferring"|"held"|"in_room", "ringing_agent_ids": [...],
       "team_id": int|None, "last_transfer": <dict|None>}
      ```

      `transferring` applies whenever `transfer` is set.

- [ ] **Step 1: Write the failing tests:**
  - `test_one_leg_unanswered_while_others_ring_does_nothing`.
  - `test_all_unanswered_returns_caller_to_l1_and_queues_callback`. Asserts the caller redirected into the room, `caller_state == "conference"`, `last_transfer.outcome == "unanswered"`, and the job `CallbackJob(conv, None, 4, "l2_callback", "L2 callback requested by Aisyah for L2 Support (transfer not answered).")`.
  - `test_unanswered_after_l1_left_apology_and_callback` (Review Focus 2).
  - `test_agent_ring_unanswered_assigns_that_agent`.
  - `test_resume_cancels_all_legs_without_callback` (Review Focus 3): resume, then the later `canceled` statuses for both legs give None and no redirect.
  - `test_escalate_callback_to_offline_member`: the job has `assignee_id=23`, `team_id=4` and the note with `" Reason: brake noise"`. The call is untouched: no redirect, no session save for a new session.
  - `test_escalate_callback_requires_conversation` (409).
  - `test_escalate_callback_requires_one_target` (422).
  - `test_callback_job_swallows_chatwoot_failure` (Review Focus 5): `FakeCrm.assign_conversation` raises, `run_job` returns normally and logs.
  - `test_call_state_reports_transferring_then_unanswered`.
  - `test_call_state_none_for_unknown_leg`.
- [ ] **Step 2: Run them and watch them fail.**
- [ ] **Step 3: Implement.** Follow the Interfaces block. The transfer-status webhook schedules `run_job` with `BackgroundTasks` and still returns `<Response/>` immediately.
- [ ] **Step 4: Run** the whole `features/chat/phone` folder. Expected: all pass.
- [ ] **Step 5: Commit** with `feat(phone): unanswered L2 transfer returns to L1 and queues a callback`.

### Task 5: Agent API routes

**Files:**
- Modify: `backend/apps/backend/src/chatbot/features/chat/phone/softphone_router.py`
- Test: `backend/apps/backend/src/chatbot/features/chat/phone/test_softphone_router.py`

**Interfaces:**
- Consumes: Task 3 and 4 controller methods.
- Produces:
  - `TransferRequest` gains `target_agent_id: int | None = None` and `target_team_id: int | None = None` (today's required `target_agent_id` becomes optional; the controller enforces exactly one).
  - New `EscalateCallbackRequest(CallActionRequest)`: `target_agent_id: int | None = None`, `target_team_id: int | None = None`, `reason: str = Field("", max_length=200)`.
  - `POST /voice/agent/call/transfer-targets`: a dict from the controller is returned as is; a list is wrapped `{"agents": list}`.
  - `POST /voice/agent/call/escalate-callback` returns the controller's dict and schedules `run_job` in `BackgroundTasks`.
  - `POST /voice/agent/call/state` uses `CallActionRequest` and returns `call_state`.
  - `POST /voice/agent/call/capabilities` adds `"team_transfer": bool` (the flag is on and the controller has `teams`).
  - All new routes use the same `identity_dep` and `_hold_transfer()` gate as hold/resume.

- [ ] **Step 1: Write the failing tests:**
  - `test_transfer_accepts_team_target`;
  - `test_escalate_callback_route_schedules_job`;
  - `test_call_state_route`;
  - `test_capabilities_reports_team_transfer`;
  - `test_transfer_targets_flag_off_shape_unchanged` (`{"agents": [...]}` exactly).
- [ ] **Step 2: Run them and watch them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `features/chat/phone`, then the whole backend suite. Expected: all pass.
- [ ] **Step 5: Commit** with `feat(phone): agent routes for team transfer, escalate-for-callback and call state`.

### Task 6: Softphone panel: grouped picker, escalate for callback, state poll (fork patch 0106)

**Files:**
- Create: `deploy/chatwoot-fork/patches/0106-l2-team-transfer.patch`, applied on top of 0069 and every later patch touching the same files (check with `sh tests/simulate_patch_chain.sh`).
- Test: `deploy/chatwoot-fork/tests/test_l2_team_transfer.py`, plus the patch-chain check.

**Interfaces:**
- Consumes the Task 5 routes, via the same `voiceCallRequest` helper as `fetchTransferTargets`/`transferCall` in 0069:
  - `fetchTransferTargets`, which now may contain `teams`;
  - `transferCall(callSid, {targetAgentId?, targetTeamId?}, mode)`;
  - new `escalateCallback(callSid, {targetAgentId?, targetTeamId?}, reason)`;
  - new `fetchCallState(callSid)`.
- Produces this UI. The copy is exact:
  - The picker is grouped by team, following the spec's sketch:
    - a team header;
    - the row `Ring whole team ({n} online)`, disabled when n = 0;
    - members with `● online` / `○ offline`;
    - `Escalate for callback` on `callback_only` members and on the team row;
    - an `Other colleagues` section.
  - When `capabilities.team_transfer` is false, the picker is exactly today's flat list.
  - Escalate for callback opens a one-line optional input with the placeholder `Reason (optional)`. On success it shows `Escalated to {name} for a callback`.
  - While a transfer rings, the panel shows `Ringing {team name} ({n})…` or `Ringing {name}…`.
  - The panel polls `call/state` every 2000 ms while `transferring` or `held`, and stops on anything else or on call end:
    - When `last_transfer.outcome === 'unanswered'` and the state is `in_room`, it shows `L2 didn't answer — you're back with the caller. Case assigned to L2 for a callback.` and clears `held`/`transferring`.
    - When `last_transfer.outcome === 'answered'`, it keeps today's behaviour (cold: "Call transferred"; warm: stays connected).
  - Strings go through the fork's i18n file used by 0069.

- [ ] **Step 1: Write the failing fork tests.** Each asserts the patch adds:
  - `fetchCallState` and `escalateCallback` exports;
  - the poll interval `2000` and its clear on call end;
  - the exact copy strings above;
  - the gate on `team_transfer`.

  Follow the existing `test_softphone_hold_transfer.py` style.
- [ ] **Step 2: Run them and watch them fail.**
- [ ] **Step 3: Write the patch.** Build it the way earlier fork patches were built in this repo. The sandbox can't clone upstream, so reconstruct context from the existing 0069 patch content.
- [ ] **Step 4: Run** the fork tests plus `sh tests/simulate_patch_chain.sh` for every file 0106 touches. Expected: all pass, and the chain is ok.
- [ ] **Step 5: Commit** with `feat(fork): L2 team transfer picker, escalate for callback and live transfer state (0106)`.

### Task 7: Go-live notes and SIP re-test script

**Files:**
- Create: `docs/testing/2026-12-07-l2-transfer-sip-retest.md`
- Modify: this plan (tick the boxes)

- [ ] **Step 1: Write the re-test document** from the spec's "Testing and go-live" section. It covers:
  - **Prerequisites:**
    - the trunk terminates into Twilio Programmable Voice with our voice webhook (not Elastic SIP Trunking to a PBX);
    - the webhook URL equals `TWILIO_WEBHOOK_BASE_URL`;
    - the "L2 Support" team exists with members;
    - `PHONE_TEAM_TRANSFER_ENABLED=true` and a CRM image with 0106.
  - **Rows, each with expected results:**
    - a known customer calling over SIP (their name is recognised);
    - transfer to a named agent;
    - transfer to "L2 Support" with one answering;
    - two answering at the same moment;
    - nobody answering;
    - L1 pressing Resume while the team rings;
    - escalate for callback to an offline member;
    - the caller hanging up while on hold during a transfer.
  - **Where to read** the logged `From` format and `phone_call_transfer_*` log lines.
- [ ] **Step 2: Run the whole suites.**
  - Backend: `GOOGLE_API_KEY=test-key-not-real uv run pytest -q`.
  - Agent: `cd agent && .venv/bin/python -m pytest -q`.
  - Fork: `cd deploy/chatwoot-fork && python3 -m pytest tests -q`.

  Expected: all pass.
- [ ] **Step 3: Commit** with `docs(phone): L2 transfer go-live and SIP re-test`.

The deploy to Proton (Cloud Build rc26, the env edit and `--recreate`) is the user's and happens after this plan.
