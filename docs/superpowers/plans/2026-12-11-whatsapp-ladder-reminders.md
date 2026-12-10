# WhatsApp Ladder Reminders and Several Numbers (E1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let Escalation Routing hold several WhatsApp numbers per PIC and per dealer role, and have the escalation ladder and the escalation round (`notify_targets`) send approved WhatsApp templates to them, all default-off.

**Architecture:** One small module normalises numbers (E.164), one sends a WhatsApp template to a list of numbers with every safety rule in one place (flag, dry run, no template = skip, never the customer, never free text), and the two existing senders call it: the ladder sweep for rungs whose step table lists `"whatsapp"` in `channels`, and `notify_targets` for PIC legs whose email went. Templates reuse the existing `WHATSAPP_TEMPLATE_SIDS_JSON` map (`whatsapp_templates.py`) and `TwilioChannelAdapter.send_template` (Twilio Content API, `ContentSid` + `ContentVariables`). Storage stays back-compatible: old single-string `pic_whatsapp` values load as a one-item list, and the store keeps writing the first number to the old key so a rollback still reads a string.

**Tech Stack:** Python 3.12, FastAPI, pydantic, pytest (backend `uv`), Firestore (fake clients in tests); Vue 3 in the Chatwoot v4.15.1 fork via `git apply` patches, verified with Python patch tests and node-run helper logic; bash deploy kit.

**Spec:** Roadmap `docs/superpowers/plans/2026-12-10-pronet-feedback-roadmap.md`, Phase 6 row **E1** ("WhatsApp ladder reminders and several numbers", A6, #12, #13), with its "Decisions already made" (Escalation Routing is the only place for PIC and WhatsApp numbers) and "Global Constraints". Controller rulings of 11 Dec are folded into the Global Constraints below.

**Decisions this plan makes on top of the spec (say so in review if you disagree):**
1. **Template SIDs live in the existing `WHATSAPP_TEMPLATE_SIDS_JSON`**, under a new key `ladder_reminder`, rather than a new `LADDER_REMINDER_CONTENT_SID` env var. The map, its fail-open parser and the Twilio send already exist (`whatsapp_templates.py`, `deploy/twilio/whatsapp-templates.md`); a second place to configure SIDs would be a second thing to get wrong. The ruling's substance holds: no SID for the key = log and skip, never free text.
2. **The PIC leg of `notify_targets` uses the existing `pic_alert` template** (already drafted for Proton sign-off). It is a first alert, not a reminder, so the ladder template's "not answered for N hours" wording does not fit. Two templates to approve: `pic_alert` and `ladder_reminder`.
3. **Ladder WhatsApp goes to the To roles only** (the person the rung chases), never the CC roles, and only to dealer roles (PRO-NET roles have no numbers). Step 1 (the escalation itself) is `notify_targets`, which WhatsApps PICs only, as ruled; the dealer CRE gets no WhatsApp at step 1.
4. **Dry run:** ladder rungs follow the ladder's resolved dry run (admin page over `ESCALATION_POLICY_DRY_RUN`, as today); the `notify_targets` PIC leg has no ladder config, so it reads the env `ESCALATION_POLICY_DRY_RUN` directly. Both default to dry.
5. **Idempotency:** a ladder rung is already stamped (`escalation_step<N>_sent_at`) before anything is sent, so the WhatsApp leg rides the same stamp. A `notify_targets` WhatsApp goes only on a PIC leg whose email returned ok, which is exactly the set the caller records as notified and never re-sends.

## Global Constraints

- Work in this worktree on branch `dec-next`. Never merge or push to `main`; never push unless asked.
- Every new behaviour is behind `ESCALATION_WHATSAPP_ENABLED` (default `false`). Flag off = byte-identical: no new Twilio calls, ladder plans and logs unchanged, and the legacy AI path (`EscalationNotifier.notify` → `_send_wa`) sends to exactly the number it sends to today.
- Ladder steps default to `channels = ("email",)` (step 5: `("phone",)`); the default table is byte-identical to today.
- WhatsApp is only ever sent as an approved template (`TwilioChannelAdapter.send_template`). New code never calls `send_message` (free text fails outside the 24-hour window, Twilio 63016). No SID for the key = log `escalation_whatsapp_no_template` and skip.
- Numbers are E.164 (`^\+[1-9]\d{7,14}$` after removing a `whatsapp:` prefix, spaces, hyphens, dots and parentheses). The admin API rejects anything else with 422; the sender skips anything else.
- Never message the customer: a recipient whose normalised number equals the conversation's customer phone is dropped. Template variables carry only case number, stage, department/dealer, hours and the CRM link: never the customer's name, phone or email.
- Fail-open: a WhatsApp problem never raises, never stops the email leg, never stamps `escalation_send_failed_at`, never changes `notify_targets`' result map.
- Logs carry masked numbers only (`audit_events.mask_recipient`), never template variable values. Never print, echo or write secret values; prod env edits are handed to Yuda as commands.
- New env vars go into `backend/apps/backend/src/chatbot/platform/config.py` and `deploy/tenants/example.env`, names verbatim. This plan adds exactly one: `ESCALATION_WHATSAPP_ENABLED`.
- Fork patch number: **0129** (0128 is the highest present; 0124 to 0127 are not in this checkout and are not ours to take). Files it touches were created by 0101 only, so `tests/simulate_patch_chain.sh` proves the chain without an upstream tree.
- Test commands (from the worktree root): backend `cd backend/apps/backend && GOOGLE_API_KEY=test-key-not-real uv run pytest <path> -q` (full suite: add `--ignore=src/chatbot/test_p9_task7_feature_flag_unification.py`); fork `cd deploy/chatwoot-fork && python3 -m pytest tests -q` and `sh tests/simulate_patch_chain.sh <file>`. Prefix `rtk proxy` when you need full output.
- `backend/...` below means `backend/apps/backend/src/chatbot`.
- Do not stage or commit unless the controller says so (another agent commits on this branch). Where a step says "Commit", hand the message to the controller. Commit messages end with exactly:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01G1vXq4x8bQcB9en2gAnrbN
  ```

## Review Focus

1. **The customer receives an internal WhatsApp.** A dealer or PIC number typed as the customer's own number (a test case, or a dealer who is also a customer). Expected: dropped before Twilio, counted in `dropped`, nothing logged in full. Pinned: Task 4 `test_customer_number_never_messaged`, Task 6 `test_customer_phone_reaches_the_sender`, Task 7 `test_pic_number_equal_to_customer_is_not_messaged`.
2. **A rung or round sends twice.** A second sweep after the stamp; two roles on one rung sharing a number; a `notify_targets` leg whose email failed being retried by the next round. Expected: one WhatsApp per number per rung, none for an un-recorded leg. Pinned: Task 6 `test_rerun_after_stamp_sends_no_second_whatsapp`, Task 4 `test_duplicate_numbers_sent_once`, Task 7 `test_failed_email_leg_gets_no_whatsapp`.
3. **Old data shapes after deploy and after rollback.** Firestore holds `pic_whatsapp: "+60..."`, `""`, `"+601..., +602..."`; the pre-0129 drawer posts the list back as one comma string; a rolled-back backend reads a record this one wrote. Expected: all load as lists, the comma string round-trips, the old key still holds a plain string. Pinned: Task 1 `test_store_reads_every_legacy_shape`, `test_store_writes_first_number_to_the_old_key`, Task 3 `test_old_drawer_comma_string_round_trips`.
4. **Free text outside the 24-hour window.** The flag is on but Meta has not approved a template yet (no SID). Expected: logged, skipped, `send_message` never called. Pinned: Task 4 `test_no_template_never_sends_free_text`, Task 7 `test_no_pic_alert_sid_never_sends_free_text`.
5. **Local-format and decorated numbers.** `012-345 6789`, `whatsapp:+60 12-345 6789`, `(+60) 12 345 6789`, `0060123456789`. Expected: the decorated international forms normalise to `+60123456789`; local and `00` forms are refused with a message naming the number. Pinned: `contracts/whatsapp_numbers.json` (Task 1) read by the backend tests and the fork's node test (Task 8), Task 3 `test_local_number_refused_with_its_text`.

---

## File map

| File | Responsibility | Task |
|---|---|---|
| `contracts/whatsapp_numbers.json` (create) | Golden normalisation cases shared by backend and fork | 1 |
| `backend/.../features/chat/whatsapp_numbers.py` (create) | Split, normalise, validate numbers | 1 |
| `backend/.../features/chat/pic_store.py` (modify) | `PicRecord.pic_whatsapp` list; `DealerRecord.whatsapp`; Firestore read/write | 1, 2 |
| `backend/.../features/chat/pic_registry.py` (modify) | `PicEntry.pic_whatsapp` list; `PIC_MAP_JSON` list parsing | 1 |
| `backend/.../features/chat/escalation_notifier.py` (modify) | Legacy `_send_wa` uses the first number; `send_whatsapp`; PIC WhatsApp leg in `notify_targets` | 1, 6, 7 |
| `backend/.../features/chat/pic_admin_router.py` (modify) | Accept/validate number lists for PICs and dealer roles | 3 |
| `backend/.../platform/config.py`, `deploy/tenants/example.env` (modify) | `ESCALATION_WHATSAPP_ENABLED`; steps JSON comment | 4, 5 |
| `backend/.../features/chat/whatsapp_templates.py`, `deploy/twilio/whatsapp-templates.md` (modify) | `ladder_reminder` key, builder, template text | 4 |
| `backend/.../features/chat/escalation_whatsapp.py` (create) | The one guarded template sender | 4 |
| `backend/.../features/chat/escalation_policy.py`, `contracts/ladder_steps_whatsapp.json` (modify/create) | Step `channels`; WhatsApp recipients of a rung | 5 |
| `backend/.../features/chat/escalation_ladder.py` (modify) | WhatsApp branch of a rung | 6 |
| `deploy/chatwoot-fork/patches/0129-escalation-routing-whatsapp-numbers.patch` (create) | Drawers: number chips for PICs and dealer roles | 8 |
| `scripts/ops/patches/backend-whatsapp-ladder.patch`, `scripts/ops/proton_deploy_whatsapp_ladder.sh`, `scripts/ops/tests/test_proton_deploy_whatsapp_ladder.sh`, `docs/runbooks/proton-whatsapp-ladder-deploy.md` (create) | Deploy kit | 9 |

---

### Task 1: Number helpers and PIC numbers as a list

**Files:**
- Create: `contracts/whatsapp_numbers.json`, `backend/.../features/chat/whatsapp_numbers.py`, `backend/.../features/chat/test_whatsapp_numbers.py`
- Modify: `backend/.../features/chat/pic_store.py` (`PicRecord` ~line 38, `PicStore.get/set/list_all` ~lines 194-290), `backend/.../features/chat/pic_registry.py` (`PicEntry` ~line 23, `lookup` ~line 80, `build_pic_registry` ~line 185), `backend/.../features/chat/escalation_notifier.py` (`_send_wa` ~line 589), `backend/.../platform/config.py` (the `PIC_MAP_JSON` comment ~line 934)
- Test: `backend/.../features/chat/test_pic_store.py`, `test_pic_registry.py`, `test_escalation_pic_wiring.py`

**Interfaces:**
- Produces (`whatsapp_numbers.py`):
  ```python
  E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
  def split_numbers(value: object) -> list[str]   # None/"" -> []; str split on , ; and newlines; list/tuple -> str(item); stripped, empties dropped, exact duplicates dropped, order kept. Raw text, NOT normalised.
  def normalize_e164(raw: str) -> str | None       # drop a leading "whatsapp:", then spaces - . ( ); return it if it matches E164_RE, else None
  def invalid_numbers(values: list[str]) -> list[str]  # the raw entries normalize_e164 refuses
  def valid_numbers(values: list[str]) -> list[str]    # normalised, de-duplicated, order kept; invalid ones dropped
  ```
- Produces: `PicRecord.pic_whatsapp: list[str]` and `PicEntry.pic_whatsapp: list[str]` (same position; a `__post_init__` coerces any str/list through `split_numbers` with `object.__setattr__`, so `PicEntry(pic_whatsapp="")` and `PicEntry(pic_whatsapp="+601")` keep working). Both gain `@property primary_whatsapp -> str` (first entry or `""`). `PicRecord.__eq__/__hash__` use `tuple(self.pic_whatsapp)`.
- Produces: `PicStore.set(..., pic_whatsapp: str | list[str], ...)` writes `"pic_whatsapp": <first number or "">` (rollback-safe: the old code reads a string here) **and** `"pic_whatsapp_numbers": <full list>`. Reads (`get`, `list_all`) use one helper `_pic_numbers(data) -> list[str]`: `pic_whatsapp_numbers` when it is a list, else `split_numbers(data.get("pic_whatsapp"))`.
- `build_pic_registry`: `pic_whatsapp` stays a required key (an entry without it is still skipped, as today) and may be a string or a list.
- `_send_wa` (legacy AI path) uses `pic.primary_whatsapp` in place of `pic.pic_whatsapp`; nothing else in it changes.

- [ ] **Step 1: Write `contracts/whatsapp_numbers.json`**: `{"cases": [{"raw": ..., "e164": ... | null}, ...]}` with at least: `"+60123456789"`→`"+60123456789"`; `"whatsapp:+60123456789"`→same; `"+60 12-345 6789"`→same; `"(+60) 12.345.6789"`→same; `"whatsapp:+60 12-345 6789"`→same; `"012-345 6789"`→null; `"0060123456789"`→null; `"+0123456789"`→null; `"+6012"`→null; `"+6012345678901234"`→null; `""`→null; `"abc"`→null.
- [ ] **Step 2: Write the failing tests**:
  - `test_whatsapp_numbers.py`: `test_normalize_matches_golden` (parametrized over the contract); `test_split_numbers_shapes` (`None`→`[]`, `""`→`[]`, `"+601, +602;+603\n+601"`→`["+601","+602","+603"]`, `["+601", "", " +602 "]`→`["+601","+602"]`); `test_valid_and_invalid_partition` (`["+60123456789", "012-345 6789", "whatsapp:+60123456789"]` → valid `["+60123456789"]`, invalid `["012-345 6789"]`).
  - `test_pic_store.py`: `test_store_reads_every_legacy_shape` (docs with `pic_whatsapp` `"+601..."`, `""`, `"+601..., +602..."`, missing, and a doc with `pic_whatsapp_numbers` list plus a stale `pic_whatsapp` string → lists `[..1]`, `[]`, `[..1, ..2]`, `[]`, the `_numbers` list); `test_store_writes_first_number_to_the_old_key` (`set(..., pic_whatsapp=["+601...", "+602..."])` writes `pic_whatsapp == "+601..."` and `pic_whatsapp_numbers == [both]`; `[]` writes `""` and `[]`). Use the file's existing fake Firestore client.
  - `test_pic_registry.py`: `test_pic_map_json_accepts_string_or_list` (`"pic_whatsapp": "+601"` → `["+601"]`; `["+601","+602"]` → both); `test_pic_entry_coerces_legacy_string` (`PicEntry(pic_name="a", pic_email="a@x.my", pic_whatsapp="+601").pic_whatsapp == ["+601"]`, `primary_whatsapp == "+601"`); `test_store_record_numbers_reach_the_entry`.
  - `test_escalation_pic_wiring.py`: `test_legacy_send_wa_uses_first_number_only` (a PIC with two numbers → the fake Twilio gets exactly one call, to `"whatsapp:" + first`; a PIC with `""` → the same `"whatsapp:"` target as today's code produces).
- [ ] **Step 3: Run** `uv run pytest src/chatbot/features/chat/test_whatsapp_numbers.py src/chatbot/features/chat/test_pic_store.py src/chatbot/features/chat/test_pic_registry.py src/chatbot/features/chat/test_escalation_pic_wiring.py -q`. Expected: FAIL (module missing, string fields).
- [ ] **Step 4: Implement** the module and the field changes above. Update the `config.py` comment to say `pic_whatsapp` may be a string or a list of E.164 numbers.
- [ ] **Step 5: Run** the four files, then the whole `features/chat` folder (every `PicEntry(pic_whatsapp="")` in existing tests must still pass). Expected: PASS.
- [ ] **Step 6: Commit** `feat(escalation): PIC WhatsApp numbers as a list, back-compatible with the single string`.

---

### Task 2: WhatsApp numbers per dealer role

**Files:**
- Modify: `backend/.../features/chat/pic_store.py` (`DealerRecord` ~line 67, `_dealer_record_from_dict` ~line 143, `DealerStore.set` ~line 213)
- Test: `backend/.../features/chat/test_pic_store.py`

**Interfaces:**
- Consumes: `split_numbers` (Task 1).
- Produces: `DealerRecord.whatsapp: dict[str, list[str]] = field(default_factory=dict)` (role in `DEALER_ROLES` → raw numbers), included in `__eq__` and `__hash__` (as sorted `(role, tuple(numbers))`). `DealerRecord.whatsapp_for(role: str) -> list[str]`: the role's list, or `[]`. **No fallback**: unlike `contact("cre")`, no group number exists to fall back to.
- Produces: `DealerStore.set(dealer, emails, cc_emails=None, contacts=None, region="", whatsapp: dict[str, list[str]] | None = None)`. `None` writes no `whatsapp` key (the pre-E1 body, byte-identical); a dict writes `{role: split_numbers(v)}` for roles in `DEALER_ROLES` with a non-empty list. `_dealer_record_from_dict` reads `whatsapp` the same way (non-dict → `{}`).

- [ ] **Step 1: Write the failing tests**: `test_dealer_whatsapp_round_trip` (set with `{"principal": ["+601"], "owner": "+602, +603", "nobody": ["+609"], "cre": []}` → stored `{"principal": ["+601"], "owner": ["+602", "+603"]}`; `get` returns the same and `whatsapp_for("cre") == []`); `test_dealer_set_without_whatsapp_writes_old_body` (the stored dict has no `whatsapp` key); `test_dealer_doc_without_whatsapp_loads_empty`; `test_dealer_equality_includes_whatsapp`.
- [ ] **Step 2: Run** `uv run pytest src/chatbot/features/chat/test_pic_store.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the field, method, reader and writer.
- [ ] **Step 4: Run** `test_pic_store.py` and `test_escalation_policy.py` / `test_escalation_ladder.py` (they build `DealerRecord`s). Expected: PASS.
- [ ] **Step 5: Commit** `feat(escalation): WhatsApp numbers per dealer ladder role`.

---

### Task 3: Admin API accepts and validates number lists

**Files:**
- Modify: `backend/.../features/chat/pic_admin_router.py` (`PicUpsertBody` ~line 92, `DealerUpsertBody` ~line 104, `upsert_pic` ~line 211, `upsert_dealer` ~line 255)
- Test: `backend/.../features/chat/test_pic_admin_router.py`

**Interfaces:**
- Consumes: `split_numbers`, `normalize_e164`, `invalid_numbers` (Task 1); `DealerStore.set(..., whatsapp=...)` (Task 2).
- `PicUpsertBody.pic_whatsapp: list[str] | str = ""` with `def numbers(self) -> list[str]` (= `split_numbers(self.pic_whatsapp)`). The pre-0129 drawer posts the list it received as one comma string; that must parse the same.
- `DealerUpsertBody.whatsapp: dict[str, list[str] | str] | None = None`. A key outside `DEALER_ROLES` → 422 `"unknown role: <key>"`.
- New helper `_reject_bad_numbers(values: list[str]) -> None`: 422 with detail `"<raw>: not a WhatsApp number in international format, e.g. +60123456789"` for the first invalid entry.
- `upsert_pic` stores `pic_whatsapp=[normalize_e164(n) for n in body.numbers()]` (all valid by then). `upsert_dealer`: when `body.whatsapp is None`, pass the stored record's `whatsapp` from the `before` dict it already reads (an older client that does not know the field must not wipe numbers, since `DealerStore.set` is a whole-document `.set()`); otherwise the normalised dict. `escalation_manager_whatsapp` is out of scope and unchanged.

- [ ] **Step 1: Write the failing tests**: `test_pic_numbers_saved_normalised` (`["+60 12-345 6789", "whatsapp:+60198765432"]` → store gets `["+60123456789", "+60198765432"]`); `test_old_drawer_comma_string_round_trips` (`"+60123456789,+60198765432"` → the same list); `test_local_number_refused_with_its_text` (`["012-345 6789"]` → 422, detail starts `"012-345 6789: not a WhatsApp number"`; nothing stored); `test_dealer_role_numbers_saved` (`{"principal": ["+60123456789"]}` → store call carries it); `test_dealer_unknown_role_refused`; `test_dealer_save_without_whatsapp_keeps_stored_numbers` (stored record has owner numbers; a PUT without `whatsapp` passes them through); `test_list_pics_returns_numbers_as_list` (GET `/admin/escalation/pics` row has `pic_whatsapp` as a JSON list).
- [ ] **Step 2: Run** `uv run pytest src/chatbot/features/chat/test_pic_admin_router.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the router test and `test_pic_address_validation.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(escalation): routing admin API takes several WhatsApp numbers per PIC and dealer role`.

---

### Task 4: The flag, the `ladder_reminder` template and the guarded sender

**Files:**
- Create: `backend/.../features/chat/escalation_whatsapp.py`, `backend/.../features/chat/test_escalation_whatsapp.py`
- Modify: `backend/.../platform/config.py` (after `escalation_policy_steps_json` ~line 1273), `deploy/tenants/example.env` (beside `ESCALATION_POLICY_*` ~line 534), `backend/.../features/chat/whatsapp_templates.py`, `deploy/twilio/whatsapp-templates.md`
- Test: `backend/.../features/chat/test_whatsapp_templates.py`

**Interfaces:**
- Consumes: `normalize_e164`, `valid_numbers` (Task 1); `TemplateMessage`, `TwilioChannelAdapter.send_template(to: str, template: TemplateMessage) -> None` (existing, swallows and logs Twilio errors); `mask_recipient` (`audit_events`).
- Config: `escalation_whatsapp_enabled: bool = False`. `example.env`: `ESCALATION_WHATSAPP_ENABLED=false` with a comment: sends approved templates only (`pic_alert`, `ladder_reminder` in `WHATSAPP_TEMPLATE_SIDS_JSON`), never free text; ladder rungs also need `"whatsapp"` in that step's `channels`; dry run follows `ESCALATION_POLICY_DRY_RUN`.
- `whatsapp_templates.py`: add `"ladder_reminder"` to `TEMPLATE_KEYS`, and
  ```python
  def ladder_reminder(settings, *, conv_id: str, label: str, dealer: str | None,
                      elapsed_working_hours: float) -> TemplateMessage | None
  # {{1}} stage label (label or "ESCALATION"), {{2}} case number, {{3}} dealer (or "-"),
  # {{4}} working hours unanswered as f"{h:.1f}", {{5}} CRM link (crm_case_link). No customer data.
  ```
- `escalation_whatsapp.py`:
  ```python
  @dataclass(frozen=True)
  class WhatsAppResult:
      status: str          # "disabled" | "no_recipients" | "dry_run" | "no_template" | "no_twilio" | "sent"
      numbers: list[str]   # E.164 numbers sent to, or that would be in a dry run
      dropped: int         # invalid entries + the customer's own number

  async def send_escalation_whatsapp(
      settings, twilio, *, conv_id: str, leg: str, numbers: list[str],
      template: TemplateMessage | None, customer_phone: str | None, dry_run: bool,
  ) -> WhatsAppResult
  ```
  Order: flag off → `disabled` (no log, no call). `valid_numbers(numbers)` minus `normalize_e164(customer_phone)` → empty → `no_recipients` (log `escalation_whatsapp_no_recipients`, conv_id, leg, dropped). `dry_run` → log `escalation_whatsapp_dry_run` with masked numbers and `has_template`, return `dry_run`. Template None → log `escalation_whatsapp_no_template` (conv_id, leg) and return. `twilio` None → `no_twilio`. Else `send_template("whatsapp:" + n, template)` per number, each in its own `try` (a raise costs that number, not the rest), and return `sent`. Never raises, never calls `send_message`.
- `whatsapp-templates.md`: a new section "5. ladder_reminder (variable order: stage, case, dealer, hours, link)" with the variable table and the English and Malay text from "Yuda's live steps" below, plus a line under `pic_alert` that the E1 PIC leg uses it with **no** free-text fallback. Leave `dealer_alert` reserved.

- [ ] **Step 1: Write the failing tests** (`test_escalation_whatsapp.py`, a fake Twilio recording `send_template` and `send_message`):
  - `test_flag_off_sends_nothing`; `test_sends_template_to_each_valid_number` (two numbers → two `send_template` calls to `whatsapp:+60...`, status `sent`).
  - `test_duplicate_numbers_sent_once` (`["+60123456789", "whatsapp:+60 12-345 6789"]` → one call).
  - `test_customer_number_never_messaged` (customer phone `"+60 12-345 6789"`, numbers `["+60123456789", "+60198765432"]` → only `+60198765432`, `dropped == 1`; with only the customer's number → `no_recipients`, no call).
  - `test_invalid_numbers_skipped` (`["012-345 6789"]` → `no_recipients`, `dropped == 1`).
  - `test_no_template_never_sends_free_text` (template None → `no_template`, zero calls of both methods).
  - `test_dry_run_sends_nothing_and_logs_masked` (structlog capture: the event has no full number).
  - `test_one_failing_number_does_not_stop_the_rest` (fake raises on the first).
  - `test_whatsapp_templates.py`: `test_ladder_reminder_variables` (SID map `{"ladder_reminder": "HX1"}` → variables `{"1": "1ST REMINDER", "2": "42", "3": "kl", "4": "4.5", "5": <link>}`; empty label → `"ESCALATION"`; no SID → None).
  - `test_example_env_documents_the_flag` (`ESCALATION_WHATSAPP_ENABLED=false` present in `deploy/tenants/example.env`; path built as `test_case_notes.py` builds `EXAMPLE_ENV`).
- [ ] **Step 2: Run** `uv run pytest src/chatbot/features/chat/test_escalation_whatsapp.py src/chatbot/features/chat/test_whatsapp_templates.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** both files. Expected: PASS.
- [ ] **Step 5: Commit** `feat(escalation): guarded WhatsApp template sender and the ladder_reminder template (flag ESCALATION_WHATSAPP_ENABLED)`.

---

### Task 5: Ladder steps gain `channels`

**Files:**
- Create: `contracts/ladder_steps_whatsapp.json`
- Modify: `backend/.../features/chat/escalation_policy.py` (`EscalationStep` ~line 44, `load_steps` ~line 124, `describe` ~line 251), `deploy/tenants/example.env` (the `ESCALATION_POLICY_STEPS_JSON` comment ~line 538)
- Test: `backend/.../features/chat/test_escalation_policy.py`

**Interfaces:**
- Consumes: `DealerRecord.whatsapp_for` (Task 2), `valid_numbers` (Task 1).
- Produces: `WHATSAPP = "whatsapp"`. `EscalationStep.channels: tuple[str, ...] = ()`, and `__post_init__` sets `channels = (self.channel,)` when empty (so every existing constructor, `DEFAULT_STEPS` and `dataclasses.replace` keep today's meaning). `@property sends_whatsapp -> bool`.
- `load_steps`: a row may carry `"channels": [...]`. Each entry must be one of `email`, `phone`, `whatsapp`; exactly one of `email`/`phone` must be present (WhatsApp is an addition to a rung, never the rung's only transport, and a rung cannot be both an email and a phone task); `channel` is then `phone` if present else `email`. `channels` wins over a `channel` key in the same row. A violation is an invalid table → `DEFAULT_STEPS` (the existing fail-open rule). A row with only `channel` behaves exactly as today.
- `resolve_whatsapp_recipients(step: EscalationStep, dealer: DealerRecord | None) -> list[str]`: `[]` unless `step.sends_whatsapp` and dealer is not None; else `valid_numbers` over `dealer.whatsapp_for(role)` for each **To** role in `DEALER_ROLES`, in role order. CC roles and PRO-NET roles are never included.
- `describe(step, to, cc, whatsapp: list[str] | None = None)`: when `whatsapp` is not None, adds `"channels": list(step.channels)` and `"whatsapp_to": [mask_recipient(n) for n in whatsapp]` (import `mask_recipient` from `chatbot.features.privacy.pii`, not `audit_events`, to keep this module free of store imports); when None, the dict is exactly today's.
- `contracts/ladder_steps_whatsapp.json`: the table Yuda will paste (`DEFAULT_STEPS` as JSON, plus `"channels": ["email","whatsapp"]` on steps 3, 4 and 6 and `"channels": ["phone"]` on step 5), the JSON in "Yuda's live steps" item 5.

- [ ] **Step 1: Write the failing tests**: `test_default_steps_channels_unchanged` (steps 1-4 and 6 `("email",)`, step 5 `("phone",)`, none `sends_whatsapp`); `test_channels_row_parses` (`["email","whatsapp"]` → `channel == "email"`, `sends_whatsapp`); `test_phone_plus_whatsapp_parses`; parametrized `test_bad_channels_fall_back_to_default` (`["whatsapp"]`, `["email","phone"]`, `["sms"]`, `[]`); `test_legacy_channel_row_unchanged`; `test_whatsapp_recipients_to_roles_only` (step 3 with principal `["+60111111111"]`, owner (a CC role there) `["+60122222222"]` → only the principal's); `test_whatsapp_recipients_empty_without_channel`; `test_describe_unchanged_without_whatsapp` (dict equals today's keys exactly); `test_contract_table_parses` (loading `contracts/ladder_steps_whatsapp.json` gives the default steps' roles, delays, labels and `fires_after_reply`, with WhatsApp only on 3, 4, 6).
- [ ] **Step 2: Run** `uv run pytest src/chatbot/features/chat/test_escalation_policy.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement**, and extend the `example.env` steps comment: rows may carry `channels` (`email`|`phone`, plus optional `whatsapp`); see `contracts/ladder_steps_whatsapp.json`.
- [ ] **Step 4: Run** the policy tests and `test_escalation_ladder.py` (unchanged, still green). Expected: PASS.
- [ ] **Step 5: Commit** `feat(escalation): ladder steps declare channels, WhatsApp as an optional addition`.

---

### Task 6: The ladder sends the WhatsApp leg

**Files:**
- Modify: `backend/.../features/chat/escalation_notifier.py` (new method beside `send_ladder_step` ~line 469), `backend/.../features/chat/escalation_ladder.py` (`sweep_ladder` ~line 152, `_advance_one` ~lines 320-438)
- Test: `backend/.../features/chat/test_escalation_ladder.py`

**Interfaces:**
- Consumes: `send_escalation_whatsapp`, `WhatsAppResult` (Task 4); `whatsapp_templates.ladder_reminder` (Task 4); `resolve_whatsapp_recipients`, `describe(..., whatsapp=)`, `sends_whatsapp` (Task 5).
- Produces: `EscalationNotifier.send_whatsapp(self, *, conv_id: str, leg: str, numbers: list[str], template: TemplateMessage | None, customer_phone: str | None, dry_run: bool) -> WhatsAppResult` (delegates with `self._settings`, `self._twilio`).
- `sweep_ladder` passes `whatsapp_enabled=bool(getattr(settings, "escalation_whatsapp_enabled", False))` and `settings` into `_advance_one`. In `_advance_one`, with `wa_on = whatsapp_enabled and step.sends_whatsapp`:
  - `wa = resolve_whatsapp_recipients(step, dealer) if wa_on else []`; the plan uses `describe(step, to, cc, whatsapp=wa if wa_on else None)` (flag off or email-only step = today's plan dict).
  - The "skipped" test becomes `not to and not wa and step.channel != PHONE`.
  - Dry run returns as today (the plan, logged as `escalation_ladder_dry_run`, already lists the masked numbers); nothing is sent.
  - After the stamp: the phone task or (only when `to` is non-empty) the email leg run unchanged. Then, when `wa`: `notifier.send_whatsapp(conv_id=ticket_id, leg=f"ladder_step{n}", numbers=wa, template=whatsapp_templates.ladder_reminder(settings, conv_id=ticket_id, label=step.label, dealer=dealer.dealer, elapsed_working_hours=elapsed_hours), customer_phone=_customer_phone(conv), dry_run=False)`; when its status is `sent`, one `_audit_step(..., to=result.numbers, transport="whatsapp", delivery_status="delivered")`. The return dict gains `"whatsapp_status": result.status`; `action` is the email/phone action, or `"whatsapp"` when only the WhatsApp leg ran.
  - `_customer_phone(conv) -> str | None`: `conv["meta"]["sender"]["phone_number"]` when present.
  - A WhatsApp result never calls `mark_send_failed` (that flags the email address).
- The test `_Notifier` fake gains `async def send_whatsapp(self, **kw)` recording `("whatsapp", kw)` and returning `WhatsAppResult("sent", kw["numbers"], 0)`.

- [ ] **Step 1: Write the failing tests** (steps JSON from `contracts/ladder_steps_whatsapp.json` via `escalation_policy_steps_json`; `_DEALER` copy with `whatsapp={"principal": ["+60111111111"], "owner": ["+60122222222"]}`):
  - `test_whatsapp_rung_sends_after_email` (step 3 due, flag on → calls in order stamp, send, whatsapp; numbers `["+60111111111"]`; template variables `{"1": "1ST REMINDER", "2": "42", ...}` with SID map `{"ladder_reminder": "HX1"}`).
  - `test_flag_off_ignores_whatsapp_channel` (same table, flag off → no `whatsapp` call and the acted dict equals the email-only run's).
  - `test_default_table_never_calls_whatsapp` (flag on, no steps JSON).
  - `test_dry_run_lists_masked_numbers_and_sends_nothing` (`escalation_policy_dry_run=True` → action `dry_run`, `whatsapp_to` masked, no stamp, no whatsapp call).
  - `test_rerun_after_stamp_sends_no_second_whatsapp` (`escalation_step3_sent_at` already set → nothing).
  - `test_role_with_whatsapp_but_no_email_gets_whatsapp_only` (principal email blank, number set → no `send`, one `whatsapp`, no `mark_send_failed`, action `whatsapp`).
  - `test_customer_phone_reaches_the_sender` (conv `meta.sender.phone_number` passed as `customer_phone`).
  - `test_whatsapp_audit_row` (InMemoryAuditLog: one row `transport="whatsapp"`, recipients masked) and none when the result is `no_template`.
- [ ] **Step 2: Run** `uv run pytest src/chatbot/features/chat/test_escalation_ladder.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `test_escalation_ladder.py`, `test_escalation_policy.py`, `test_escalation_notifier.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(escalation): ladder rungs with a WhatsApp channel send the ladder_reminder template`.

---

### Task 7: `notify_targets` WhatsApps the PIC

**Files:**
- Modify: `backend/.../features/chat/escalation_notifier.py` (`notify_targets` ~line 738; new private `_pic_whatsapp_leg`)
- Test: `backend/.../features/chat/test_escalation_notify_targets.py`

**Interfaces:**
- Consumes: `send_whatsapp` (Task 6), `whatsapp_templates.pic_alert` (existing: `{{1}}` case, `{{2}}` category, `{{3}}` dealer, `{{4}}` link), `PicEntry.pic_whatsapp` list (Task 1).
- Produces: `async def _pic_whatsapp_leg(self, slug: str, content: EscalationContent, dealers: list[str], ctx: dict[str, Any]) -> None`. Called inside the `for key in keys` loop **only** when `leg == "pic"`, the email leg's `ok` is True, and `self._settings.escalation_whatsapp_enabled`. It resolves the PIC (`self._resolve_pic(slug)`), returns when it has no numbers, builds `pic_alert(settings, conv_id=content.conv_id, category=slug, dealer=", ".join(dealers) or None)`, calls `send_whatsapp(..., leg="pic_whatsapp", customer_phone=content.customer_phone, dry_run=bool(self._settings.escalation_policy_dry_run))`, and on status `sent` writes `_record_delivery(conv_id, leg="pic_whatsapp", recipients=result.numbers, transport="whatsapp", ok=True, **ctx)`. Any exception is caught and logged (`escalation_pic_whatsapp_failed`). It never changes `results` or `sent_to`, and never calls `_record_delivery` with `ok=False` (that would stamp a send failure and post a failure note about the email).

- [ ] **Step 1: Write the failing tests** (a fake Twilio with `send_template`/`send_message`; `_AFTERSALES` variant with `pic_whatsapp=["+60111111111", "+60122222222"]`; settings `escalation_whatsapp_enabled=True`, `escalation_policy_dry_run=False`, `whatsapp_template_sids_json='{"pic_alert": "HX9"}'`):
  - `test_pic_with_numbers_gets_pic_alert_template` (two `send_template` calls, ContentSid `HX9`, variables `{"1": conv_id, "2": "aftersales", "3": "-" or the dealers, "4": link}`; one audit row `ESCALATION_PIC_WHATSAPP`, transport `whatsapp`).
  - `test_flag_off_makes_no_twilio_call` (byte-identical: results, audit rows and sender calls equal a run without Twilio).
  - `test_failed_email_leg_gets_no_whatsapp` (sender refuses the PIC mail → zero Twilio calls).
  - `test_dealer_leg_gets_no_whatsapp`.
  - `test_no_pic_alert_sid_never_sends_free_text` (empty SID map → zero `send_template` and zero `send_message`).
  - `test_dry_run_env_sends_nothing` (`escalation_policy_dry_run=True`).
  - `test_result_map_unchanged_by_whatsapp` (`{"dept:aftersales": True, ...}` same with the flag on or off, and with Twilio raising).
  - `test_pic_number_equal_to_customer_is_not_messaged` (content `customer_phone="+60 11-111 1111"` → only `+60122222222`).
  - `test_template_variables_carry_no_customer_data` (none of the content's customer name, phone, email or transcript text appears in any variable value).
- [ ] **Step 2: Run** `uv run pytest src/chatbot/features/chat/test_escalation_notify_targets.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the file, `test_escalate_dialog_router.py` and `test_escalation_router.py` (both callers of `notify_targets`). Expected: PASS.
- [ ] **Step 5: Commit** `feat(escalation): escalation rounds also WhatsApp the PIC (pic_alert template, flag on)`.

---

### Task 8: Fork 0129: number chips in the routing drawers

**Files:**
- Create: `deploy/chatwoot-fork/patches/0129-escalation-routing-whatsapp-numbers.patch` (header in the 0110/0111 style: what, why, flag note, files), `deploy/chatwoot-fork/tests/test_routing_whatsapp_numbers_patch.py`
- The patch creates `app/javascript/dashboard/views/escalationRouting/PhoneChips.vue` and modifies `routingHelpers.js`, `PicDrawer.vue`, `DealerDrawer.vue` in that folder (chain: 0101 only).

**Interfaces:**
- Consumes: the API shapes of Task 3 (GET returns `pic_whatsapp` as a list and dealer `whatsapp` as `{role: [numbers]}`; PUT accepts the same); `contracts/whatsapp_numbers.json` (Task 1).
- `routingHelpers.js` additions (pure, exported): `normalizeE164(value) -> string | null` (the backend rules exactly); `isE164(value) -> boolean`; `splitNumbers(value) -> string[]` (array → trimmed non-empty strings; string → split on `,` `;` newline); `whatsappFrom(form) -> { [role]: string[] }` over `DEALER_ROLES`, reading `form[`${key}_wa`]`, normalised, non-empty roles only.
- `PhoneChips.vue`: `EmailChips.vue`'s behaviour and props (`modelValue`, `label`, `placeholder` default `'Type a number, press Enter'`; emits `update:modelValue`, `invalid`), except: input splits on `,` `;` newline (not spaces, numbers contain them); a valid entry is stored normalised; an invalid one stays as a red chip with `"<x>" is not a WhatsApp number in international format (e.g. +60123456789). Fix or remove it to save.`
- `PicDrawer.vue`: `form.pic_whatsapp` becomes an array (`splitNumbers(p.pic_whatsapp)` on load, `[]` blank); the single input is replaced by `<PhoneChips v-model="form.pic_whatsapp" label="Add a WhatsApp number" @invalid="waInvalid = $event" />` under the label "WhatsApp numbers (optional)" and the hint "Each number gets the escalation alert on WhatsApp when WhatsApp alerts are switched on."; `canSave` also needs `!waInvalid`; the body sends the array.
- `DealerDrawer.vue`: each role row in "Ladder contacts" gains a `PhoneChips` (`v-model="form[`${role.key}_wa`]"`, label `` `${role.label} WhatsApp` ``) under the email input; `blank()` and the load watcher add `<role>_wa` arrays from `d.whatsapp`; `canSave` also needs no invalid chips; the body adds `whatsapp: whatsappFrom(form.value)`. The "somebody" rule is unchanged (numbers alone do not make a dealer valid: the email leg is the record).
- No flag: the fields only store numbers; nothing sends without the backend flag.

- [ ] **Step 1: Rebuild the chain state:** `sh tests/simulate_patch_chain.sh escalationRouting/PicDrawer.vue` (and `DealerDrawer.vue`, `routingHelpers.js`) prints `ok 0101-...`; write the hunks against those files.
- [ ] **Step 2: Write the failing tests** (structure like `test_escalation_routing_refresh_patch.py`: build files from the patches with `git apply --include`, run helpers under node when present):
  - `test_chain_applies` (0101 then 0129 for the four files, all `ok`).
  - `test_normalize_matches_golden` (node over `contracts/whatsapp_numbers.json`).
  - `test_split_numbers_reads_old_string` (`"+601, +602"` → two; `["+601"]` → one; `""` → none).
  - `test_whatsapp_from_form` (`{principal_wa: ["+60 11-111 1111"], owner_wa: []}` → `{principal: ["+60111111111"]}`).
  - `test_pic_drawer_posts_array` (patched PicDrawer's save body holds `pic_whatsapp: splitNumbers(form.value.pic_whatsapp)` or the array directly, and the old `<input v-model="form.pic_whatsapp"` line is gone).
  - `test_dealer_drawer_posts_whatsapp` (`whatsapp: whatsappFrom(form.value)` in the body; one `PhoneChips` per role via `v-for`).
  - `test_no_v_html`, `test_imports_are_known` (only `vue`, `dashboard/composables`, `dashboard/api/protonAdmin`, and sibling files).
- [ ] **Step 3: Run** `cd deploy/chatwoot-fork && python3 -m pytest tests/test_routing_whatsapp_numbers_patch.py -q`. Expected: FAIL.
- [ ] **Step 4: Write the patch**; `sh tests/simulate_patch_chain.sh PhoneChips.vue` and the three modified files: all `ok`.
- [ ] **Step 5: Run** the new test and the whole fork suite (0101's own test unchanged). Expected: PASS.
- [ ] **Step 6: Commit** `feat(fork): several WhatsApp numbers per PIC and dealer role in Escalation Routing (patch 0129)`.

---

### Task 9: Deploy kit (in repo only)

Nothing here touches the VM. Model the files on Phase 2's kit (`scripts/ops/proton_deploy_reply_modes.sh`, `scripts/ops/tests/test_proton_deploy_reply_modes.sh`, `docs/runbooks/proton-reply-modes-deploy.md`) and change only what this list says. E1 is one backend layer plus the Chatwoot image: no agent layer, no Caddy route (`/admin/escalation/*` is already routed).

**Files:**
- Create: `scripts/ops/patches/backend-whatsapp-ladder.patch`, `scripts/ops/proton_deploy_whatsapp_ladder.sh`, `scripts/ops/tests/test_proton_deploy_whatsapp_ladder.sh`, `docs/runbooks/proton-whatsapp-ladder-deploy.md`

**Interfaces:**
- Base of the patch: **`fff247d0`**.
- `proton_deploy_whatsapp_ladder.sh`: `NAME=whatsapp-ladder`; modes `--dry-run` (env report + `patch --check`), `--apply`, `--verify` (files present; `docker exec proton-backend python -c "import chatbot.features.chat.escalation_whatsapp, chatbot.features.chat.whatsapp_numbers"`), `--recreate`, `--rollback`, each delegating the patch work to `proton_deploy_backend_patch.sh` with `NAME=whatsapp-ladder` (backup `/backups/predeploy-backend-whatsapp-ladder`). The env report prints `ESCALATION_WHATSAPP_ENABLED`, `ESCALATION_POLICY_ENABLED`, `ESCALATION_POLICY_DRY_RUN` as true/false, `ESCALATION_POLICY_STEPS_JSON`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_WHATSAPP_NUMBER` as set/unset, and for `WHATSAPP_TEMPLATE_SIDS_JSON` only whether the keys `pic_alert` and `ladder_reminder` are present (parsed inside a `python3 -c`, values never printed). Warnings: flag true with either key missing ("WhatsApp legs will log no_template and skip"); flag true with any Twilio value unset; flag true and `ESCALATION_POLICY_DRY_RUN=false` ("PIC WhatsApp sends live now"); `ESCALATION_POLICY_STEPS_JSON` set but containing no `"whatsapp"` (ladder sends none). Never writes `tenants/proton.env`.

- [ ] **Step 1: Generate the patch** without tests or goldens: `rtk proxy git diff fff247d0 HEAD -- backend/apps/backend/src ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > scripts/ops/patches/backend-whatsapp-ladder.patch`. Check: `grep -c '^+++ b/.*test_' <patch>` is 0, and `git apply --check -R <patch>` passes on HEAD. (Run this after Tasks 1-7 are committed; if the controller has not committed them, diff the working tree instead and say so in the report.)
- [ ] **Step 2: Write the test** `test_proton_deploy_whatsapp_ladder.sh` from Phase 2's (fake trees, docker shim, real `patch`): dry run on a clean fake tree passes `--check`; the env report prints `WHATSAPP_TEMPLATE_SIDS_JSON: pic_alert=present ladder_reminder=missing` for a map holding only `pic_alert`, and no `HX` string appears anywhere in the output; each of the four warnings fires on its case and not otherwise; `--rollback` restores the backup; `--recreate` uses `--recreate` of the backend script, never a plain `compose up`.
- [ ] **Step 3: Run** `bash scripts/ops/tests/test_proton_deploy_whatsapp_ladder.sh`. Expected: FAIL (wrapper missing).
- [ ] **Step 4: Write the wrapper** (header comment: the layer, the copy-to-`/tmp` file list, the order, the backup path, the never-print-secrets rule) **and the runbook**: layers (backend hunks; Chatwoot image = next `proton-rcNN` with 0129); before you start (Meta approval state; numbers collected); copy files; dry run; apply; verify; `--recreate`; Cloud Build + image swap; the env lines (from "Yuda's live steps"); the rollout order (PIC leg dry → ladder dry → live); e2e and rehearsal; rollback in reverse order (flags off first, image, backend), with the note that the store kept writing the first number to `pic_whatsapp`, so a rolled-back backend reads every PIC correctly, and dealer `whatsapp` keys are simply ignored by it. If `--check` fails because proton lacks Phases 1-5, regenerate the patch from proton's actual base and re-run the dry run.
- [ ] **Step 5: Run** the test again, `bash -n` on the wrapper, and `bash scripts/ops/tests/test_proton_deploy_reply_modes.sh` (unchanged, still green). Expected: PASS.
- [ ] **Step 6: Commit** `chore(ops): WhatsApp ladder deploy kit (backend hunks, env report, runbook)`.

---

## Yuda's live steps (not implementer tasks)

The code above works whichever way each of these comes out; with no SID and no numbers it logs and sends nothing.

1. **Template wording sign-off (Proton), then Meta approval (Devoteam).** In the Twilio Content Template Builder (type Text, category **Utility**), create and submit for WhatsApp approval:
   - `pic_alert`: the existing draft in `deploy/twilio/whatsapp-templates.md` section 1 (`{{1}}` case, `{{2}}` category, `{{3}}` dealer, `{{4}}` CRM link).
   - `ladder_reminder` (new), variables `{{1}}` stage (e.g. `1ST REMINDER`), `{{2}}` case number, `{{3}}` dealer, `{{4}}` working hours unanswered (e.g. `4.5`), `{{5}}` CRM link:
     - English: `Proton CRM {{1}}: case {{2}} escalated to {{3}} has not been answered for {{4}} working hours. Please review and respond here: {{5}} Thank you.`
     - Bahasa Melayu: `Proton CRM {{1}}: kes {{2}} yang dieskalasikan kepada {{3}} belum dijawab selama {{4}} jam bekerja. Sila semak dan balas di sini: {{5}} Terima kasih.`
     - Sample values for Meta: `1ST REMINDER`, `12345`, `Proton Kuala Lumpur`, `4.5`, `https://crm.example.com/app/accounts/1/conversations/12345`.
     - The stage label stays English in the Malay body (it is the SOP's own wording); Proton chooses one language per key at sign-off, as for the other templates.
2. **Numbers (Proton action A20).** Collect PIC and dealer-role WhatsApp numbers in international format (`+60…`). Enter them in Escalation Routing after step 4 (never in the SLA Policies page, which no longer has the field).
3. **Backend:** copy the Task 9 kit to the VM `/tmp`; `--dry-run`, `--apply`, `--verify`, then `--recreate` (flags still off).
4. **Chatwoot image** `proton-rcNN` = current image + 0129, via Cloud Build (never on the VM or the Mac); pull and `up -d --force-recreate chatwoot-rails chatwoot-sidekiq`. Then enter the numbers (step 2) on the Escalation Routing page.
5. **Env lines** in `tenants/proton.env` (edit in place; the kit prints them), then `--recreate`:
   - `WHATSAPP_TEMPLATE_SIDS_JSON` gains `"pic_alert": "HX…"` and `"ladder_reminder": "HX…"` (keep any keys already there). Note: once `pic_alert` is present, the AI's own escalation path (`notify`) also switches from free text to that template, which is the intended effect.
   - `ESCALATION_WHATSAPP_ENABLED=true`, `ESCALATION_POLICY_DRY_RUN=true` (first).
   - `ESCALATION_POLICY_STEPS_JSON=` the one-line form of `contracts/ladder_steps_whatsapp.json`:
     ```json
     [{"step_no":1,"delay_working_hours":0,"to_roles":["cre","sales_aftersales_mgr"],"cc_roles":["principal","area_regional_mgr","hod"],"label":""},{"step_no":2,"delay_working_hours":2,"to_roles":[],"cc_roles":[],"label":"ACKNOWLEDGEMENT DUE"},{"step_no":3,"delay_working_hours":4,"to_roles":["principal"],"cc_roles":["owner","sales_aftersales_mgr","cre","area_regional_mgr","hod"],"label":"1ST REMINDER","channels":["email","whatsapp"]},{"step_no":4,"delay_working_hours":8,"to_roles":["owner"],"cc_roles":["principal","sales_aftersales_mgr","cre","area_regional_mgr","hod"],"label":"2ND REMINDER","channels":["email","whatsapp"]},{"step_no":5,"delay_working_hours":8,"to_roles":["principal","owner"],"cc_roles":["sales_aftersales_mgr","cre","area_regional_mgr","hod"],"label":"FINAL ESCALATION - TELEPHONE","channels":["phone"]},{"step_no":6,"delay_working_hours":48,"to_roles":["owner"],"cc_roles":["principal","area_regional_mgr","hod"],"label":"48H UNRESOLVED","fires_after_reply":true,"channels":["email","whatsapp"]}]
     ```
     Delay overrides set on the Ladder page still apply on top.
6. **Dry-run week.** Put the ladder page on Dry run. Escalate test cases to `dealer_testing` with a test PIC whose number is a team handset; read `escalation_whatsapp_dry_run` (PIC leg) and `escalation_ladder_dry_run` with `whatsapp_to` (ladder) in the backend logs. Then set `ESCALATION_POLICY_DRY_RUN=false` + `--recreate` (PIC leg live) and the ladder page to Live; confirm one template per number on the handset, none to the customer's number, and the audit rows (`transport=whatsapp`).
7. **E2E with a test login** (never the four Proton staff accounts): add two numbers to a test PIC and one to a test dealer Principal through the drawers; reload and see them as chips; a local-format number is refused. Update the tracker's Fix plan tab through Chrome after the re-test.
8. Record the deploy, flags, template SIDs (as "set", never the values) and rollback paths in memory and in the tracker.
