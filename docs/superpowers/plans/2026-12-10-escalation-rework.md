# Escalation Rework (Escalate dialog) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give agents one Escalate dialog that emails only people who have not been notified yet, includes the agent's message, the case number, a CRM link and the customer's photo, ready for Proton's online run-through on Monday 14 Dec 2026.

**Architecture:** A new backend router (`/escalation/dialog/{id}`) reads and writes the escalation state on the Chatwoot conversation (a `escalation_notified_targets` custom attribute) and calls a list-based notifier core that sends one email per new department and dealer. The emails are rendered from structured case content as text and HTML. A new Chatwoot fork patch adds the Escalate button and dialog to the conversation header. The existing label path is taught to respect the same targets record, so labels added by hand also email only new people.

**Tech Stack:** Python 3.12, FastAPI, pydantic, pytest (backend `uv`, agent `pip`), Vue 3 in the Chatwoot v4.15.1 fork via `git apply` patches, Python patch-content tests.

**Spec:** this plan implements Phase 1 of `docs/superpowers/plans/2026-12-10-pronet-feedback-roadmap.md` (MOM actions A1 to A4 and A7, feedback rows #14, #16, #17, #23, #24). Design canvas: https://claude.ai/artifact/J67xqfh9Wo3PipWGxDnAS3 (boards A1, A2, "Proposed HTML escalation email"). The MOM is the Google Doc `1iTM21pecw5J0CUuY2St9Cfw_V0o6ItjAFhHzBVZNq5k`.

## Global Constraints

- Work on `dev-yuda` (worktrees off it). Never merge or push to `main`.
- Every new behaviour sits behind a default-off flag. With every flag off, emails and endpoints stay byte-identical to today. Flags in this plan: `ESCALATE_DIALOG_ENABLED`, `ESCALATION_HTML_EMAIL_ENABLED`.
- A new env var goes into `backend/apps/backend/src/chatbot/platform/config.py` and `deploy/tenants/example.env`, names matching verbatim.
- Customer messages, the agent's message and every other user-supplied string are HTML-escaped before they enter an HTML email.
- The CRM link and the internal history never go into anything the customer receives.
- Never print, echo or write secret values (SMTP password, API keys, Chatwoot tokens) in code, logs, tests or commit messages.
- Prod env edits on the VM are handed to Yuda as commands; do not run `sed -i` on tenant env files.
- Backend tests: `cd backend/apps/backend && GOOGLE_API_KEY=test-key-not-real uv run pytest <path> -q`. Agent tests: `cd agent && pytest <path> -q`. Fork tests: `cd deploy/chatwoot-fork && python3 -m pytest tests -q` and `sh tests/simulate_patch_chain.sh <file>`.
- Commit messages end with:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01G1vXq4x8bQcB9en2gAnrbN
  ```

## Review Focus

1. **Double click on Escalate.** Two POSTs for the same conversation arrive together. Expected: each new person gets exactly one email. Pinned in Task 6 (`test_concurrent_escalations_send_once`).
2. **The label echo.** The dialog adds `dept_`/`dealer_`/`escalate` labels, which fires `conversation_updated` into the agent's `maybe_escalate`. Expected: no second email. Pinned in Task 6 (`test_targets_written_before_labels`) and Task 8 (`test_label_echo_after_dialog_sends_nothing`).
3. **Hostile text in the email.** A customer message such as `<img src=x onerror=alert(1)>` reaches a dealer's mail client. Expected: shown as text, never markup. Pinned in Task 3 (`test_html_escapes_customer_and_agent_text`).
4. **A send that fails.** SMTP refuses one leg. Expected: that person is not recorded as notified, so the next attempt retries them, and the audit row says failed. Pinned in Task 3 (`test_send_returns_false_on_smtp_error`) and Task 6 (`test_failed_leg_is_not_recorded_as_notified`).
5. **A phone or WhatsApp case.** There is no customer email. Expected: no email acknowledgement; WhatsApp gets the in-thread acknowledgement, phone gets none. Pinned in Task 6 (`test_ack_transport_follows_channel_on_first_escalation_only`).

---

## File map

| File | Responsibility |
|---|---|
| `backend/.../features/chat/escalation_attachments.py` (modify) | Read Chatwoot's real MIME type and file name (Task 1) |
| `backend/.../features/chat/crm_links.py` (create) | `crm_case_link()` moved here from `whatsapp_templates.py` (Task 2) |
| `backend/.../features/metrics/email_sender.py` (modify) | Optional HTML part; `send()` returns whether it went (Task 3) |
| `backend/.../features/chat/escalation_email.py` (create) | Render internal escalation email: subject, text, HTML (Task 3) |
| `backend/.../features/chat/escalation_content.py` (create) | Build structured case content from Chatwoot (Task 4) |
| `backend/.../features/chat/escalation_targets.py` (create) | Notified-targets record: keys, parse, split new/already (Task 5) |
| `backend/.../features/chat/escalation_notifier.py` (modify) | `notify_targets()` list-based core (Task 5) |
| `backend/.../features/chat/escalate_dialog_router.py` (create) | `GET`/`POST /escalation/dialog/{id}` (Task 6) |
| `backend/.../main.py`, `platform/config.py`, `deploy/tenants/example.env` (modify) | Wiring and flags (Tasks 3, 6) |
| `agent/app/services/dept_suggestion.py` (modify) | Store which department the AI suggested (Task 7) |
| `agent/app/services/sync.py`, `backend/.../escalation_router.py` (modify) | Label path sends only to new targets (Task 8) |
| `deploy/chatwoot-fork/patches/0110-escalate-dialog.patch` (create) | Escalate button + dialog + API module (Task 9) |
| `deploy/chatwoot-fork/patches/0111-sla-policy-drop-whatsapp.patch` (create) | Remove the unused WhatsApp field from SLA Policies (Task 10) |
| `scripts/ops/proton_deploy_escalate_dialog.sh`, `e2e/specs/escalate-dialog.spec.ts` (create) | Deploy, rollback, rehearsal (Task 11) |

`backend/...` = `backend/apps/backend/src/chatbot`.

---

### Task 1: Attach the customer's photo (A3, MOM #17)

**Files:**
- Modify: `backend/.../features/chat/escalation_attachments.py:98-178`
- Test: `backend/.../features/chat/test_escalation_attachments.py`

**Interfaces:**
- Produces: `collect(...)` unchanged signature; now returns real Chatwoot image/PDF attachments named after the file.

- [ ] **Step 1: Write the failing tests.** Use Chatwoot's real attachment shape (`file_type` is a category, the MIME type is in `content_type`):

```python
async def test_real_chatwoot_image_is_attached_with_its_content_type():
    att = {"file_type": "image", "content_type": "image/jpeg", "extension": "jpg",
           "data_url": "https://crm.example/rails/active_storage/blobs/abc/dashboard.jpg",
           "file_size": 1200}
    files, skipped = await collect(_fetcher_with([att], blob=b"x" * 1200), "335", budget_bytes=10_000)
    assert files == [("dashboard.jpg", b"x" * 1200, "image/jpeg")]
    assert skipped == []

async def test_name_falls_back_to_extension_when_url_has_none():
    att = {"file_type": "file", "content_type": "application/pdf", "extension": "pdf",
           "data_url": "https://crm.example/blobs/abc", "file_size": 10}
    files, _ = await collect(_fetcher_with([att], blob=b"%PDF"), "335", budget_bytes=10_000)
    assert files[0][0] == "attachment-1.pdf"

async def test_category_only_file_type_is_not_mistaken_for_a_mime_type():
    att = {"file_type": "image", "data_url": "https://crm.example/x.jpg", "file_size": 10}
    files, skipped = await collect(_fetcher_with([att], blob=b"x"), "335", budget_bytes=10_000)
    assert files == [] and skipped == ["x.jpg (unsupported type unknown)"]
```

Also change the existing fixture at line 59 so it uses `content_type` for the MIME type (its `file_type` holds a MIME string, which Chatwoot never sends, and that is what hid this bug).

- [ ] **Step 2: Run them.** `GOOGLE_API_KEY=test-key-not-real uv run pytest src/chatbot/features/chat/test_escalation_attachments.py -q`. Expected: the 3 new tests FAIL (`unsupported type image`).

- [ ] **Step 3: Implement `_mimetype(attachment: dict) -> str` and rewrite `_name(attachment, index) -> str`.** `_mimetype`: `content_type` if it contains `/`, else `file_type` if it contains `/`, else `""`. `_name`: `file_name`/`filename` if present; else the last path segment of `urlparse(data_url).path` if it contains a `.`; else `f"attachment-{index}.{extension}"` when `extension` is set; else `f"attachment-{index}"`. Use `_mimetype` at line 135.

- [ ] **Step 4: Run** the file again. Expected: all PASS.

- [ ] **Step 5: Commit** `fix(escalation): attach the customer's photo (read Chatwoot content_type, not the file category)`.

---

### Task 2: One CRM case link helper

**Files:**
- Create: `backend/.../features/chat/crm_links.py`
- Modify: `backend/.../features/chat/whatsapp_templates.py:101-111` (import from the new module; keep the name exported for existing callers)
- Test: `backend/.../features/chat/test_crm_links.py`

**Interfaces:**
- Produces: `crm_case_link(settings: Any, conv_id: str) -> str | None`. Returns `f"{crm_public_url.rstrip('/')}/app/accounts/{chatwoot_account_id}/conversations/{conv_id}"`, or `None` when `crm_public_url` is blank. (The WhatsApp template wrapper keeps returning `"-"` for `None`.)

- [ ] **Step 1: Write the failing tests:** `test_link_uses_public_url_and_account` (`crm_public_url="https://crm.proton.example/"`, account 1, conv "335" → `"https://crm.proton.example/app/accounts/1/conversations/335"`), `test_blank_public_url_gives_none`, and `test_whatsapp_template_still_renders_dash_without_url`.
- [ ] **Step 2: Run** `uv run pytest src/chatbot/features/chat/test_crm_links.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** the module and repoint `whatsapp_templates.crm_case_link` to `crm_links.crm_case_link(...) or "-"`.
- [ ] **Step 4: Run** the new file plus `test_whatsapp_templates*.py`. Expected: PASS.
- [ ] **Step 5: Commit** `refactor(escalation): share the CRM case link helper`.

---

### Task 3: HTML escalation email and an honest send result (A1b, A1d, MOM #16)

**Files:**
- Modify: `backend/.../features/metrics/email_sender.py:59-130`
- Create: `backend/.../features/chat/escalation_email.py`
- Modify: `backend/.../platform/config.py` (add `escalation_html_email_enabled: bool = False`), `deploy/tenants/example.env` (`ESCALATION_HTML_EMAIL_ENABLED=false`, one comment line)
- Test: `backend/.../features/metrics/test_email_sender.py`, `backend/.../features/chat/test_escalation_email.py`

**Interfaces:**
- Produces: `SmtpEmailSender.send(to, cc, subject, body, attachments, *, reply_to=None, in_reply_to=None, html: str | None = None) -> bool`. True when the SMTP server accepted the message; False when there was nothing to send (no recipients, no host, all blocked) or the send raised. It still never raises.
- Produces (in `escalation_email.py`):
  ```python
  @dataclass(frozen=True)
  class TranscriptLine:
      at: str        # "10 Dec, 09:02", tenant local time
      sender: str    # "Ahmad", "Proton", "Yuda"
      text: str

  @dataclass(frozen=True)
  class EscalationContent:
      conv_id: str
      title: str                      # first incoming message, one line, <=100 chars
      transcript: tuple[TranscriptLine, ...]   # oldest first, at most 10
      customer_name: str | None = None
      customer_phone: str | None = None
      customer_email: str | None = None
      vehicle: str | None = None      # "Proton X50 · DMO 1101"
      vehicle_model: str | None = None
      channel: str | None = None      # "WhatsApp", "Email", "Phone", "Facebook", ...
      priority: str | None = None
      agent_name: str | None = None
      agent_message: str | None = None
      escalated_at: str | None = None  # "10 Dec 2026, 09:12"
      customer_in_reply_to: str | None = None

  @dataclass(frozen=True)
  class RenderedEmail:
      subject: str
      text: str
      html: str

  def render_internal(content: EscalationContent, *, target_label: str,
                      escalated_to: str, crm_link: str | None,
                      attachment_names: list[str], skipped: list[str]) -> RenderedEmail
  ```
  `target_label` is the subject's middle part (the department name, or "Dealer" for a dealer-only escalation). `escalated_to` is the sentence part listing everyone in this round ("Aftersales and Petaling Jaya").

- [ ] **Step 1: Write the failing sender tests:** `test_html_part_is_added_as_alternative` (the message is `multipart/mixed` when attachments exist and contains a `text/plain` part, a `text/html` part and the attachment), `test_send_returns_true_when_accepted`, `test_send_returns_false_on_smtp_error` (the fake SMTP raises on `send_message`), and `test_send_returns_false_when_no_recipients`.

- [ ] **Step 2: Write the failing render tests:**

```python
def test_subject_carries_case_tag_department_customer_and_model():
    r = render_internal(_content(), target_label="Aftersales", escalated_to="Aftersales and Petaling Jaya",
                        crm_link=None, attachment_names=[], skipped=[])
    assert r.subject == "[CASE-335] Escalation: Aftersales · Ahmad · Proton X50"

def test_html_escapes_customer_and_agent_text():
    c = _content(agent_message="<b>call</b>", transcript=(TranscriptLine("10 Dec, 09:02", "Ahmad", "<img src=x onerror=alert(1)>"),))
    r = render_internal(c, target_label="Aftersales", escalated_to="Aftersales", crm_link=None, attachment_names=[], skipped=[])
    assert "<img src=x" not in r.html and "&lt;img src=x onerror=alert(1)&gt;" in r.html
    assert "&lt;b&gt;call&lt;/b&gt;" in r.html

def test_link_button_only_when_link_known():
    with_link = render_internal(_content(), target_label="Aftersales", escalated_to="Aftersales",
                                crm_link="https://crm.example/app/accounts/1/conversations/335", attachment_names=[], skipped=[])
    without = render_internal(_content(), target_label="Aftersales", escalated_to="Aftersales",
                              crm_link=None, attachment_names=[], skipped=[])
    assert 'href="https://crm.example/app/accounts/1/conversations/335"' in with_link.html
    assert "Open case #335 in the CRM" in with_link.text
    assert "Open case #335 in the CRM" not in without.html
    assert "Open case #335 in the CRM" not in without.text

def test_agent_message_block_only_when_message_given():
    with_msg = _render(_content(agent_message="Please call Ahmad today."))
    without = _render(_content(agent_message=None))
    assert "Message from Yuda" in with_msg.html and "Please call Ahmad today." in with_msg.text
    assert "Message from" not in without.html and "Message from" not in without.text

def test_attachments_and_skip_notes_listed():
    r = render_internal(_content(), target_label="Aftersales", escalated_to="Aftersales", crm_link=None,
                        attachment_names=["dashboard.jpg"], skipped=["video.mp4 (too large)"])
    assert "dashboard.jpg" in r.html and "dashboard.jpg" in r.text
    assert "video.mp4 (too large)" in r.html and "video.mp4 (too large)" in r.text

def test_reply_hint_names_the_case_tag():
    r = _render(_content())
    assert "Please keep [CASE-335] in the subject." in r.html
    assert "Please keep [CASE-335] in the subject." in r.text
```
  `_render(c)` = `render_internal(c, target_label="Aftersales", escalated_to="Aftersales", crm_link=None, attachment_names=[], skipped=[])`. `_content()` builds Ahmad / +60000000101 / "Proton X50 · DMO 1101" / WhatsApp / "Medium" / agent "Yuda" / message "Engine light came on this morning. Please call Ahmad today to book a service slot at Petaling Jaya." / two transcript lines, matching the canvas.

- [ ] **Step 3: Run** both test files. Expected: FAIL.
- [ ] **Step 4: Implement.** In `send()`: `msg.set_content(body)`, then `msg.add_alternative(html, subtype="html")` when `html` is given, then attachments (Python's `EmailMessage` turns this into `multipart/mixed` around the alternative). Return the bool described above. In `render_internal`: escape every interpolated value with `html.escape`; inline CSS only (mail clients drop `<style>`); a dark header strip "Proton Customer Care · Escalation", heading "Case #335 needs your action", the sentence "<agent> escalated this case to <escalated_to> on <escalated_at>.", the link button, an orange "Message from <agent>" box, a details table (Case, Customer, Vehicle, Department/Dealer, Channel and priority), "What the customer said" lines, attachments, and the footer "Reply to this email to update the case. Your reply is added to case #335 for the agent. Please keep [CASE-335] in the subject." The text part carries the same facts in the same order.
- [ ] **Step 5: Run** both files plus `test_escalation_notifier.py` (callers ignore the new return value). Expected: PASS.
- [ ] **Step 6: Commit** `feat(escalation): HTML escalation email with case number, CRM link and the agent's message`.

---

### Task 4: Case content from Chatwoot

**Files:**
- Create: `backend/.../features/chat/escalation_content.py`
- Test: `backend/.../features/chat/test_escalation_content.py`

**Interfaces:**
- Consumes: `EscalationContent`, `TranscriptLine` (Task 3).
- Produces: `async def build_content(chatwoot_request: _CWRequest, conv_id: str, *, settings: Settings, agent_name: str | None, agent_message: str | None, conversation: dict | None = None) -> EscalationContent`.

Rules, each pinned by a test:
- Transcript: public messages only (`private` false), `message_type` 0 (incoming, sender = contact name) and 1 (outgoing, sender = the agent's name, or "Proton" for a bot/agent-bot sender); activity messages (`message_type` 2) skipped; an attachment-only message becomes "sent a photo" / "sent a file"; last 10, oldest first; times in the tenant time zone the weekly report already uses.
- Title: the first incoming text, collapsed to one line and cut at 100 characters on a word boundary (port `_single_line` from `agent/app/services/sync.py`).
- Customer: `meta.sender.name`, `phone_number`, `email`; strip a leading `[DEMO] ` from the name.
- Vehicle: conversation `custom_attributes.vehicle_model` + `vehicle_plate`, else contact `custom_attributes.vehicle_model` + `vehicle_no`; joined as "Proton X50 · DMO 1101" (plate spaced as letters + digits when it is `[A-Z]+\d+`).
- Channel: from the inbox `channel_type` (`Channel::Whatsapp`/`Channel::TwilioSms` with WhatsApp medium → "WhatsApp", `Channel::Email` → "Email", `Channel::Api` with the phone marker used by `handoff_note.is_phone_conversation` → "Phone", `Channel::FacebookPage` → "Facebook", `Channel::Instagram` → "Instagram"); priority from the conversation's `priority`, capitalised.
- `customer_in_reply_to`: the first incoming message's `source_id` (same reason as in `sync.py`).
- Any Chatwoot failure degrades to a content with title `f"Escalated conversation #{conv_id}"` and an empty transcript; it never raises.

- [ ] **Step 1: Write the failing tests** for each rule above (`test_transcript_skips_private_and_activity`, `test_transcript_keeps_last_ten_oldest_first`, `test_title_is_first_incoming_single_line`, `test_vehicle_prefers_conversation_attributes`, `test_demo_prefix_stripped_from_name`, `test_channel_names`, `test_chatwoot_failure_degrades`).
- [ ] **Step 2: Run.** Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `build_content` with the rules above.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(escalation): build structured case content for escalation emails`.

---

### Task 5: Targets record and the list-based notifier core (A1c)

**Files:**
- Create: `backend/.../features/chat/escalation_targets.py`
- Modify: `backend/.../features/chat/escalation_notifier.py` (add `notify_targets`, leave `notify_escalation` untouched)
- Test: `backend/.../features/chat/test_escalation_targets.py`, `backend/.../features/chat/test_escalation_notify_targets.py`

**Interfaces:**
- Produces (`escalation_targets.py`):
  ```python
  TARGETS_ATTR = "escalation_notified_targets"   # {"dept:aftersales": "2026-12-10T01:12:00+00:00", ...}
  def target_key(kind: Literal["dept", "dealer"], slug: str) -> str          # "dept:aftersales"
  def keys_for(departments: list[str], dealers: list[str]) -> list[str]     # strips dept_/dealer_ prefixes, lowercases, dedupes, keeps order
  def parse_targets(attrs: dict | None) -> dict[str, str]                   # tolerant: non-dict, bad keys -> dropped
  def split_new(requested: list[str], notified: dict[str, str]) -> tuple[list[str], list[str]]   # (new, already)
  def display_name(key: str) -> str                                        # "dept:pre_sales" -> "Pre-sales PIC"
  ```
  `display_name`: department keys → title-cased words + " PIC" ("Aftersales PIC", "Customer Service PIC" for `cs`, "Pre-sales PIC" for `pre_sales`); dealer keys → title-cased words + " dealer" ("Petaling Jaya dealer"). Keep a small override map `{"cs": "Customer Service", "pre_sales": "Pre-sales"}`.
- Produces (notifier):
  ```python
  async def notify_targets(self, *, content: EscalationContent, departments: list[str],
                           dealers: list[str], ack_transport: str | None,
                           customer_subject: str | None,
                           audit_ctx: dict[str, Any]) -> dict[str, bool]
  ```
  Returns `{target_key: sent_ok}` for every department and dealer passed in. Sends the customer acknowledgement once when `ack_transport` is not `None` (same `email`/`conversation`/`none` meaning as `notify_escalation`). Collects attachments once. With `escalation_html_email_enabled` on, each PIC and dealer leg uses `render_internal` (subject with `[CASE-n]` always, Reply-To from the existing template when set); with it off, the legs use today's plain-text bodies built from `content.title` and the transcript lines. Each leg records its audit row with the real `ok` from `send()`.

- [ ] **Step 1: Write the failing target tests:** `test_keys_for_strips_prefixes_and_dedupes` (`["dept_Aftersales","aftersales"]`, `["dealer_petaling_jaya"]` → `["dept:aftersales","dealer:petaling_jaya"]`), `test_parse_targets_tolerates_garbage` (`None`, `"x"`, `{"bad": 1}` → `{}`), `test_split_new` (`["dept:a","dealer:b"]` with `{"dept:a": "t"}` → `(["dealer:b"], ["dept:a"])`), `test_display_names`.
- [ ] **Step 2: Write the failing notifier tests** with the fake sender and stores used in `test_escalation_notifier.py`: `test_one_email_per_department_and_dealer`, `test_ack_sent_once_only_when_transport_given`, `test_attachments_collected_once`, `test_html_used_when_flag_on` (sent mail has `html` and subject `[CASE-335] Escalation: Aftersales · Ahmad · Proton X50`), `test_plain_text_when_flag_off`, `test_failed_leg_reported_false_and_audited_failed`.
- [ ] **Step 3: Run** both files. Expected: FAIL.
- [ ] **Step 4: Implement** `escalation_targets.py` and `notify_targets`, reusing `_resolve_pic`, `_pic_recipients`, the dealer record lookup inside `_send_dealer_forward`, `_collect_attachments`, `_send_customer_ack`, `_send_chat_ack` and `_record_delivery`. Do not change `notify_escalation`.
- [ ] **Step 5: Run** both files plus `test_escalation_notifier.py`, `test_escalation_cc.py`, `test_escalation_audit.py`. Expected: PASS.
- [ ] **Step 6: Commit** `feat(escalation): notify a list of departments and dealers, tracked per target`.

---

### Task 6: The Escalate dialog API (A1, A2, MOM #23, #24)

**Files:**
- Create: `backend/.../features/chat/escalate_dialog_router.py`
- Modify: `backend/.../main.py` (mount after `authz_repo`/`authz_validator` exist, ~line 1350 next to `build_softphone_router`), `backend/.../platform/config.py` (`escalate_dialog_enabled: bool = False`), `deploy/tenants/example.env` (`ESCALATE_DIALOG_ENABLED=false`)
- Test: `backend/.../features/chat/test_escalate_dialog_router.py`

**Interfaces:**
- Consumes: `build_content` (Task 4), `notify_targets`, `TARGETS_ATTR`, `keys_for`, `parse_targets`, `split_new`, `display_name` (Task 5), `crm_case_link` (Task 2), `ack_transport` (`escalation_ack.py`), `is_phone_conversation` (`handoff_note.py:124`), `require_permission_with_identity("cases.manage", repo=repo, validator=validator, settings=settings)` (`features/authz/deps.py:226`), built inside the router exactly as `features/chat/phone/softphone_router.py:63` does.
- Produces:
  ```python
  def build_escalate_dialog_router(*, notifier: EscalationNotifier, chatwoot_request: _CWRequest,
                                   settings: Settings, pic_store: PicStore, dealer_store: DealerStore,
                                   merge_attributes: _MergeAttrs, add_label: _AddLabel,
                                   post_private_note: Callable[[str, str], Awaitable[None]],
                                   repo: AuthzRepository | None = None,
                                   validator: TokenValidator | None = None) -> APIRouter
  ```
  - `GET /escalation/dialog/{conversation_id}` → 
    ```json
    {"case_no": "335",
     "customer": {"name": "Ahmad", "vehicle": "Proton X50 · DMO 1101", "channel": "WhatsApp"},
     "departments": [{"key": "aftersales", "name": "Aftersales"}],
     "dealers": [{"key": "petaling_jaya", "name": "Petaling Jaya"}],
     "suggested_department": "aftersales",
     "customer_dealer": "petaling_jaya",
     "notified": [{"key": "dept:aftersales", "name": "Aftersales PIC", "at": "2026-12-10T01:12:00+00:00"}],
     "attachments": [{"name": "dashboard.jpg", "size": 1200000}],
     "first_escalation": true}
    ```
    `departments` = PicStore records that have a `pic_email`; `dealers` = DealerStore records that have at least one email, sorted by name, `customer_dealer` first; `suggested_department` from the conversation attribute `suggested_department` (Task 7) when that key is in `departments`; `customer_dealer` from `caller_dealer`; `first_escalation` = no targets and no `escalation_notified_at`.
  - `POST /escalation/dialog/{conversation_id}` with
    ```python
    class EscalateIn(BaseModel):
        departments: list[str] = Field(default_factory=list, max_length=10)
        dealers: list[str] = Field(default_factory=list, max_length=10)
        message: str = Field(default="", max_length=2000)
        attach_files: bool = True
        notify_customer: bool = True
    ```
    → `{"sent": [{"key", "name", "ok"}], "already": [{"key", "name", "at"}]}`.
  - Both return 404 when `escalate_dialog_enabled` is off (a `_check_enabled` dependency, as in `softphone_router.py:67`), and 401/403 from the permission dependency.

POST sequence (the order is the point; each numbered step has a test):
1. Validate every department and dealer against the stores; unknown → 422 naming it.
2. Take a per-conversation `asyncio.Lock` (dict of locks in the router closure) for the rest. One lock per process is enough because the backend runs a single uvicorn worker (`backend/apps/backend/Dockerfile:35`, no `--workers`); say so in the module docstring so a future multi-worker change knows to revisit it.
3. Read the conversation; `notified = parse_targets(attrs[TARGETS_ATTR])`; `new, already = split_new(keys_for(...), notified)`. No new → return `sent: []`.
4. Agent name: `GET /agents` through `chatwoot_request`, matched on the identity's user id; fallback `None` (the email then says "Proton Customer Care").
5. `content = await build_content(..., agent_message=message.strip() or None)`.
6. `ack = ack_transport(channel_type)` only when `notify_customer` and `first_escalation`; phone conversations (`is_phone_conversation`) → `"none"`; otherwise `None`.
7. `results = await notifier.notify_targets(...)` with `attach_files` honoured (pass a zero budget when false).
8. Write `TARGETS_ATTR` = notified plus `{key: now}` for every `ok` result, and `escalation_notified_at` if absent, via `merge_attributes`. Failed legs are not written.
9. Add labels `dept_<slug>` / `dealer_<slug>` for every ok key, and `escalate` if absent, via `add_label`.
10. Post one private note: "Escalation email sent for case #335 to Aftersales PIC and Petaling Jaya dealer. Message: "…". Photo attached." (or "Not sent to: …" for failed legs).
11. Return.

- [ ] **Step 1: Write the failing tests** (TestClient, fake Chatwoot request recording calls in order, fake notifier recording `notify_targets` calls, identity dependency overridden):
  `test_state_lists_departments_with_pic_and_dealers_with_email`, `test_state_marks_suggested_department_and_customer_dealer`, `test_state_reports_notified_targets`, `test_escalate_sends_only_new_targets`, `test_second_escalate_with_same_targets_sends_nothing`, `test_targets_written_before_labels` (merge call index < first add_label index), `test_failed_leg_is_not_recorded_as_notified`, `test_ack_transport_follows_channel_on_first_escalation_only` (WhatsApp first → `"conversation"`, second → `None`, phone → `"none"`, email → `"email"`), `test_private_note_summarises_round`, `test_unknown_department_is_422`, `test_message_over_2000_chars_is_422`, `test_concurrent_escalations_send_once` (two `asyncio.gather`ed POSTs → each key sent once), `test_requires_cases_manage` (fake repo/validator as in `phone/test_softphone_router.py`; an agent without `cases.manage` → 403), `test_404_when_flag_off`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** the router; wire it in `main.py` with `post_private_note=lambda cid, text: chatwoot_client.append_conversation_comment(cid, text)`, `repo=authz_repo`, `validator=authz_validator` (the same objects `build_softphone_router` gets at main.py:1350).
- [ ] **Step 4: Run** the file plus `test_escalation_router.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(escalation): Escalate dialog API that emails only people not yet notified`.

---

### Task 7: Remember which department the AI suggested

**Files:**
- Modify: `agent/app/services/dept_suggestion.py:165-176`
- Test: `agent/tests/test_dept_suggestion.py` (extend the existing file; create it if the suggestion tests live elsewhere, matching `grep -l maybe_suggest_department agent/tests`)

**Interfaces:**
- Produces: conversation custom attribute `suggested_department` = the department key (e.g. `"aftersales"`), written in the same `set_custom_attributes` call as `dept_suggested_at`.

- [ ] **Step 1: Write the failing test** `test_suggestion_stores_department_key` (the recorded `set_custom_attributes` payload has both `dept_suggested_at` and `suggested_department == "aftersales"`).
- [ ] **Step 2: Run** `cd agent && pytest tests/test_dept_suggestion.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** by adding the key to the existing write.
- [ ] **Step 4: Run** the file and `tests/test_sync_escalation.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(agent): store the AI-suggested department on the conversation`.

---

### Task 8: Labels added by hand email only the new person (A1c for the right-click path)

This task can slip past Monday: the dialog does not depend on it (the dialog stamps `escalation_notified_at`, so today's agent already skips the label echo).

**Files:**
- Modify: `agent/app/services/sync.py:255-330` (`maybe_escalate` guard), `agent/app/clients/proton.py:588` (`notify_email_escalation` gains `departments: list[str] | None = None, dealers: list[str] | None = None`)
- Modify: `backend/.../features/chat/escalation_router.py:68-95,325-345` (`_NotifyIn` gains the same two lists; when they are present and `escalate_dialog_enabled` is on, `_do_notify` builds content with `build_content`, splits against `TARGETS_ATTR`, calls `notify_targets` for the new ones, writes the targets; otherwise today's path)
- Test: `agent/tests/test_sync_escalation.py`, `backend/.../features/chat/test_escalation_router.py`

**Interfaces:**
- Consumes: Task 5 helpers (backend). The agent keeps its own 10-line `_label_target_keys(labels) -> list[str]` and reads `escalation_notified_targets` from the payload's `custom_attributes`.

Agent guard, new rule:
- Targets attribute present: call the backend only if some `dept_`/`dealer_` label key is missing from it; send all current label departments and dealers as lists.
- Targets attribute absent and `escalation_notified_at` set: skip, as today (escalations from before this change).
- Neither: today's first-escalation call, now also sending the lists.

- [ ] **Step 1: Write the failing agent tests:** `test_new_dealer_label_after_escalation_calls_backend_with_lists`, `test_label_echo_after_dialog_sends_nothing` (payload targets cover every label → no backend call), `test_legacy_stamp_without_targets_still_skips`.
- [ ] **Step 2: Write the failing backend tests:** `test_notify_with_lists_sends_only_new_targets`, `test_notify_with_lists_ignored_when_flag_off` (falls back to today's single-target path), `test_notify_without_lists_unchanged`.
- [ ] **Step 3: Run** both. Expected: FAIL.
- [ ] **Step 4: Implement** as described. Keep the 30-minute idempotency key, adding the sorted target lists to it.
- [ ] **Step 5: Run** `agent: pytest tests/test_sync_escalation.py tests/test_sync_escalation_channels.py -q` and `backend: pytest src/chatbot/features/chat/test_escalation_router*.py -q`. Expected: PASS.
- [ ] **Step 6: Commit** `feat(escalation): a department or dealer label added later emails only that person`.

---

### Task 9: Escalate button and dialog (fork patch 0110)

**Files:**
- Create: `deploy/chatwoot-fork/patches/0110-escalate-dialog.patch`, touching:
  - `app/javascript/dashboard/api/protonEscalation.js` (new)
  - `app/javascript/dashboard/components-next/escalation/ProtonEscalateButton.vue` (new)
  - `app/javascript/dashboard/components-next/escalation/ProtonEscalateDialog.vue` (new)
  - `app/javascript/dashboard/components/widgets/conversation/ConversationHeader.vue` (upstream file; no earlier patch touches it)
- Test: `deploy/chatwoot-fork/tests/test_escalate_dialog_patch.py`

**Interfaces:**
- Consumes: Task 6 endpoints, `adminRequest` from `dashboard/api/protonAdmin.js` (sends `x-api-key` and the Chatwoot session headers).
- Produces: `fetchEscalationDialog(conversationId)` → the GET body; `submitEscalation(conversationId, { departments, dealers, message, attachFiles, notifyCustomer })` → the POST body (maps camelCase to the snake_case fields).

Behaviour (from canvas boards A1 and A2):
- `ProtonEscalateButton` sits in `header-actions-wrap` just before `<MoreActions`. On mount it calls `fetchEscalationDialog`; on any error (404 = flag off, 403 = no permission) it renders nothing, so the backend flag is the one switch. Label "Escalate", or "Escalated" when `notified` is non-empty; orange outline style; icon `i-lucide-arrow-up-right`.
- `ProtonEscalateDialog` (uses the fork's existing `Dialog` from `components-next/dialog`):
  - Title "Escalate case #335", or "Add people to case #335" when `notified` is non-empty; subtitle customer · vehicle · channel.
  - Department chips (toggle, `aria-pressed`); the suggested one carries an "AI suggests" badge on the first escalation; notified ones are locked with "notified".
  - Dealer search: an input filtering by name (case-insensitive substring), list of checkable rows, `customer_dealer` first with "Customer's dealer"; notified rows locked with "Notified HH:MM"; "No dealer matches “…”." when empty.
  - "Message to the dealer and PIC" textarea, `maxlength="2000"`.
  - "Attach the customer's photo (name, size)" checkbox, shown when `attachments` is non-empty, ticked on the first escalation.
  - Summary box: "Already notified, won't be emailed again" list; "Will be emailed now" list; "<name> also gets a short update that the case was escalated." on the first escalation of a non-phone case.
  - Footer: Cancel; primary button "Escalate" (first) or "Send to N new", disabled when N is 0 or a request is in flight.
  - On success: `useAlert` "Escalation sent to …", close, refresh the button state. On a failed leg: keep the dialog open and show "Not sent to: …. Try again." 
- Strings live in the component (the fork's other Proton components do the same); no i18n file changes.

- [ ] **Step 1: Write the failing patch tests** (read the patch text): the four paths appear in `diff --git` lines; `protonEscalation.js` exports `fetchEscalationDialog` and `submitEscalation` and calls `/escalation/dialog/`; `ConversationHeader.vue` hunk adds `<ProtonEscalateButton` immediately before `<MoreActions`; the dialog contains `aria-pressed`, `maxlength="2000"`, `Send to`, `Already notified, won't be emailed again`, and no `v-html`.
- [ ] **Step 2: Run** `python3 -m pytest tests/test_escalate_dialog_patch.py -q`. Expected: FAIL (no patch).
- [ ] **Step 3: Write the patch.** Build `ConversationHeader.vue`'s hunk against the pristine upstream copy in `/Users/yudaadipratama/Archive/chatwoot-fork-work/chatwoot` (v4.15.1; verify with `git log -1 -- <file>` that no fork commit touched it), and the three new files as `new file mode` hunks. Check it applies: `cd <fork-work> && git apply --check <patch>`.
- [ ] **Step 4: Run** the fork suite and `sh tests/simulate_patch_chain.sh protonEscalation.js` and `sh tests/simulate_patch_chain.sh ProtonEscalateDialog.vue`. Expected: PASS / ok.
- [ ] **Step 5: Commit** `feat(fork): Escalate button and dialog in the conversation header (patch 0110)`.

---

### Task 10: Remove the WhatsApp field from SLA Policies (A7, MOM #14)

**Files:**
- Create: `deploy/chatwoot-fork/patches/0111-sla-policy-drop-whatsapp.patch` (edits `ProtonSlaPoliciesPage.vue`, created by 0025, context after 0047)
- Test: `deploy/chatwoot-fork/tests/test_sla_policy_whatsapp_removed.py`

The backend field `pic_whatsapp` stays (nothing reads it, per `sla.py:249-255`), so old rows still load.

- [ ] **Step 1: Write the failing test:** after applying the chain for `ProtonSlaPoliciesPage.vue` in a temp repo (reuse the approach in `simulate_patch_chain.sh`), the file contains no `PIC WhatsApp number` label and no `v-model` bound to `pic_whatsapp`, and still contains the PIC email field.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Write the patch** removing the input block (patch 0025 lines 311-318) against the post-0047 file. Leave the form default (`pic_whatsapp: ''`) so saving keeps sending the field.
- [ ] **Step 4: Run** the test and `sh tests/simulate_patch_chain.sh ProtonSlaPoliciesPage.vue`. Expected: PASS / ok.
- [ ] **Step 5: Commit** `feat(fork): drop the unused WhatsApp field from SLA Policies (patch 0111)`.

---

### Task 11: Deploy to proton and rehearse for Monday

**Files:**
- Create: `scripts/ops/proton_deploy_escalate_dialog.sh` (wraps `proton_deploy_backend_patch.sh` with `NAME=escalate-dialog`; `--dry-run`, `--apply`, `--rollback`), `scripts/ops/patches/backend-escalate-dialog.patch` (the backend diff of Tasks 1 to 8, hunks only, per the VM-source-lags rule)
- Create: `e2e/specs/escalate-dialog.spec.ts`

- [ ] **Step 1: Pre-flight on the VM (read-only):** confirm `CRM_PUBLIC_URL` is set in `tenants/proton.env` (it is listed as pending); confirm what `SMTP_FROM` is and whether `ESCALATION_REPLY_TO_TEMPLATE` is set. Report both to Yuda; the reply-to address is a Phase 2 prerequisite, not a Monday blocker.
- [ ] **Step 2: Backend patch:** `--dry-run`, then `--apply`; check the backend container is healthy and `GET /escalation/dialog/335` returns 404 (flag still off).
- [ ] **Step 3: Hand Yuda the env lines** for `tenants/proton.env`: `ESCALATE_DIALOG_ENABLED=true`, `ESCALATION_HTML_EMAIL_ENABLED=true`, and `CRM_PUBLIC_URL=<proton public URL>` if missing; then `--recreate` the backend (plain `compose up` restarts the wrong image, per the 10 Dec note).
- [ ] **Step 4: Chatwoot image:** Cloud Build with patches 0110 + 0111 → tag `proton-rc29`; pull and `up -d --force-recreate chatwoot-rails chatwoot-sidekiq`. Rollback = previous tag `rc28`.
- [ ] **Step 5: E2E spec** `escalate-dialog.spec.ts` (non-staff test login, never the four Proton staff accounts): open a test conversation, open the dialog, pick `dealer_testing` and one department, type a message, send; assert the success alert, the private note text and the "Escalated" button; reopen and assert both appear under "Already notified" and the primary button is disabled. Run `cd e2e && npm run e2e -- specs/escalate-dialog.spec.ts`.
- [ ] **Step 6: Rehearsal on case Ahmad (or a fresh test case):** escalate to Aftersales + `dealer_testing` with a photo; check the received email (HTML, `[CASE-n]`, link opens the case, photo attached, message box); add a second department and check only that PIC gets mail.
- [ ] **Step 7: Record** the deploy, flags and rollback paths in memory and in the tracker sheet's Fix plan tab (via Chrome, per the tracker rule).
