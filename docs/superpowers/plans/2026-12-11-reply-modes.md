# Reply Modes (Phase 2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the composer a "Reply to dealer & team" mode on every channel that emails Escalation Routing contacts and CRM staff with the case history, brings their replies back to the case (forwarding a reply to anyone it left out), and clean up customer email threads (case number, no re-sent quoted history).

**Architecture:** The record of who was emailed lives in **marked private notes** (`escalation_sent`, `dealer_reply`, `team_message`), not in custom attributes: notes are append-only, so the Chatwoot whole-object `custom_attributes` race from Phase 1 cannot occur, and the history builder can trust exactly the notes that carry a marker. One helper writes and reads the marker in two forms (a fixed first line, the default; or `content_attributes.proton_kind`), chosen by `CASE_NOTE_MARKER`. A new backend router sends the team email (`/escalation/team-reply/*`, the agent's own session) and forwards left-out replies (`/escalation/forward-reply/*`, service key, agent-only); the agent marks and links every dealer reply and asks for the forward. Four fork patches add the composer mode, the purple note bubble, the email-thread clean-up and the case number in customer emails.

**Tech Stack:** Python 3.12, FastAPI, pydantic, pytest (backend `uv`, agent venv), respx; Vue 3 in the Chatwoot v4.15.1 fork via `git apply` patches, verified with Python patch-content tests and node-run script logic (no Vue compiler locally); Rails mailer + ERB patch verified with `git apply --check` and `ruby -c` (no Rails locally).

**Spec:** Phase 2 "Reply modes" (R1 to R8) of `docs/superpowers/plans/2026-12-10-pronet-feedback-roadmap.md`, with its "Decisions already made", "Global Constraints" and Review Focus items 1 to 3. Design canvas: https://claude.ai/artifact/J67xqfh9Wo3PipWGxDnAS3 (row D). Decisions by Yuda (10 Dec): the mode works on email, WhatsApp, phone and social; the dealer/team side always goes out by email with the full case history, newest first; the customer side stays on the customer's channel with no history; dealers must reply all and the CRM forwards a reply to anyone it left out. Ruling O3: steps that need live proton are in "Yuda's live steps" at the end, not in tasks.

**Two design choices this plan makes on top of the spec (say so in review if you disagree):**
1. R5's "who was left out" is computed in the **backend**, not the agent. The agent sends the reply's sender, To and Cc; the backend reads the marked notes, picks the group the sender belongs to and intersects with the allowed set. One marker parser (backend) instead of two, and the addresses that reach the SMTP sender are checked where they are sent.
2. R6's mode sits between "Reply" and "Private note" by swapping the upstream two-state `EditorModeToggle` for a fork three-segment toggle **only when the backend answers**; with the flag off the upstream toggle renders unchanged.

## Global Constraints

- Work on a worktree branch off `dec-integration` (the controller names it, e.g. `reply-modes`). Never merge or push to `main`; never push unless asked.
- Every new behaviour is behind a default-off flag; flag off = byte-identical notes, emails and endpoints. Flags in this plan: `TEAM_REPLY_ENABLED` (agent AND backend), `TEAM_REPLY_FORWARD_ENABLED` (agent AND backend), `EMAIL_THREAD_CLEANUP_ENABLED` (Rails/SPA), `CUSTOMER_EMAIL_CASE_FOOTER_ENABLED` (Rails), `CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED` (Rails). Mode setting: `CASE_NOTE_MARKER` = `first_line` (default) | `content_attributes`.
- A new env var goes into the reading service's config (`backend/apps/backend/src/chatbot/platform/config.py`, `agent/app/config.py`, or the `x-chatwoot-env` block of `deploy/docker-compose.tenant.yml` for Rails) and into `deploy/tenants/example.env`, names verbatim. Agent and backend read the same tenant env file, so one line serves both.
- Nothing internal (history, dealer text, notes, CRM links) ever reaches the customer: the customer's address is never an allowed or forwarded recipient, even when it is also a staff or dealer address.
- "Reply to dealer & team" and forwards reach only Escalation Routing contacts and CRM staff (Chatwoot agents); any other address is refused.
- Every user-supplied string is HTML-escaped (`escalation_email._e`) before it enters HTML; multi-line text uses `white-space:pre-wrap`; header values have whitespace (CR/LF included) collapsed.
- No new custom attributes and no new labels in this phase. A send and the note that records it run under `escalation_round_lock.round_lock(conv_id)`, inside a shielded task (Phase 1's rule: a disconnecting caller must not cancel between "sent" and "recorded").
- Background work in the agent never raises for "nothing to do"; it logs and skips. Logs carry ids, never message bodies or addresses beyond what existing logs already carry.
- Never print, echo or write secret values. Prod env edits are handed to Yuda as commands.
- Fork patches: numbers 0120 to 0123. A hunk on an upstream file is written against the state after every earlier patch that touches that file (chains listed per task) and checked with `git apply --check` on that rebuilt state; the result goes in the task report.
- Test commands (from the worktree root): backend `cd backend/apps/backend && GOOGLE_API_KEY=test-key-not-real uv run pytest <path> -q` (full suite: add `--ignore=src/chatbot/test_p9_task7_feature_flag_unification.py`); agent `cd agent && .venv/bin/python -m pytest <path> -q`; fork `cd deploy/chatwoot-fork && python3 -m pytest tests -q` and `sh tests/simulate_patch_chain.sh <file>`. Prefix `rtk proxy` when you need full output.
- `backend/...` below means `backend/apps/backend/src/chatbot`.
- Commit messages end with exactly:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01G1vXq4x8bQcB9en2gAnrbN
  ```

## Review Focus

1. **Internal content reaching the customer.** The customer's own address shows up as a staff or dealer CC, or in a forged note's `Recipients:` line; or an agent in dealer mode presses Enter and Chatwoot's own send fires. Expected: the customer never receives the team email, a forward or the history, and dealer mode never calls Chatwoot's message API. Pinned: Task 5 `test_customer_address_never_allowed`, Task 7 `test_customer_never_forwarded`, Task 8 `test_customer_reply_never_forwarded`, Task 9 `test_send_reply_is_blocked_in_team_mode`.
2. **Echoes and forward loops.** The `team_message` note and the forward note fire `message_created` back into the agent; a forwarded copy can land back in the CRM inbox; two undetected auto-responders can answer each other's forwards. Expected: no link, no forward and no second email from any of these, and at most 5 forwards per case per hour. Pinned: Task 8 `test_outgoing_note_echo_does_nothing`, `test_forward_copy_coming_back_is_not_forwarded_again`, `test_forward_sent_once_per_reply`, `test_forward_capped_per_case`.
3. **Arbitrary recipients.** An agent types an outside address, or an agent-typed note imitates the marker with an outside address. Expected: the POST is a 422 naming the address, and the forward ignores the address. Pinned: Task 6 `test_outside_address_refused`, Task 7 `test_forged_note_outside_address_never_forwarded`, Task 9 `test_picker_offers_only_allowed`.
4. **A case with several dealer replies.** Today only the first internal reply is linked (the `escalation_replied_at` stamp blocks the rest), which would drop every later answer in a team conversation. Expected with `TEAM_REPLY_ENABLED`: every reply is linked; the stamp, label, SLA acknowledgement and AI draft still happen once. Pinned: Task 3 `test_second_reply_is_linked_when_team_reply_enabled`.
5. **Hostile or huge text in the team email.** A dealer reply containing `<img src=x onerror=alert(1)>`, a 5000-character message, a 300-message conversation. Expected: shown as text, each history entry capped at 2000 characters, at most 50 entries, at most 10 page reads. Pinned: Task 5 `test_render_team_reply_escapes_message_and_history`, Task 4 `test_long_text_capped`, `test_pages_past_twenty_messages`, Task 7 `test_forward_body_starts_with_banner_and_escapes_text`.

---

## File map

| File | Responsibility | Task |
|---|---|---|
| `contracts/case_note_markers.json`, `contracts/quoted_trail.json` (create) | Golden cases shared by backend, agent and fork tests | 1, 4 |
| `backend/.../features/chat/case_notes.py` (create) | Write/read marked notes in both forms | 1 |
| `backend/.../platform/config.py`, `deploy/tenants/example.env` (modify) | Phase 2 backend settings | 1, 7 |
| `backend/.../features/chat/escalation_notifier.py`, `escalate_dialog_router.py` (modify) | Report who each leg reached; mark the round note | 2 |
| `agent/app/services/case_notes.py` (create), `agent/app/services/escalation_replies.py`, `agent/app/config.py` (modify) | Mark dealer replies, link every reply, ask for the forward | 3, 8 |
| `backend/.../features/chat/quoted_trail.py`, `case_history.py` (create); `escalation_content.py`, `escalation_email.py` (modify) | Quoted-trail port, history builder, `HistoryEntry` | 4 |
| `backend/.../features/chat/escalation_contacts.py`, `team_reply_recipients.py` (create); `crm_links.py`, `escalation_router.py`, `escalation_email.py` (modify) | Allowed and suggested recipients, case Reply-To, team and forward emails | 5, 7 |
| `backend/.../features/chat/team_reply_router.py` (create), `backend/.../main.py` (modify) | GET/POST team reply, POST forward | 6, 7 |
| `deploy/scripts/add-tenant.sh`, `deploy/caddy/tenants/default.caddy`, `deploy/chatwoot-fork/tests/test_caddy_backend_routes.py` (modify) | Route `/escalation/team-reply/*` publicly, nothing else | 6 |
| `agent/app/clients/proton.py` (modify) | `forward_reply()` | 8 |
| `deploy/chatwoot-fork/patches/0120-team-reply-composer.patch` + test | Composer mode | 9 |
| `deploy/chatwoot-fork/patches/0121-marked-note-bubble.patch` + test | Purple marked notes | 10 |
| `deploy/chatwoot-fork/patches/0122-email-thread-cleanup.patch` + test; `deploy/docker-compose.tenant.yml` | Quoted reply off, trails collapsed | 11 |
| `deploy/chatwoot-fork/patches/0123-customer-email-case-number.patch` + test; `deploy/docker-compose.tenant.yml` | Footer and subject case number | 12 |
| `scripts/ops/proton_deploy_reply_modes.sh`, its test, `scripts/ops/patches/{backend,agent}-reply-modes.patch`, `docs/runbooks/proton-reply-modes-deploy.md` (create) | Deploy kit | 13 |

Order: 1 → (2, 3, 4, 5 in any order) → 6 → 7 → 8; 9 after 6; 10 after 1; 11 after 4 and 9; 12 any time; 13 last.

---

### Task 1: Marked case notes (R2 core)

**Files:**
- Create: `backend/.../features/chat/case_notes.py`, `contracts/case_note_markers.json`
- Modify: `backend/.../platform/config.py` (a `# --- Phase 2: reply modes ---` block after `escalation_reply_to_template`), `deploy/tenants/example.env` (a block after `ESCALATE_DIALOG_ENABLED`)
- Test: `backend/.../features/chat/test_case_notes.py`

**Interfaces:**
- Produces (`case_notes.py`):
  ```python
  NoteKind = Literal["escalation_sent", "dealer_reply", "team_message"]
  MarkerMode = Literal["first_line", "content_attributes"]
  MARKER_LINES: dict[NoteKind, str] = {"escalation_sent": "[Escalation sent]",
      "dealer_reply": "[Dealer reply]", "team_message": "[To dealer & team]"}
  KIND_ATTR = "proton_kind"; RECIPIENTS_ATTR = "recipients"

  @dataclass(frozen=True)
  class MarkedNote:
      kind: NoteKind
      sender: str | None                     # the "From:" header value
      groups: tuple[tuple[str, ...], ...]    # one per "Recipients:" header, lowercased
      body: str
      @property
      def recipients(self) -> tuple[str, ...]: ...   # union of groups, first-seen order

  def marker_mode(settings: Any) -> MarkerMode
  def build_note(kind: NoteKind, body: str, *, sender: str,
                 groups: Sequence[Sequence[str]] = (), mode: MarkerMode) -> dict[str, Any]
  def read_note(message: dict[str, Any]) -> MarkedNote | None
  async def post_note(chatwoot_request: _CWRequest, conv_id: str, payload: dict[str, Any]) -> bool
  ```
- Produces (settings): `team_reply_enabled: bool = False`, `case_note_marker: str = "first_line"`.

The note grammar (the contract every later task, the agent and the fork read):

```
[To dealer & team]                      <- marker line, first_line mode only
From: Yuda                              <- always written (blank sender -> "Proton CRM")
Recipients: pj@dealer.example, pic@proton.example   <- zero or more headers, one per group
                                        <- one blank line
Please confirm the part ETA.            <- body, verbatim
```

- `build_note` returns `{"content": ..., "message_type": "outgoing", "private": True}`, plus in `content_attributes` mode `"content_attributes": {"proton_kind": kind, "recipients": [union]}` (`recipients` only for `escalation_sent`/`team_message`) and no marker line. Head = [marker line if first_line] + the `From:` line + the `Recipients:` lines; `content = "\n".join(head) + "\n\n" + body`. The `From:` line is always written so a body is never at the top of the content, where its first lines could be read as headers. Header values: whitespace (CR/LF included) collapsed; addresses stripped, lowercased, de-duplicated, and dropped when they lack `@` or contain whitespace or a comma; an empty group writes no line.
- `read_note`: `None` unless `message["private"] is True`. Kind = `content_attributes.proton_kind` when it is a valid kind, else the first content line (trailing spaces/`\r` stripped) equal to a `MARKER_LINES` value, else `None`. After the marker (or from the top in `content_attributes` form) read consecutive `From: `/`Recipients: ` lines; one following blank line is skipped; the rest is `body`. No `Recipients:` line but a list in `content_attributes.recipients` → one group from it. Never raises.
- `marker_mode`: `"content_attributes"` only when `settings.case_note_marker` equals it (case-insensitive, stripped); anything else is `"first_line"`.
- `post_note`: `POST /conversations/{conv_id}/messages` with the payload through `chatwoot_request`; True when the answer is not None; never raises.

- [ ] **Step 1: Write `contracts/case_note_markers.json`.** An object with `"_comment"` (one line: shared by backend, agent and fork tests; change all three together) and two lists. `"build"`: cases `{name, kind, body, sender, groups, mode, payload}`, at least: team_message first_line, team_message content_attributes, escalation_sent with two groups, dealer_reply first_line (`sender "Komang <a@test>"`, body `"We fixed it."` → content `"[Dealer reply]\nFrom: Komang <a@test>\n\nWe fixed it."`), dealer_reply content_attributes (content `"From: Komang <a@test>\n\nWe fixed it."`, attributes `{"proton_kind": "dealer_reply"}`), a sender containing `"\r\nRecipients: evil@x.test"` (collapsed into the From line, no extra group). `"read"`: cases `{name, message, expected}` with `expected` null or `{kind, sender, groups, body}`, at least: each build payload read back; a public message carrying the marker → null; an unmarked private note → null; `"[Dealer reply]"` in the middle of a note → null; a content_attributes note whose `recipients` list is the only source → one group; uppercase addresses → lowercased.

- [ ] **Step 2: Write the failing tests** in `test_case_notes.py`: `test_build_matches_golden` and `test_read_matches_golden` (parametrised over the JSON), plus

  ```python
  def test_body_lines_never_become_headers():
      payload = build_note("dealer_reply", "Recipients: evil@x.test\n\nhi",
                           sender="Komang <a@test>", mode="first_line")
      note = read_note(payload)
      assert note.groups == () and note.body == "Recipients: evil@x.test\n\nhi"

  def test_marker_mode_defaults_to_first_line():
      assert marker_mode(SimpleNamespace(case_note_marker="")) == "first_line"
      assert marker_mode(SimpleNamespace(case_note_marker=" Content_Attributes ")) == "content_attributes"
      assert marker_mode(SimpleNamespace(case_note_marker="bogus")) == "first_line"

  async def test_post_note_never_raises():
      async def boom(*a, **k): raise RuntimeError("down")
      assert await post_note(boom, "335", {"content": "x"}) is False

  def test_phase2_settings_default_off_and_documented(monkeypatch):
      for name in ("TEAM_REPLY_ENABLED", "CASE_NOTE_MARKER"):
          monkeypatch.delenv(name, raising=False)
      s = Settings(_env_file=None)
      assert s.team_reply_enabled is False and s.case_note_marker == "first_line"
      env = EXAMPLE_ENV.read_text()
      assert "\nTEAM_REPLY_ENABLED=false\n" in env and "\nCASE_NOTE_MARKER=first_line\n" in env
  ```

- [ ] **Step 3: Run** `GOOGLE_API_KEY=test-key-not-real uv run pytest src/chatbot/features/chat/test_case_notes.py -q`. Expected: FAIL (module missing).
- [ ] **Step 4: Implement** `case_notes.py` (module docstring: why notes and not attributes, the grammar, why the reader accepts both forms whatever the mode: switching `CASE_NOTE_MARKER` must not orphan notes already written), the two settings, and the example.env block (`TEAM_REPLY_ENABLED=false` with a comment naming the agent AND the backend as readers and that it needs `ESCALATION_REPLY_TO_TEMPLATE`; `CASE_NOTE_MARKER=first_line` with a comment: switch to `content_attributes` only after the live check that Chatwoot keeps `content_attributes` on API-created private notes).
- [ ] **Step 5: Run** the file again. Expected: PASS.
- [ ] **Step 6: Commit** `feat(reply-modes): marked case notes (first line or content_attributes)`.

---

### Task 2: The Escalate dialog's note is marked (R2, backend)

**Files:**
- Modify: `backend/.../features/chat/escalation_notifier.py` (`notify_targets`), `backend/.../features/chat/escalate_dialog_router.py` (`_locked_round`'s note)
- Test: `backend/.../features/chat/test_escalation_notify_targets.py`, `backend/.../features/chat/test_escalate_dialog_router.py` (extend `FakeNotifier` to fill `sent_to`)

**Interfaces:**
- Consumes: `case_notes.build_note`, `post_note`, `marker_mode` (Task 1).
- Produces: `EscalationNotifier.notify_targets(..., attach_files: bool = True, sent_to: dict[str, list[str]] | None = None) -> dict[str, bool]`. When `sent_to` is given, every leg whose result is True gets `sent_to[key] = to + cc` as routed, minus `blocked_recipients(settings)`, lowercased, de-duplicated, To first. Failed legs get no entry. Return value unchanged.
- Produces: with `TEAM_REPLY_ENABLED`, the dialog's round note is `build_note("escalation_sent", <today's _round_note text>, sender=<agent name or "Proton CRM">, groups=[sent_to[k] for k in ok], mode=marker_mode(settings))` posted with `post_note(chatwoot_request, ...)`. The label path of `/escalation/notify` posts no round note today and is not changed: a dealer reply to a label-only escalation is linked (Task 3) but has no group to forward within (Task 7).

- [ ] **Step 1: Write the failing tests.**
  - `test_notify_targets_reports_sent_to_for_ok_legs_only` (notifier): a PIC leg with `escalation_cc_pic=True` (`pic@p.example`, CC `picc@p.example`) that sends, a dealer leg whose `send()` returns False; assert `sent_to == {"dept:aftersales": ["pic@p.example", "picc@p.example"]}` and the return dict is what it was before.
  - `test_escalation_note_is_marked_with_recipients` (dialog, `team_reply_enabled=True`, default mode): POST departments `["aftersales"]`, dealers `["pj"]`, both legs ok; the note write is a `POST /conversations/335/messages` through the fake `chatwoot_request` whose `content` starts with `"[Escalation sent]\nFrom: Yuda\nRecipients: pic@p.example, picc@p.example\nRecipients: pj@d.example\n\nEscalation email sent for case #335 to "` and `private is True`; `read_note(payload).groups` has the two groups; `post_private_note` is not called.
  - `test_escalation_note_content_attributes_mode`: same with `case_note_marker="content_attributes"`: content starts `"From: Yuda\nRecipients: "`, `content_attributes == {"proton_kind": "escalation_sent", "recipients": ["pic@p.example", "picc@p.example", "pj@d.example"]}`.
  - `test_failed_leg_is_not_in_note_recipients`: the dealer leg fails → one `Recipients:` line, and the round text still names the failure.
  - `test_round_note_unchanged_with_team_reply_off`: flag off → `post_private_note` called with exactly today's text, and no `/messages` POST through `chatwoot_request`.
- [ ] **Step 2: Run** both files. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** `notify_targets` fills `sent_to` beside `results[key] = ok`. The dialog passes a fresh dict, reads `_agent_name` once (already read for the round), and picks the note path by `settings.team_reply_enabled`. Keep the note posting fail-open as today. Update the dialog's module docstring step 6 with one sentence on the marker.
- [ ] **Step 4: Run** both files plus `test_escalation_router.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(reply-modes): mark the Escalate dialog's round note with who was emailed`.

---

### Task 3: Dealer replies are marked, and every one is linked (R2, agent)

**Files:**
- Create: `agent/app/services/case_notes.py`
- Modify: `agent/app/config.py` (beside `escalation_reply_linking_enabled`), `agent/app/services/escalation_replies.py` (`maybe_link_escalation_reply`), `deploy/tenants/example.env` (comment on the Task 1 block: the agent reads both settings too)
- Test: `agent/tests/test_escalation_reply_team_mode.py` (create; reuse the respx stubs of `test_escalation_reply_linking.py`)

**Interfaces:**
- Consumes: the note grammar and `contracts/case_note_markers.json` (Task 1).
- Produces (`agent/app/services/case_notes.py`, a writer only; the agent never reads markers): `build_note(kind: str, body: str, *, sender: str, groups: Sequence[Sequence[str]] = (), mode: str) -> tuple[str, dict | None]` returning `(content, content_attributes)` byte-identical to the backend's `build_note` payload for the same inputs; `mode` is normalised by the backend's `marker_mode` rule (only `"content_attributes"`, case-insensitive and stripped, selects that form).
- Produces (agent settings): `team_reply_enabled: bool = False`, `case_note_marker: str = "first_line"`.

Behaviour with `TEAM_REPLY_ENABLED` (internal sender, not an auto-reply):
- the `escalation_replied_at` stamp no longer stops the link: every reply is posted as `build_note("dealer_reply", text, sender=f"{sender_name} <{sender_email}>", mode=settings.case_note_marker)` via `create_message(case_id, content, private=True, content_attributes=attrs)`;
- the stamp, the `escalation_replied` label, `record_acknowledgement` and the AI draft run only when the case had no stamp before this reply (unchanged first-reply semantics);
- auto-replies and customer replies are unchanged and unmarked.
With the flag off every line of today's behaviour is unchanged, including `"Reply from {name} <{email}>:\n\n{text}"`.

- [ ] **Step 1: Write the failing tests:**
  - `test_agent_marker_matches_backend_golden`: for every `"build"` case in `contracts/case_note_markers.json`, `build_note(...)` returns the golden `content` and `content_attributes` (None when the golden payload has none).
  - `test_dealer_reply_note_is_marked`: flag on, default mode; the POST to `/conversations/42/messages` has `content == "[Dealer reply]\nFrom: Komang <a@test>\n\nWe fixed it."`, `private is True` and no `content_attributes`.
  - `test_dealer_reply_note_content_attributes_mode`: `content == "From: Komang <a@test>\n\nWe fixed it."`, `content_attributes == {"proton_kind": "dealer_reply"}`.
  - `test_second_reply_is_linked_when_team_reply_enabled`: conversation already carries `escalation_replied_at`; the note is posted; no `custom_attributes` POST, no label POST on 42, no `/escalation/acknowledge` call, no `/assist/suggest` call.
  - `test_second_reply_still_skipped_with_team_reply_off`: same case, flag off → no message POST on 42.
  - `test_dealer_reply_note_unchanged_with_team_reply_off`: content is exactly `"Reply from Komang <a@test>:\n\nWe fixed it."`.
  - `test_team_reply_settings_default_off`: with both env vars deleted, `Settings()` gives `False` and `"first_line"`.
- [ ] **Step 2: Run** `cd agent && .venv/bin/python -m pytest tests/test_escalation_reply_team_mode.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Module docstring for `case_notes.py`: a copy of the backend writer because the services share no code; the golden file is what keeps them equal. In `maybe_link_escalation_reply` keep a `first_reply = not existing.get(_REPLIED_ATTR)` and branch on it. Keep note-then-stamp ordering.
- [ ] **Step 4: Run** the new file and every `tests/test_escalation_reply_*.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(reply-modes): mark dealer replies and link every reply when team reply is on`.

---

### Task 4: Case history builder (R3)

**Files:**
- Create: `contracts/quoted_trail.json`, `backend/.../features/chat/quoted_trail.py`, `backend/.../features/chat/case_history.py`
- Modify: `backend/.../features/chat/escalation_content.py` (`_collect_messages` gains keyword parameters; export `collect_messages`), `backend/.../features/chat/escalation_email.py` (add `HistoryEntry`)
- Test: `backend/.../features/chat/test_quoted_trail.py`, `backend/.../features/chat/test_case_history.py`, `agent/tests/test_escalation_reply_parsing.py` (one golden test)

**Interfaces:**
- Consumes: `case_notes.read_note` (Task 1); `escalation_content._sender_name`, `_stamp`, `_zone`, `_as_dict`; `escalation_attachments._name` (same service: private imports are this codebase's existing practice).
- Produces:
  ```python
  # quoted_trail.py -- a port of agent/app/services/escalation_replies.strip_quoted_trail, same rules
  def strip_quoted_trail(text: str) -> str

  # escalation_content.py (defaults keep every Phase 1 caller byte-identical)
  async def collect_messages(request: _CWRequest, conv_id: str, *, max_fetches: int = 5,
                             enough: Callable[[list[dict[str, Any]]], bool] | None = None) -> list[dict[str, Any]]

  # escalation_email.py
  HistoryKind = Literal["customer", "agent", "dealer_reply", "team_message", "escalation_sent"]
  @dataclass(frozen=True)
  class HistoryEntry:
      at: str          # "10 Dec, 09:02", tenant-local (escalation_content._stamp)
      who: str         # "Ahmad", "Yuda", "Proton", "Komang"
      to: str | None   # agent reply: the customer's name; team_message/escalation_sent: recipients joined ", "
      text: str        # quoted trail removed, at most 2000 characters ("…" appended when cut)
      kind: HistoryKind

  # case_history.py
  HISTORY_LIMIT = 50; HISTORY_MAX_FETCHES = 10; ENTRY_TEXT_LIMIT = 2000
  def history_entry(msg: dict[str, Any], *, tz: ZoneInfo, customer_name: str | None) -> HistoryEntry | None
  async def build_history(chatwoot_request: _CWRequest, conv_id: str, *, settings: Settings,
                          customer_name: str | None = None) -> list[HistoryEntry]   # newest first, never raises
  ```

`history_entry` rules: `message_type` 0 and not private → `customer` (who = `_sender_name`, text through `strip_quoted_trail`); 1 and not private → `agent` (who = `_sender_name`, so the bot is "Proton"; to = `customer_name or "Customer"`); private → `read_note`: unmarked → None; `dealer_reply` → who = the name part of `sender` (`"Komang <a@test>"` → `"Komang"`, none → `"Dealer"`), to None; `team_message`/`escalation_sent` → who = `sender or "Proton CRM"`, to = recipients joined; any other `message_type` (activity 2, template 3) → None. Empty text with attachments → `"sent a photo (dashboard.jpg)"` / `"sent a file (invoice.pdf)"` for one, `"sent 3 files (a.jpg, b.pdf, c.png)"` for several (names from `_name`, image = `file_type == "image"` or `content_type` starting `image/`). Still empty → None. `build_history` sorts by `created_at` then id, newest first, and stops paging when `HISTORY_LIMIT` entries exist (`enough=`) or after `HISTORY_MAX_FETCHES` reads.

- [ ] **Step 1: Write `contracts/quoted_trail.json`** (`_comment` plus a list of `{name, input, expected}`): every case already in `agent/tests/test_escalation_reply_parsing.py`, plus an Outlook `From:/Sent:/To:/Subject:` block, a `From:` line in prose (not cut), an underscores separator, `-----Original Message-----`, a trailing `>` block, a top-quote with no new text (returned unchanged, stripped).
- [ ] **Step 2: Write the failing tests:** `test_strip_quoted_trail_matches_golden` in the agent file and `test_matches_golden` in `test_quoted_trail.py` (both parametrised over the JSON); in `test_case_history.py`, with a fake request serving pages by path:
  - `test_history_newest_first`: three public messages at t=1,2,3 → `[e.text for e in h] == ["third", "second", "first"]`.
  - `test_unmarked_private_notes_excluded`: a private note `"internal only"` → absent.
  - `test_dealer_reply_and_escalation_included`: a first_line `dealer_reply` note and a `content_attributes` `escalation_sent` note → kinds `dealer_reply` (who `"Komang"`) and `escalation_sent` (to `"pic@p.example, pj@d.example"`), bodies without the marker or headers.
  - `test_quoted_trail_removed`: incoming `"Yes.\n\nOn Tue, Proton wrote:\n> old"` → text `"Yes."`.
  - `test_pages_past_twenty_messages`: newest page ids 41..60, `?before=41` serves 21..40, `?before=21` serves 1..20 (all public); `len(h) == 50`, `h[0]` is id 60, the requested paths include `?before=41` and `?before=21`, and `?before=1` is never requested.
  - `test_attachment_only_message_named`, `test_activity_rows_excluded`, `test_long_text_capped` (a 5000-char message → `len(text) == 2001` ending `"…"`), `test_chatwoot_failure_gives_empty_history` (request raises → `[]`).
- [ ] **Step 3: Run** both backend files and the agent test. Expected: backend FAIL (modules missing); the agent golden test PASSES (it pins today's function).
- [ ] **Step 4: Implement** the port (module docstring: copied, not imported, from the agent; `contracts/quoted_trail.json` keeps the two and the fork's JS copy equal), the `collect_messages` keywords, `HistoryEntry`, and `case_history.py` (docstring: what is included and why unmarked notes never are, the paging bound).
- [ ] **Step 5: Run** the three files plus `test_escalation_content.py` and `test_escalate_dialog_router.py`. Expected: PASS.
- [ ] **Step 6: Commit** `feat(reply-modes): case history builder (newest first, marked notes only)`.

---

### Task 5: Team-reply recipients and the team email (R4, part 1)

**Files:**
- Create: `backend/.../features/chat/escalation_contacts.py`, `backend/.../features/chat/team_reply_recipients.py`
- Modify: `backend/.../features/chat/escalation_router.py` (`_scan_contacts` delegates to `scan_contacts`), `backend/.../features/chat/crm_links.py` (add `case_reply_to`), `backend/.../features/chat/escalation_notifier.py` (`_reply_to_for` delegates to it), `backend/.../features/chat/escalation_email.py` (add `render_team_reply`)
- Test: `backend/.../features/chat/test_team_reply_recipients.py`, `backend/.../features/chat/test_crm_links.py`, `backend/.../features/chat/test_escalation_email.py`

**Interfaces:**
- Consumes: `HistoryEntry` (Task 4); `EscalationContent`, `RenderedEmail`, `_e` (Phase 1).
- Produces:
  ```python
  # escalation_contacts.py
  async def scan_contacts(pic_store: PicStore | None, dealer_store: DealerStore | None
                          ) -> tuple[list[dict[str, str]], bool]   # the body of today's _scan_contacts, moved
  async def read_agents(chatwoot_request: _CWRequest) -> list[dict[str, Any]]      # GET /agents; [] on failure
  def staff_contacts(agents: list[dict[str, Any]]) -> list[dict[str, str]]       # {"email","name","kind":"staff"}
  def agent_display_name(agents: list[dict[str, Any]], user_id: int) -> str | None

  # crm_links.py
  def case_reply_to(settings: Any, conv_id: str) -> str | None   # ESCALATION_REPLY_TO_TEMPLATE.format(conv_id=...); None when blank or invalid

  # team_reply_recipients.py
  @dataclass(frozen=True)
  class Recipient:
      email: str; name: str; kind: Literal["pic", "dealer", "staff"]
      def as_dict(self) -> dict[str, str]
  def own_addresses(settings: Any, conv_id: str) -> set[str]       # case_reply_to + parseaddr(smtp_from), lowercased
  async def allowed_recipients(*, pic_store, dealer_store, agents: list[dict[str, Any]],
                               customer_email: str | None, own: set[str]) -> dict[str, Recipient]
  async def suggested_recipients(notified: dict[str, str], *, pic_store, dealer_store,
                                 allowed: dict[str, Recipient]) -> tuple[list[Recipient], list[Recipient]]

  # escalation_email.py
  TEAM_REPLY_FOOTER = ("Reply all so everyone keeps the same history. Your reply is added to "
                       "case #{conv_id} and is not sent to the customer.")
  def render_team_reply(content: EscalationContent, *, history: Sequence[HistoryEntry], message: str,
                        agent_name: str | None, target_label: str | None, crm_link: str | None) -> RenderedEmail
  ```
- `allowed_recipients`: the `scan_contacts` entries plus `staff_contacts(agents)`, keyed by lowercased email (first entry wins), minus the customer's address and `own`. Degraded store reads give fewer entries, never an exception.
- `suggested_recipients`: in `notified` key order, `dept:<slug>` → the PIC's email to To, its `cc_emails` to Cc; `dealer:<slug>` → the dealer's `emails` to To, its `cc_emails` to Cc. Only addresses in `allowed`; Cc minus To; no duplicates.
- `render_team_reply` subject: `[CASE-n] Re: Escalation: <target_label> · <customer> · <model>`, or `[CASE-n] Case update · <customer> · <model>` when `target_label` is None; empty parts drop with their ` · `; whitespace collapsed per part as `_subject` does. Body (HTML, same table/inline-style idiom as `render_internal`; text part in the same order): banner "Proton Customer Care · Dealer & team"; "Message from <agent or 'the agent'>" box (pre-wrap); CRM link button when `crm_link`; Case/Customer/Vehicle facts; "Case history (newest first)" rows `at | who → to | text` (pre-wrap) only when `history` is non-empty; footer `TEAM_REPLY_FOOTER`.

- [ ] **Step 1: Write the failing tests:**
  - `test_customer_address_never_allowed`: the customer's address is also a Chatwoot agent's email and a dealer CC → absent from `allowed_recipients`.
  - `test_staff_from_chatwoot_agents_allowed` (kind `"staff"`), `test_own_addresses_excluded` (the case Reply-To and `"Proton <crm@proton.example>"`'s address), `test_store_failure_gives_fewer_recipients`.
  - `test_suggested_from_notified_targets`: notified `{"dept:aftersales": ..., "dealer:pj": ...}` → To `[pic, pj]`, Cc `[picc, pjcc]`; `test_suggested_skips_addresses_not_allowed`.
  - `test_case_reply_to_formats` (`"crm+case{conv_id}@proton.example"` → `"crm+case335@proton.example"`), `test_case_reply_to_blank_or_invalid_is_none`.
  - `test_render_team_reply_escapes_message_and_history`: message `<img src=x onerror=alert(1)>` and a history text `<script>` → HTML contains `&lt;img` and `&lt;script&gt;`, never `<img src=x`.
  - `test_render_team_reply_footer_exact`: text and HTML both contain `TEAM_REPLY_FOOTER.format(conv_id="335")`.
  - `test_history_section_absent_when_empty`, `test_history_rows_newest_first` (rows keep the given order), `test_team_subject_without_targets` (`"[CASE-335] Case update · Ahmad · Proton X50"`), `test_team_subject_collapses_newlines`.
  - Existing `/escalation/contacts` tests stay green unchanged (the move is behaviour-neutral).
- [ ] **Step 2: Run** the three files. Expected: FAIL.
- [ ] **Step 3: Implement.** Move the scan; repoint the notifier and router to the shared helpers without changing their output.
- [ ] **Step 4: Run** the three files plus `test_escalation_router.py`, `test_escalation_contacts.py`, `test_escalation_notifier.py`, `test_escalation_notify_targets.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(reply-modes): team-reply recipients and the dealer & team email`.

---

### Task 6: Team-reply endpoints and the Caddy route (R4, part 2)

**Files:**
- Create: `backend/.../features/chat/team_reply_router.py`
- Modify: `backend/.../main.py` (mount beside the Escalate dialog router, inside the same `if chatwoot_client is not None:` block, `email_sender=email_sender`), `deploy/scripts/add-tenant.sh` and `deploy/caddy/tenants/default.caddy` (every `@proton_backend path` matcher gains `/escalation/team-reply/*`; the comment above each becomes `# /escalation/dialog/* and /escalation/team-reply/* ONLY, never /escalation/*:` and names forward-reply among the service-to-service routes), `deploy/chatwoot-fork/tests/test_caddy_backend_routes.py`
- Test: `backend/.../features/chat/test_team_reply_router.py` (fakes in the style of `test_escalate_dialog_router.py`: one ordered effects list, RBAC on, identity override)

**Interfaces:**
- Consumes: Tasks 1, 4, 5; `escalate_dialog_router._one_page_reader` (shares message pages between `build_content` and `build_history`); `escalation_content.build_content`; `escalation_targets.notified_targets`, `target_name`, `join_names`; `round_lock`; data scope + PII dependencies exactly as the dialog router builds them.
- Produces:
  ```python
  class TeamReplyIn(BaseModel):
      to: list[str] = Field(min_length=1, max_length=20)
      cc: list[str] = Field(default_factory=list, max_length=20)
      message: str = Field(min_length=1, max_length=5000)
      include_history: bool = True

  def build_team_reply_router(*, chatwoot_request: _CWRequest, settings: Settings,
      email_sender: SmtpEmailSender, pic_store: PicStore | None, dealer_store: DealerStore | None,
      repo: AuthzRepository | None = None, validator: TokenValidator | None = None) -> APIRouter
  ```
  - `GET /escalation/team-reply/{conversation_id}/recipients` → `{"case_no": "335", "subject": str, "suggested_to": [Recipient.as_dict()], "suggested_cc": [...], "allowed": [...]}` (`allowed` sorted by kind then name). Builds content through a reader that answers every `/messages` path with an empty page (no message reads when an agent opens a conversation); the subject's customer name goes through the caller's `PiiPolicy`.
  - `POST /escalation/team-reply/{conversation_id}` with `TeamReplyIn` → `{"sent": true, "to": [...], "cc": [...]}`.
  - `target_label` for the subject = `join_names([target_name(k) for k in notified_targets(attrs, labels)])` or None.

POST order: flag (404 `"Team reply is disabled (TEAM_REPLY_ENABLED=false)"`) → session + `cases.manage` → blank message after strip is 422 → conversation in scope (404/502, the dialog's rule) → `case_reply_to` None is 409 `"Replies could not reach the case: ESCALATION_REPLY_TO_TEMPLATE is not set"` → addresses stripped and lowercased, Cc minus To, every one in `allowed` or 422 `"Not an Escalation Routing contact or CRM staff: <address>"` → shielded task under `round_lock(conv_id)`: content (agent name via `read_agents`/`agent_display_name`), history when asked, `render_team_reply`, `await asyncio.to_thread(email_sender.send, to=..., cc=..., subject=..., body=text, attachments=[], reply_to=..., html=html)`; not True → 502 `"The email was not sent; nothing was recorded"` and no note; True → `post_note(build_note("team_message", message, sender=agent name, groups=[to + cc], mode=marker_mode(settings)))`, a failed note is logged (the email went). Never writes attributes or labels. GET is the same up to the reply-to check (GET also 409s, so the composer hides the mode rather than offering a send that cannot round-trip).

- [ ] **Step 1: Write the failing tests:**
  - `test_outside_address_refused`: `to=["stranger@else.example"]` → 422 whose detail names it; nothing sent, no note.
  - `test_customer_address_never_allowed`: the customer's address is also a staff address; posting it in Cc → 422.
  - `test_history_included_only_when_asked`: `include_history=False` → neither part of the sent mail has "Case history"; True → both do, newest message first.
  - `test_note_records_recipients`: the note's `read_note(...)` is `team_message`, sender `"Yuda"`, one group `to + cc`, body the message.
  - `test_works_for_whatsapp_and_phone_cases`: a `Channel::Whatsapp` and a phone (`Channel::Api` phone) conversation with no customer email → 200, mail sent to the picked addresses only.
  - `test_routes_404_when_flag_off`, `test_requires_session_and_permission` (401 with RBAC off), `test_out_of_scope_case_is_404`, `test_reply_to_template_required` (GET and POST 409).
  - `test_send_refused_records_no_note`: `send()` returns False → 502, no `/messages` POST.
  - `test_team_reply_writes_no_labels_or_attributes`: the effects list holds only the send and one note.
  - `test_get_recipients_shape`: suggested from the record, allowed without the customer, subject `"[CASE-335] Re: Escalation: Aftersales and Pj · Ahmad · Proton X50"`.
  - `test_post_holds_round_lock`: during the fake send `escalation_round_lock.rounds_in_flight() == 1`.
  - Caddy (`test_caddy_backend_routes.py`): every matcher holds `/escalation/team-reply/*`; the only `/escalation` entries are `["/escalation/dialog/*", "/escalation/team-reply/*"]`; `test_forward_reply_is_never_public` (no matcher token starts with `/escalation/forward-reply`); the WARNING constant follows the new comment.
- [ ] **Step 2: Run** the router test and `cd deploy/chatwoot-fork && python3 -m pytest tests/test_caddy_backend_routes.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the router (module docstring in the dialog router's style: why the agent's own session, the POST order and why each step is where it is, why no attributes are written, Chatwoot calls per route), the wiring and the two Caddy files.
- [ ] **Step 4: Run** both again plus the full backend suite. Expected: PASS.
- [ ] **Step 5: Commit** `feat(reply-modes): GET/POST /escalation/team-reply and its public route`.

---

### Task 7: Forward a reply to the people it left out (R5, backend)

**Files:**
- Modify: `backend/.../features/chat/team_reply_router.py` (forward route), `backend/.../features/chat/team_reply_recipients.py` (`reply_group`, `missing_recipients`), `backend/.../features/chat/escalation_email.py` (`FORWARD_BANNER`, `render_forward`), `backend/.../features/chat/escalation_router.py` (`/escalation/contacts` adds staff when `TEAM_REPLY_ENABLED`), `backend/.../platform/config.py`, `deploy/tenants/example.env`
- Test: `backend/.../features/chat/test_team_reply_forward.py`, `test_team_reply_recipients.py`, `test_escalation_email.py`, `test_escalation_contacts.py`

**Interfaces:**
- Consumes: Tasks 1, 4 (`collect_messages`), 5, 6; `escalation_router._require_api_key`.
- Produces:
  ```python
  # escalation_email.py
  FORWARD_BANNER = "Forwarded by Proton CRM because the reply did not include you. Please reply all."
  def render_forward(*, conv_id: str, reply_subject: str, sender: str, to: Sequence[str],
                     cc: Sequence[str], text: str) -> RenderedEmail
      # subject "[CASE-n] Fwd: <reply_subject with every [CASE-x] tag removed, whitespace collapsed>";
      # text and HTML start with FORWARD_BANNER, then From/To/Cc lines, then the reply text (escaped, pre-wrap)

  # team_reply_recipients.py
  def reply_group(notes: Sequence[MarkedNote], sender: str) -> tuple[str, ...] | None
      # notes newest first; the first group of a team_message/escalation_sent note that contains sender
  def missing_recipients(group: Sequence[str], *, to: Sequence[str], cc: Sequence[str], sender: str,
                         excluded: set[str], allowed: Mapping[str, Recipient]) -> list[str]
      # group - (to | cc | {sender}) - excluded, kept only when in allowed, group order; all lowercased

  class ForwardReplyIn(BaseModel):
      message_id: int
      sender: str
      to: list[str] = Field(default_factory=list, max_length=50)
      cc: list[str] = Field(default_factory=list, max_length=50)
      subject: str = Field(default="", max_length=500)
      text: str = Field(min_length=1, max_length=20000)
  ```
  - `POST /escalation/forward-reply/{conversation_id}`, `x-api-key` auth (`_require_api_key(settings)`); 404 unless `team_reply_enabled` AND `team_reply_forward_enabled` → `{"forwarded": [...], "sent": bool}` or `{"forwarded": [], "reason": "..."}`.
- Produces (settings): `team_reply_forward_enabled: bool = False`; example.env `TEAM_REPLY_FORWARD_ENABLED=false` (comment: agent AND backend; inert without `TEAM_REPLY_ENABLED`).

Route order, all under `round_lock(conv_id)` in a shielded task: read the conversation (customer email; unreadable → 502) → `case_reply_to` None → `{"reason": "no reply address"}` → `collect_messages(request, conv_id)` (5 reads max), private notes through `read_note`, newest first → `reply_group(notes, sender)` None → `{"reason": "sender is in no recipient group"}` → `excluded` = customer email + `own_addresses` → `allowed_recipients(...)` → `missing_recipients(...)` empty → `{"reason": "everyone was included"}` → `render_forward` + `to_thread(send, to=missing, cc=[], reply_to=case_reply_to, ...)` → an **unmarked** private note through `post_note`: `"Forwarded the reply from <sender> to <a, b> because it did not include them."`, or `"Could not forward the reply from <sender> to <a, b>; please forward it by hand."` when `send()` was not True. Unmarked on purpose: the history and later `reply_group` lookups must ignore it. The same rule set means a reply's own To/Cc are never trusted as recipients: only marked groups and the allowed set decide.

`/escalation/contacts` with `TEAM_REPLY_ENABLED`: the scan result also carries `staff_contacts(await read_agents(chatwoot_request))`, so a staff recipient who replies all is linked by the agent like a dealer. Flag off: unchanged.

- [ ] **Step 1: Write the failing tests** (`test_team_reply_forward.py`, messages served with a first_line `team_message` note whose group is `[pj@d.example, pic@p.example, staff@proton.example]` unless stated):
  - `test_reply_all_needs_no_forward`: sender `pj@d.example`, To/Cc hold the other two → `forwarded == []`, no send, no note.
  - `test_reply_to_sender_only_forwards_to_the_rest`: To holds only the CRM address → one send To `["pic@p.example", "staff@proton.example"]`, Reply-To the case address, subject `"[CASE-335] Fwd: Re: Re: Escalation: Aftersales"` for reply subject `"Re: [CASE-335] Re: Escalation: Aftersales"`; one unmarked note naming both.
  - `test_customer_never_forwarded`: the group also holds the customer's address → not in the send.
  - `test_forged_note_outside_address_never_forwarded`: the newest note is an agent-typed first_line `team_message` with `Recipients: pj@d.example, evil@x.test` → `evil@x.test` never sent to.
  - `test_sender_in_no_group_forwards_nothing`, `test_crm_own_address_never_forwarded` (the Reply-To address in the group).
  - `test_escalation_leg_group_is_the_senders_leg`: only an `escalation_sent` note with groups `[pic, picc]` and `[pj, pjcc]`; sender `pj` replying without `pjcc` → forward to `["pjcc@d.example"]` only.
  - `test_forward_body_starts_with_banner_and_escapes_text`: reply text `<b>x</b>` → text part starts with `FORWARD_BANNER`, HTML has `&lt;b&gt;`.
  - `test_forward_note_is_unmarked`: `read_note(note_payload) is None`.
  - `test_forward_route_404_unless_both_flags`, `test_forward_route_requires_api_key`.
  - `test_forward_not_sent_posts_hand_forward_note`: `send()` returns False → `"sent": false` and the "please forward it by hand" note.
  - `test_contacts_include_staff_only_with_team_reply` (in `test_escalation_contacts.py`).
  - `test_team_reply_forward_setting_default_off_and_documented`.
- [ ] **Step 2: Run** the four files. Expected: FAIL.
- [ ] **Step 3: Implement**; extend the router docstring with the forward route (who calls it, why the backend and not the agent decides who was left out, why the note is unmarked, why the route is not on the public vhost).
- [ ] **Step 4: Run** them plus the full backend suite. Expected: PASS.
- [ ] **Step 5: Commit** `feat(reply-modes): forward a dealer reply to the people it left out`.

---

### Task 8: The agent asks for the forward (R5, agent)

**Files:**
- Modify: `agent/app/config.py` (`team_reply_forward_enabled: bool = False`), `agent/app/clients/proton.py` (`forward_reply`), `agent/app/services/escalation_replies.py`
- Test: `agent/tests/test_escalation_reply_forward.py` (create), `agent/tests/test_escalation_reply_clients.py`

**Interfaces:**
- Consumes: the forward route's body and answer (Task 7); `dedupe.claim_delivery`, `count_attempts`, `record_attempt`.
- Produces:
  ```python
  # proton.py
  async def forward_reply(self, conversation_id: int, *, message_id: int, sender: str, to: list[str],
                          cc: list[str], subject: str, text: str) -> dict | None
      # POST /escalation/forward-reply/{id}, timeout=self._slow_timeout; None on any failure; never raises
  # escalation_replies.py
  FORWARD_BANNER = "Forwarded by Proton CRM because the reply did not include you. Please reply all."  # == backend's
  _FORWARD_CAP_PER_HOUR = 5
  async def _maybe_forward(case_id: int, payload: dict, sender_email: str, text: str) -> None
  ```
`_maybe_forward` runs after the `dealer_reply` note is posted (internal sender, not an auto-reply), only when `team_reply_enabled` and `team_reply_forward_enabled`, and skips (logged) when: `FORWARD_BANNER` is in `text` (a forward copy that came back); the payload has no `id`; `claim_delivery(f"reply-forward:{id}", "team-reply-forward")` is False; `count_attempts(f"reply-forward-case:{case_id}", 3600) >= 5`. Otherwise `record_attempt(...)` then `forward_reply(...)` with To/Cc from `content_attributes.email` (string or list, lowercased) and the email subject. Customer replies and auto-replies never reach it.

- [ ] **Step 1: Write the failing tests:**
  - `test_forward_requested_with_reply_addresses`: the POST body is `{"message_id": 900, "sender": "a@test", "to": ["support+case42@test"], "cc": [], "subject": "Re: [CASE-42] x", "text": "We fixed it."}`.
  - `test_forward_sent_once_per_reply`: the same payload handled twice → one POST.
  - `test_forward_capped_per_case`: six distinct replies in an hour → five POSTs.
  - `test_customer_reply_never_forwarded`, `test_auto_reply_not_forwarded`, `test_unknown_sender_not_forwarded`.
  - `test_outgoing_note_echo_does_nothing`: a `message_created` for the backend's `team_message` note (`message_type "outgoing"`, `private True`, content starting `"[To dealer & team]"`) → zero HTTP calls (respx `assert_all_called=False`, and the call list is empty).
  - `test_forward_copy_coming_back_is_not_forwarded_again`: an allowlisted sender whose stripped text starts with `FORWARD_BANNER` → note posted, no forward POST.
  - `test_forward_off_when_flag_off` (either flag).
  - `test_banner_matches_backend`: the agent constant equals the literal above (the backend test pins the same literal).
  - `test_forward_reply_client_never_raises` (clients file): 500 and a connection error → None.
- [ ] **Step 2: Run** `cd agent && .venv/bin/python -m pytest tests/test_escalation_reply_forward.py tests/test_escalation_reply_clients.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Docstring note in `escalation_replies.py`: why the claim (once per reply), the banner (a forward that comes back), the cap (two auto-responders the subject check misses would otherwise answer each other's forwards forever).
- [ ] **Step 4: Run** every `tests/test_escalation_reply_*.py` and the full agent suite. Expected: PASS.
- [ ] **Step 5: Commit** `feat(reply-modes): agent asks the backend to forward a reply that left people out`.

---

### Task 9: Fork 0120: "Reply to dealer & team" composer mode (R6)

**Files:**
- Create: `deploy/chatwoot-fork/patches/0120-team-reply-composer.patch` (header in the 0110 style), `deploy/chatwoot-fork/tests/test_team_reply_composer_patch.py`
- The patch creates `app/javascript/dashboard/api/protonTeamReply.js`, `app/javascript/dashboard/composables/useProtonTeamReply.js`, `app/javascript/dashboard/components-next/teamReply/ProtonReplyModeToggle.vue`, `app/javascript/dashboard/components-next/teamReply/ProtonTeamReplyPanel.vue`, and modifies `app/javascript/dashboard/components/widgets/WootWriter/ReplyTopPanel.vue` (chain: 0002 0005 0007 0055 0056 0074 0078 0090 0118) and `app/javascript/dashboard/components/widgets/conversation/ReplyBox.vue` (chain: 0002 0007).

**Interfaces:**
- Consumes: Task 6's GET/POST shapes; `adminRequest` from `dashboard/api/protonAdmin` (0025; throws `protonError` with `.message`/`.status`); `useAlert` from `dashboard/composables`; `NextButton` (`dashboard/components-next/button/Button.vue`).
- Produces:
  ```js
  // protonTeamReply.js
  export const fetchTeamReplyRecipients = conversationId => adminRequest(`/escalation/team-reply/${encodeURIComponent(conversationId)}/recipients`)
  export const sendTeamReply = (conversationId, { to, cc, message, includeHistory }) =>
    adminRequest(`/escalation/team-reply/${encodeURIComponent(conversationId)}`,
                 { method: 'POST', body: { to, cc, message, include_history: includeHistory } })
  // useProtonTeamReply.js -- one module-level reactive state shared by ReplyTopPanel and ReplyBox
  export function useProtonTeamReply() // -> { state, load(conversationId), activate(), deactivate() }
  //   state = reactive({ conversationId: null, available: false, active: false, data: null })
  ```
- `load`: sequence-numbered GET (a late answer for an earlier conversation is dropped); success → `available = true`, `data` = the answer; any error → `available = false`, `active = false`, `data = null`. A conversation change sets `active = false` before loading.
- `ProtonReplyModeToggle.vue` props `mode`, `teamActive`, `disabled`, `isReplyRestricted`; emits `setMode` with `'reply' | 'team' | 'note'`; three `type="button"` segments in this order: "Reply", "Reply to dealer & team", "Private note"; `aria-pressed` on the active one; only "Reply" is disabled when `isReplyRestricted` (the team mode goes by email, so a closed WhatsApp reply window does not apply to it); every segment is disabled when `disabled`.
- `ProtonTeamReplyPanel.vue` prop `conversationId`; To and Cc chips seeded from `data.suggested_to`/`suggested_cc` (removable); "+ Add" opens a search over `data.allowed` minus chosen addresses (no free-text entry, ever); a read-only subject line `data.subject`; a textarea with `maxlength="5000"`; "Include case history" checkbox (ticked); hint "Dealers must reply all so everyone keeps the same history. Nothing here is sent to the customer."; button "Send to dealer & team", disabled without a To chip or a non-blank message, or while sending. `sending` is set before the first await. Success → `useAlert("Sent to dealer & team. Added to case #<case_no> as a note.")`, the message clears, chips stay. Error → the `protonError` message inline. Text is rendered with `{{ }}` only (no `v-html`).
- `ReplyTopPanel.vue` hunks (additions only, plus `v-else` on the existing `<EditorModeToggle` line): import the toggle and the composable; in `setup`, `const protonTeamReply = useProtonTeamReply()` and `watch(() => props.conversationId, id => protonTeamReply.load(id), { immediate: true })`, returned; template: `<ProtonReplyModeToggle v-if="protonTeamReply.state.available" ... @set-mode="onProtonMode" />` before `<EditorModeToggle v-else ...>`; `onProtonMode('team')` → `activate()`; `'reply'`/`'note'` → `deactivate()` then the existing `setReplyMode(REPLY_EDITOR_MODES.REPLY | NOTE)`.
- `ReplyBox.vue` hunks: import the panel and the composable; `protonTeamReply` returned from `setup`; `<ProtonTeamReplyPanel v-if="protonTeamReply.state.active" :conversation-id="conversationIdByRoute" />` right after `<ReplyTopPanel ... />`; every following sibling up to and including `<ReplyBottomPanel ... />` wrapped in `<template v-if="!protonTeamReply.state.active">`; first line of `onSendReply()`: `if (this.protonTeamReply.state.active) return;`; first line of `setReplyMode(mode)`: `this.protonTeamReply.deactivate();` (Alt+L/Alt+P leave team mode).

- [ ] **Step 1: Rebuild the chain state** in a scratch dir (never in the reference checkout): `git init`; for each of the two upstream files, `git -C /Users/yudaadipratama/Archive/chatwoot-fork-work/chatwoot show 97bb8ec:<path> > <path>` (read-only; if the session refuses git on that path, stop and report BLOCKED with the exact command so the controller runs it); commit; then apply every patch whose text names the file, in number order, with `git apply --include=<path>` (as `tests/simulate_patch_chain.sh` does). Record the `ok`/`FAIL` list in the report. Write the hunks against this state.
- [ ] **Step 2: Write the failing tests** (`test_team_reply_composer_patch.py`, structured like `test_escalate_dialog_patch.py`: build the new files from the patch alone with `git apply --include`, run script blocks under node with Vue and imports stubbed, read hunks from the patch text):
  - `test_mode_label_present` ("Reply to dealer & team" between "Reply" and "Private note" in the toggle template).
  - `test_send_reply_is_blocked_in_team_mode`: the ReplyBox section adds `if (this.protonTeamReply.state.active) return;` inside `onSendReply`, and the editor/bottom panel sit inside the `v-if="!protonTeamReply.state.active"` wrapper.
  - `test_panel_never_calls_chatwoot_send`: no `sendMessage`, `conversations/`, `messages/` store dispatch or `/api/v1/` path in the four new files; the panel's send calls `sendTeamReply` only.
  - `test_no_v_html` in every new file.
  - `test_picker_offers_only_allowed` (node): the picker filter over `allowed` with a query returns only allowed entries not already chosen, and the POST body's `to`/`cc` hold only chosen allowed addresses; typing an address that is not in `allowed` adds nothing.
  - `test_double_click_sends_once` (node): two `send()` calls in the same tick → one `sendTeamReply` call.
  - `test_late_answer_for_previous_conversation_is_dropped`, `test_error_hides_the_mode` (node, composable).
  - `test_imports_are_known` (an allowed-import set, as 0110's test does).
  - `test_hunks_only_add_lines` for ReplyBox.vue, and for ReplyTopPanel.vue except the one `<EditorModeToggle` line gaining `v-else`.
- [ ] **Step 3: Run** `cd deploy/chatwoot-fork && python3 -m pytest tests/test_team_reply_composer_patch.py -q`. Expected: FAIL (patch missing).
- [ ] **Step 4: Write the patch**, then `git apply --check -v` it on the Step 1 state (rc 0, in the report) and `sh tests/simulate_patch_chain.sh protonTeamReply` (the new files apply alone).
- [ ] **Step 5: Run** the new test file and the whole fork suite. Expected: PASS.
- [ ] **Step 6: Commit** `feat(fork): "Reply to dealer & team" composer mode (patch 0120)`.

---

### Task 10: Fork 0121: marked notes render purple (R6)

**Files:**
- Create: `deploy/chatwoot-fork/patches/0121-marked-note-bubble.patch`, `deploy/chatwoot-fork/tests/test_marked_note_bubble_patch.py`
- The patch creates `app/javascript/dashboard/helper/protonNoteMarker.js` and `app/javascript/dashboard/components/proton/ProtonMarkedNoteBubble.vue`, and modifies `app/javascript/dashboard/components-next/message/Message.vue` (chain: 0095).

**Interfaces:**
- Consumes: the note grammar and `contracts/case_note_markers.json` (Task 1); the message context (`useMessageContext` from `next/message/provider.js`), as `ProtonCallNoteBubble.vue` (0095) uses it.
- Produces: `export function parseProtonNote(content, contentAttributes) -> { kind, sender, groups, recipients, body } | null` with the backend `read_note` rules (the caller has already checked `private`); it reads the kind from `contentAttributes.protonKind` or `contentAttributes.proton_kind` (the SPA store camel-cases keys) and `recipients` likewise.
- `Message.vue` hunk (additions only), inside `componentToRender` right after 0095's call-note check: `if (props.private && parseProtonNote(props.content, props.contentAttributes)) return ProtonMarkedNoteBubble;`, with its two imports beside 0095's.
- `ProtonMarkedNoteBubble.vue`: a violet private bubble (only tokens already used upstream or present in `theme/colors.js`; `n-violet-3`/`n-violet-9` are used by `ReplyTopPanel.vue`) with a label row and the body as plain text (`{{ }}`, `whitespace-pre-wrap`; the marker and header lines are not repeated in the body). Labels: `dealer_reply` → `"Reply from <name part of sender> · not sent to the customer"`; `team_message` → `"To dealer & team · <recipients joined ', '>"`; `escalation_sent` → `"Escalation email · <recipients joined ', '>"`.

No flag: only notes matching the strict grammar render differently, and with `TEAM_REPLY_ENABLED` off none are written.

- [ ] **Step 1: Rebuild the chain state** for `Message.vue` (pristine 97bb8ec + 0095) as in Task 9 Step 1.
- [ ] **Step 2: Write the failing tests:** `test_parser_matches_golden` (node runs `parseProtonNote` over every `"read"` case of `contracts/case_note_markers.json`, once with `content_attributes` as given and once with its keys camel-cased; private-false cases are skipped since the caller checks `private`); `test_labels_per_kind` (node renders the label computed for the three kinds); `test_message_hunk_returns_bubble_only_for_private_marked_notes` (hunk text); `test_no_v_html`; `test_imports_are_known`; `test_hunks_only_add_lines`.
- [ ] **Step 3: Run** the new test file. Expected: FAIL.
- [ ] **Step 4: Write the patch**; `git apply --check -v` on the Step 1 state; `sh tests/simulate_patch_chain.sh ProtonMarkedNoteBubble`.
- [ ] **Step 5: Run** the whole fork suite. Expected: PASS.
- [ ] **Step 6: Commit** `feat(fork): dealer replies and team messages render as purple notes (patch 0121)`.

---

### Task 11: Fork 0122: email thread clean-up (R8)

Builds the two R8 items that need no reproduction. The ordering fix waits for Yuda's reproduction (live steps) and gets its own plan.

**Files:**
- Create: `deploy/chatwoot-fork/patches/0122-email-thread-cleanup.patch`, `deploy/chatwoot-fork/tests/test_email_thread_cleanup_patch.py`
- Modify: `deploy/docker-compose.tenant.yml` (`x-chatwoot-env`: `EMAIL_THREAD_CLEANUP_ENABLED: ${EMAIL_THREAD_CLEANUP_ENABLED:-false}` beside `PHONE_AGENT_SOFTPHONE_ENABLED`), `deploy/tenants/example.env` (`EMAIL_THREAD_CLEANUP_ENABLED=false`, comment: Rails/SPA only; forces quoted reply off and collapses quoted trails in plain-text incoming email)
- The patch creates `app/javascript/dashboard/helper/protonQuotedTrail.js` and modifies `app/views/layouts/vueapp.html.erb` (chain: 0001 0058 0079 0088), `app/javascript/dashboard/components/widgets/conversation/ReplyBox.vue` (chain: 0002 0007 0120) and `app/javascript/dashboard/components-next/message/bubbles/Email/Index.vue` (pristine; no earlier patch touches it).

**Interfaces:**
- Consumes: `contracts/quoted_trail.json` (Task 4); `useProtonConfig().hasFeature` (`dashboard/composables/useProtonConfig`).
- Produces: `export function stripQuotedTrail(text) -> string`, the JS port of the agent's `strip_quoted_trail` (same markers: `On … wrote:`, `-----Original Message-----`, an underscores line, `From:` followed within 4 lines by `Sent:`/`To:`/`Subject:`, a trailing `>` block; returns the original trimmed text when stripping leaves nothing).
- SPA feature `email_thread_cleanup`: the vueapp mapping gains `'EMAIL_THREAD_CLEANUP_ENABLED' => 'email_thread_cleanup',` after the `agent_softphone` entry.
- `ReplyBox.vue`: `quotedReplyPreference` and `shouldShowQuotedReplyToggle` each return `false` first when the feature is on (the per-user `email_quoted_reply_enabled` UI setting is then ignored and its toggle hidden). Upstream already defaults that setting to off per user; the flag makes it off for everyone.
- `Email/Index.vue`: when the feature is on and the message has no `htmlContent.full`, `unquotedHTML` renders `sanitizeTextForRender(stripQuotedTrail(raw))` where `raw = contentAttributes.email.textContent.full ?? content`, and `hasQuotedMessage` is true when the stripped text differs from `raw.trim()`; the existing "Show quoted text" toggle then reveals the full text. HTML emails keep upstream's `EmailQuoteExtractor` unchanged (it already collapses Gmail/Outlook quote containers); whether HTML needs more is a question for the reproduction.

- [ ] **Step 1: Rebuild the chain state** for the three upstream files as in Task 9 Step 1 (ReplyBox.vue includes 0120).
- [ ] **Step 2: Write the failing tests:** `test_strip_matches_golden` (node over `contracts/quoted_trail.json`); `test_vueapp_maps_the_flag` (the added line, placed inside the 0058 hash); `test_compose_passes_the_flag_to_rails` and `test_example_env_documents_the_flag`; `test_quoted_reply_forced_off_only_with_the_feature` (hunk text: the early `return false` guarded by `hasFeature('email_thread_cleanup')` in both computeds); `test_email_bubble_strips_plain_text_only` (node: the new computed logic with stubs returns the stripped text for a text-only email, the upstream extractor's output for an HTML email, and the upstream output when the feature is off); `test_no_v_html_added`; `test_imports_are_known`.
- [ ] **Step 3: Run** the new test file. Expected: FAIL.
- [ ] **Step 4: Write the patch**; `git apply --check -v` on the Step 1 state (0120 applied first); `sh tests/simulate_patch_chain.sh protonQuotedTrail`.
- [ ] **Step 5: Run** the whole fork suite. Expected: PASS.
- [ ] **Step 6: Commit** `feat(fork): email thread clean-up, quoted reply off and trails collapsed (patch 0122)`.

---

### Task 12: Fork 0123: case number in customer emails (R7)

**Files:**
- Create: `deploy/chatwoot-fork/patches/0123-customer-email-case-number.patch`, `deploy/chatwoot-fork/tests/test_customer_email_case_number_patch.py`
- Modify: `deploy/docker-compose.tenant.yml` (`x-chatwoot-env`: `CUSTOMER_EMAIL_CASE_FOOTER_ENABLED: ${CUSTOMER_EMAIL_CASE_FOOTER_ENABLED:-false}` and `CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED: ${CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED:-false}`; the mail is built in sidekiq, which shares the anchor), `deploy/tenants/example.env` (both `=false`; the subject comment: turn on only after the Gmail and Outlook threading check)
- The patch modifies `app/mailers/conversation_reply_mailer.rb` and `app/views/mailers/conversation_reply_mailer/email_reply.html.erb`, both pristine (no earlier patch touches them).

**Interfaces:**
- Mailer: the upstream `def mail_subject` line becomes `def upstream_mail_subject` (the one changed line), and a new `mail_subject` returns it unchanged unless `ENV.fetch('CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED', 'false') == 'true'` and the inbox is an Email channel (`@inbox.email?`; confirm the predicate in the reference checkout's `app/models/inbox.rb`, else compare `@inbox.channel_type == 'Channel::Email'`); then it appends `" [Case ##{@conversation.display_id}]"` unless the subject already contains `"[Case ##{id}]"` or `"[##{id}]"` (upstream's own subject for a conversation without `mail_subject` already carries `[#n]`).
- View: after the existing content and attachment blocks, `<% if ENV.fetch('CUSTOMER_EMAIL_CASE_FOOTER_ENABLED', 'false') == 'true' %><p>Your case number is #<%= @conversation.display_id %>. Reply to this email to continue.</p><% end %>`. `email_reply` is the mail an Email-channel inbox sends for an agent's reply, so the footer reaches exactly those.
- Verification without Rails: the view's diff is generated with `git diff -U20` so its one hunk covers the whole 11-line file; the test rebuilds the old file from its context and `-` lines and the new one from context and `+` lines; the mailer's new methods are lifted from the `+` lines.

- [ ] **Step 1: Pristine copies** of the two files from 97bb8ec as in Task 9 Step 1 (no chain to apply).
- [ ] **Step 2: Write the failing tests:**
  - `test_patch_touches_only_the_two_files`, `test_one_changed_line_in_the_mailer` (the rename), `test_view_hunk_covers_the_whole_file`.
  - `test_footer_text_and_flag`: the added view lines hold the exact sentence, the env check, `<%= @conversation.display_id %>`, and none of `html_safe`, `raw(`, `<%==`.
  - `test_view_compiles` (skipped when `ruby`/`erb` are not on PATH): `erb -x -T - <new view> | ruby -c` prints `Syntax OK`.
  - `test_subject_logic` (skipped without `ruby`): a Ruby harness defines a class holding the lifted `mail_subject` plus a stub `upstream_mail_subject`, `@inbox`, `@conversation`, and asserts: flag off → unchanged; flag on + Email inbox → `"Re: Brake noise [Case #335]"`; flag on + non-Email inbox → unchanged; already `"[#335] New messages"` → unchanged; already `"... [Case #335]"` → unchanged.
  - `test_compose_and_example_env_document_both_flags`.
- [ ] **Step 3: Run** the new test file. Expected: FAIL.
- [ ] **Step 4: Write the patch**; `git apply --check -v` on the pristine copies (rc 0, in the report).
- [ ] **Step 5: Run** the whole fork suite. Expected: PASS.
- [ ] **Step 6: Commit** `feat(fork): case number in customer email replies, footer and optional subject tag (patch 0123)`.

---

### Task 13: Deploy kit (in repo only)

Nothing here touches the VM. Model every file on Phase 1's kit (`scripts/ops/proton_deploy_escalate_dialog.sh`, its test, `docs/runbooks/proton-escalate-dialog-deploy.md`) and change only what this list says.

**Files:**
- Create: `scripts/ops/patches/backend-reply-modes.patch`, `scripts/ops/patches/agent-reply-modes.patch`, `scripts/ops/proton_deploy_reply_modes.sh`, `scripts/ops/tests/test_proton_deploy_reply_modes.sh`, `docs/runbooks/proton-reply-modes-deploy.md`

**Interfaces:**
- Consumes: everything above. The base of both patches is the commit the Phase 2 branch started from (`<base>`); the runbook names it.
- `proton_deploy_reply_modes.sh` differs from the Phase 1 wrapper only in: `NAME=reply-modes`; `ROUTE='/escalation/team-reply/*'`; `DISABLED_DETAIL='Team reply is disabled (TEAM_REPLY_ENABLED=false)'`; the public check probes `<CRM>/escalation/team-reply/1/recipients` (must be the backend's JSON 404 with that detail while the flag is off, never Rails HTML) and also checks that `<CRM>/escalation/forward-reply/1` is NOT answered by the backend; the env report (`TEAM_REPLY_ENABLED`, `TEAM_REPLY_FORWARD_ENABLED`, `CASE_NOTE_MARKER` and `ESCALATION_REPLY_TO_TEMPLATE` as values, `ESCALATION_REPLY_LINKING_ENABLED`, `RBAC_ENABLED`, `EMAIL_THREAD_CLEANUP_ENABLED`, `CUSTOMER_EMAIL_CASE_FOOTER_ENABLED`, `CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED`); warnings for `TEAM_REPLY_ENABLED=true` without `ESCALATION_REPLY_TO_TEMPLATE` (every call 409s), without `ESCALATION_REPLY_LINKING_ENABLED` (replies never come back) and without `RBAC_ENABLED` (every call 401s); a read-only check that the VM's `docker-compose.tenant.yml` `x-chatwoot-env` carries the three Rails passthrough lines, printing the missing ones for Yuda (never editing the compose file); `--recreate` refuses while `TEAM_REPLY_ENABLED=true` and the agent layer is not applied (the two layers ship together: the backend's forward route and markers assume the agent that links every reply).

- [ ] **Step 1: Generate the patches** without tests or golden files: `rtk proxy git diff <base> HEAD -- backend/apps/backend/src ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > scripts/ops/patches/backend-reply-modes.patch`, and the same for `agent/app` into `agent-reply-modes.patch`. Check: `grep -c '^+++ b/.*test_' <patch>` is 0 for both, and `git apply --check -R <patch>` passes on HEAD for both.
- [ ] **Step 2: Write the test** `test_proton_deploy_reply_modes.sh` from Phase 1's (fake trees, docker/curl shims, real `patch`), with the substitutions above and these cases added: the Caddy edit appends `/escalation/team-reply/*` to a matcher that already holds `/escalation/dialog/*` and leaves `/escalation/forward-reply` absent; a matcher routing all of `/escalation/*` still fails the edit; the env report prints `CASE_NOTE_MARKER=first_line` and the reply-to template value, and `set`/`unset` for nothing secret; a compose file missing `CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED` is reported with the line to add.
- [ ] **Step 3: Run** `bash scripts/ops/tests/test_proton_deploy_reply_modes.sh`. Expected: FAIL (wrapper missing).
- [ ] **Step 4: Write the wrapper** (header comment: the four layers, the order, the backups under `/backups/predeploy-{backend,agent,caddy}-reply-modes`, the same never-print-secrets rule) and **the runbook**: layers table (backend, agent, Caddy, Chatwoot image = the next `proton-rcNN` with 0120 to 0123); before you start (Phase 1 live; the R1 address chosen); copy files; dry run; apply; the env lines to add (`TEAM_REPLY_ENABLED=true`, `ESCALATION_REPLY_LINKING_ENABLED=true` if not yet, `TEAM_REPLY_FORWARD_ENABLED=true` only after the first round trip works; Rails flags after the image swap); the compose passthrough lines; `--recreate` for backend and agent (never a plain `compose up`); Cloud Build + image swap; e2e; rehearsal; rollback in reverse order (Chatwoot image, Caddy, agent, backend; flags off first); what is left to Yuda. If the dry run's `--check` fails on a file that proton has not received Phases 3 to 5 for, the runbook says to regenerate that patch from proton's actual base and re-run the dry run.
- [ ] **Step 5: Run** the test again, `bash -n` on the wrapper, and the Phase 1 kit test (unchanged, still green). Expected: PASS.
- [ ] **Step 6: Commit** `chore(ops): reply modes deploy kit (backend + agent hunks, Caddy route, runbook)`.

---

## Yuda's live steps (not implementer tasks)

Ruling O3: these need live proton. The code above works whichever way each one comes out.

1. **R1, the Reply-To address.** Pick `ESCALATION_REPLY_TO_TEMPLATE` = the E.Mas Centre inbox with plus addressing (`<local>+case{conv_id}@<domain>`). Escalate a test case to `dealer_testing`, reply from that mailbox, and check the reply's To still holds `+case<n>`. If the relay strips it, use the bare inbox address: the `[CASE-n]` subject fallback (`agent/app/services/escalation_replies.py`) links it. Confirm the reply lands, links to the case, and the inbox auto-ack does not answer it (`lifecycle` already skips mail carrying a case token). Add the line to `tenants/proton.env` and `--recreate` the backend.
2. **Deploy layers 1 to 3** with the Task 13 kit (`--dry-run`, `--apply`, `--verify`), flags off; then the env lines from the runbook, `--recreate` backend and agent.
3. **R2, content_attributes.** On a test conversation, post a private note through the API with `content_attributes: {"proton_kind": "probe"}` and read the message back. Kept: you may set `CASE_NOTE_MARKER=content_attributes` (both services, recreate both). Dropped: leave `first_line`. Either form is read whatever the setting, so notes already written stay valid.
4. **Chatwoot image** `proton-rcNN` = the current image + 0120 to 0123, via Cloud Build (never on the VM or the Mac). Add the three Rails passthrough lines to the VM's `docker-compose.tenant.yml` first (the stale-compose trap), then pull and `up -d --force-recreate chatwoot-rails chatwoot-sidekiq`.
5. **E2E with a test login** (never the four Proton staff accounts): write and run `e2e/specs/reply-modes.spec.ts`: on a WhatsApp test case choose "Reply to dealer & team", keep `dealer_testing`, send; the note renders purple with the recipients; reply from `dealer_testing` to the sender only → the other recipient receives the forward; reply all → no forward. Update the tracker through Chrome after the re-test.
6. **R7, threading.** Turn on `CUSTOMER_EMAIL_CASE_FOOTER_ENABLED` and check the footer on a test email case. Then, on a test tenant or test case, try `CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED` in Gmail and in Outlook: the customer's thread must stay one thread after the subject gains `[Case #n]`. Record the result in the tracker; enable it on proton only if both pass.
7. **R8, reproduction** (superpowers:systematic-debugging): a 6-email exchange on a test email case; record the order the CRM shows against each mail's `Date` header, and where dealer-reply notes land. Then turn on `EMAIL_THREAD_CLEANUP_ENABLED` and check the quoted-reply toggle is gone and plain-text trails collapse. The ordering fix is planned from what the reproduction shows, at the layer the bug lives in; so is any HTML trail upstream's extractor misses.
8. Record the deploy, flags and rollback paths in memory and in the tracker's Fix plan tab.
