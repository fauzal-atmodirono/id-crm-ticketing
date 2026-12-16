"""Client for the proton-conversational-ai backend's configuration endpoints.

Provides per-inbox agent mode and tenant-level debounce settings fetched from:
  GET {base_url}/kb/inboxes   → list of inbox configs (mode per inbox)
  GET {base_url}/kb/settings  → tenant-level settings (debounce_seconds etc.)

Both are cached in-process with a configurable TTL (default 60 s) to avoid
hammering the backend on every bot event. The cache key is the URL itself; the
value is (data, monotonic_fetch_time). Staleness is checked on each access.

All public methods return None on any failure (network error, non-2xx, missing
key, bad shape) — never raise. This keeps the orchestrator's fail-open pattern:
if the proton backend is unreachable, the agent falls back to global settings.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MAX_DEBOUNCE_SECONDS = 300.0


@dataclass(frozen=True)
class EscalationNotifyResult:
    """What POST /escalation/notify answered.

    ``accepted``: the backend took the request (a 2xx). ``recorded``: its
    label path also wrote this round's targets and the
    ``escalation_notified_at`` stamp itself and read them back (ruling R30),
    so the caller must not write the stamp again -- that write reads every
    custom attribute and posts them all back, outside the backend's round
    lock, and could put back a record a dialog round wrote in between. False
    whenever the backend did not say so: an older backend, the flag off,
    today's path, nothing sent, or a write it could not confirm.

    Truthy exactly when accepted, so ``if not result`` still reads as "the
    call failed"."""

    accepted: bool
    recorded: bool = False

    def __bool__(self) -> bool:
        return self.accepted

_LIFECYCLE_TIMING_KEYS = (
    "idle_warn_minutes",
    "idle_close_grace_minutes",
    "idle_close_out_of_hours_grace_minutes",
    "confirm_grace_minutes",
    # Hand-back: resolve an assigned conversation idle this long (0 = never).
    "assigned_idle_resolve_minutes",
)

_LIFECYCLE_MESSAGE_KEYS = (
    "idle_warning_message", "idle_close_message", "resolution_prompt_message",
    "assign_agent_message", "survey_ai_message", "survey_agent_message", "thanks_message",
)


class ProtonConfigClient:
    """Thin cached client for the proton-conversational-ai config API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        client: httpx.AsyncClient | None = None,
        ttl: float = 60.0,
        timeout: float = 10.0,
        slow_timeout: float = 60.0,
        assist_timeout: float = 30.0,
    ) -> None:
        self._ttl = ttl
        # Defaults equal the old hardcoded values (10 s config calls, 60 s
        # /chat/turn); tenants tune them via PROTON_BACKEND_*_TIMEOUT_SECONDS.
        self._slow_timeout = slow_timeout
        self._assist_timeout = assist_timeout
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            headers={"x-api-key": api_key},
            timeout=timeout,
        )
        # Cache entries: path → (data, fetch_monotonic_time)
        self._cache: dict[str, tuple[Any, float]] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _fetch_cached(self, path: str) -> Any | None:
        """Return cached JSON for *path*, fetching from backend when stale."""
        entry = self._cache.get(path)
        if entry is not None:
            data, fetched_at = entry
            if time.monotonic() - fetched_at < self._ttl:
                return data

        try:
            response = await self._client.get(path)
            response.raise_for_status()
            data = response.json()
        except Exception:
            logger.debug("proton_config: failed to fetch %s", path, exc_info=True)
            return None

        self._cache[path] = (data, time.monotonic())
        return data

    async def effective_inbox_mode(self, inbox_id: int) -> str | None:
        """Return the mode string for *inbox_id* from /kb/inboxes, or None.

        None means the backend is unconfigured, unreachable, or has no row for
        this inbox — caller should fall back to the global agent_mode setting.
        """
        try:
            data = await self._fetch_cached("/kb/inboxes")
            if not isinstance(data, dict):
                return None
            inboxes = data.get("inboxes")
            if not isinstance(inboxes, list):
                return None
            for row in inboxes:
                if isinstance(row, dict) and row.get("inbox_id") == inbox_id:
                    mode = row.get("mode")
                    return str(mode).strip().lower() if mode is not None else None
            return None
        except Exception:
            logger.debug(
                "proton_config: error resolving inbox mode for inbox %s", inbox_id, exc_info=True
            )
            return None

    async def effective_debounce_seconds(self) -> float | None:
        """Return the tenant debounce_seconds from /kb/settings, or None.

        None means the backend is unreachable or the value is missing/invalid
        — caller should fall back to the module-level DEBOUNCE_SECONDS constant.
        """
        try:
            data = await self._fetch_cached("/kb/settings")
            if not isinstance(data, dict):
                return None
            settings = data.get("settings")
            if not isinstance(settings, dict):
                return None
            debounce = settings.get("debounce_seconds")
            if not isinstance(debounce, dict):
                return None
            value = debounce.get("value")
            if value is None:
                return None
            parsed = float(value)
            if not (0 <= parsed <= MAX_DEBOUNCE_SECONDS):
                return None
            return parsed
        except Exception:
            logger.debug("proton_config: error resolving debounce_seconds", exc_info=True)
            return None

    async def get_email_autoack_template(self) -> str | None:
        """Operator-configured email auto-ack body from /kb/settings, or None.

        None means unset/blank, missing, or the backend is unreachable —
        caller (lifecycle.py) should fall back to Settings.email_autoack_template
        (the env-configured default). Shares the same cached /kb/settings fetch
        as effective_debounce_seconds, so no extra HTTP round-trip.
        """
        try:
            data = await self._fetch_cached("/kb/settings")
            if not isinstance(data, dict):
                return None
            settings = data.get("settings")
            if not isinstance(settings, dict):
                return None
            entry = settings.get("email_autoack_template")
            if not isinstance(entry, dict):
                return None
            value = entry.get("value")
            if isinstance(value, str) and value.strip():
                return value
            return None
        except Exception:
            logger.debug("proton_config: error resolving email_autoack_template", exc_info=True)
            return None

    async def _resolve_assistant(self, inbox_id: int | None) -> dict | None:
        """Resolve inbox_id → assistant dict (cached), or None on any failure.

        Fetches /kb/inboxes (cached), finds the row for inbox_id, then fetches
        /kb/assistants/{assistant_id} (cached). Returns the full assistant dict
        or None — never raises.  Both callers (get_assistant_messages and
        get_assistant_persona) share this so the HTTP fetch is cached once.
        """
        try:
            data = await self._fetch_cached("/kb/inboxes")
            if not isinstance(data, dict):
                return None
            inboxes = data.get("inboxes")
            if not isinstance(inboxes, list):
                return None
            assistant_id: str | None = None
            for row in inboxes:
                if isinstance(row, dict) and row.get("inbox_id") == inbox_id:
                    raw = row.get("assistant_id")
                    assistant_id = str(raw) if raw is not None else None
                    break
            if assistant_id is None:
                return None

            assistant_data = await self._fetch_cached(f"/kb/assistants/{assistant_id}")
            if not isinstance(assistant_data, dict):
                return None
            return assistant_data
        except Exception:
            logger.debug(
                "proton_config: error resolving assistant for inbox %s",
                inbox_id,
                exc_info=True,
            )
            return None

    async def get_assistant_messages(self, inbox_id: int) -> dict | None:
        """Return the assistant persona messages for *inbox_id*, or None.

        Steps:
          1. Use the cached /kb/inboxes response to find the row for inbox_id
             and its assistant_id. If no matching row → None.
          2. Fetch GET /kb/assistants/{assistant_id} (cached per assistant_id
             with the same TTL) and extract persona message fields from the
             nested ``config`` dict.

        Returns a dict with keys ``welcome``, ``handoff``, ``resolution``,
        ``idle_warning``, ``idle_close``, ``resolution_prompt``, ``survey_ai``,
        ``survey_agent``, ``thanks``, and ``assign_agent`` (all strings, empty
        string when the field is absent). Returns None on ANY exception,
        non-2xx response, or missing data — never raises.

        Note: ``welcome`` overrides ``DISCLAIMER_DEFAULT`` at conversation
        creation (see lifecycle.py's ``_welcome_text``) — not a separate
        greeting from the AI disclaimer.
        """
        try:
            assistant = await self._resolve_assistant(inbox_id)
            if assistant is None:
                return None
            config = assistant.get("config")
            if not isinstance(config, dict):
                return None

            return {
                "welcome": config.get("welcome_message", "") or "",
                "handoff": config.get("handoff_message", "") or "",
                "resolution": config.get("resolution_message", "") or "",
                "idle_warning": config.get("idle_warning_message", "") or "",
                "idle_close": config.get("idle_close_message", "") or "",
                "resolution_prompt": config.get("resolution_prompt_message", "") or "",
                "survey_ai": config.get("survey_ai_message", "") or "",
                "survey_agent": config.get("survey_agent_message", "") or "",
                "thanks": config.get("thanks_message", "") or "",
                "assign_agent": config.get("assign_agent_message", "") or "",
            }
        except Exception:
            logger.debug(
                "proton_config: error fetching assistant messages for inbox %s",
                inbox_id,
                exc_info=True,
            )
            return None

    async def get_assistant_persona(self, inbox_id: int | None) -> dict | None:
        """Persona fields for shaping the agent-bot decision prompt. Fail-open None.

        Returns a dict with keys ``instructions`` (str), ``guardrails``
        (list[str]), and ``language`` (str) from the resolved assistant config.
        Returns None on ANY exception, non-2xx response, or missing data —
        never raises.  Shares the same cached assistant fetch as
        get_assistant_messages so the two calls together produce only one HTTP
        round-trip per TTL window.
        """
        try:
            assistant = await self._resolve_assistant(inbox_id)
            if assistant is None:
                return None
            config = assistant.get("config", {}) or {}
            return {
                "instructions": config.get("instructions", "") or "",
                "guardrails": list(config.get("guardrails", []) or []),
                "language": config.get("language", "") or "",
            }
        except Exception:
            logger.debug(
                "proton_config: error fetching assistant persona for inbox %s",
                inbox_id,
                exc_info=True,
            )
            return None

    async def get_assistant_lifecycle_timing(
        self, inbox_id: int
    ) -> dict[str, Any] | None:
        """Per-inbox lifecycle timing overrides, or None. Fail-open.

        Reads the timing keys from the row for *inbox_id* in the cached
        GET /kb/inboxes response (shares the same fetch/TTL as the mode + message
        resolvers, so no extra HTTP round-trip). Each value is an int when set,
        else None (inherit the agent's env default). Returns None when no row
        matches or on any error — never raises.
        """
        try:
            data = await self._fetch_cached("/kb/inboxes")
            if not isinstance(data, dict):
                return None
            inboxes = data.get("inboxes")
            if not isinstance(inboxes, list):
                return None
            row = next(
                (r for r in inboxes if isinstance(r, dict) and r.get("inbox_id") == inbox_id),
                None,
            )
            if row is None:
                return None
            result: dict[str, Any] = {}
            for key in _LIFECYCLE_TIMING_KEYS:
                v = row.get(key)
                result[key] = v if isinstance(v, int) and not isinstance(v, bool) else None
            for mk in _LIFECYCLE_MESSAGE_KEYS:
                mv = row.get(mk)
                result[mk] = mv if isinstance(mv, str) else None
            en = row.get("inactivity_enabled")
            result["inactivity_enabled"] = en if isinstance(en, bool) else None
            return result
        except Exception:
            logger.debug(
                "proton_config: error fetching lifecycle timing for inbox %s",
                inbox_id,
                exc_info=True,
            )
            return None

    async def copilot_answer(
        self, conversation_id: str, thread: list[dict], inbox_id: int | None
    ) -> str | None:
        """KB-grounded answer from the backend copilot (POST /assist/copilot).

        Not cached (per-turn). Fail-open: returns None on any error, non-2xx,
        or empty answer, so the caller can fall back to the local draft."""
        try:
            response = await self._client.post(
                "/assist/copilot",
                json={
                    "conversation_id": conversation_id,
                    "thread": thread,
                    "inbox_id": inbox_id,
                    "assistant_id": None,
                },
            )
            response.raise_for_status()
            data = response.json()
        except Exception:
            logger.debug("proton_config: copilot_answer failed", exc_info=True)
            return None
        if not isinstance(data, dict):
            return None
        answer = data.get("answer")
        if isinstance(answer, str) and answer.strip():
            return answer
        return None

    async def has_pending_kb_documents(self) -> bool:
        """True if GET /kb/knowledge lists at least one document with
        status == "pending". Fail-open: any error, non-2xx, or bad shape
        (already handled inside _fetch_cached) returns False, so the caller
        just falls back to today's behavior instead of blocking on this."""
        data = await self._fetch_cached("/kb/knowledge")
        if not isinstance(data, dict):
            return False
        documents = data.get("documents")
        if not isinstance(documents, list):
            return False
        return any(
            isinstance(doc, dict) and doc.get("status") == "pending"
            for doc in documents
        )

    async def get_contact_context(self, phone: str) -> str:
        """The backend's chat caller-context paragraph for a phone number
        (POST /agent/contact-context), or "" on no match, any error, non-2xx
        or a malformed body -- never raises. Short timeout: it runs before
        the bot's turn. Not cached (the contact changes as the bot saves)."""
        if not phone:
            return ""
        try:
            # POST with a JSON body: the number never appears in a URL
            # (access logs, httpx's request log).
            response = await self._client.post(
                "/agent/contact-context", json={"phone": phone}, timeout=3.0
            )
            if response.status_code != 200:
                return ""
            data = response.json()
            text = data.get("instruction") if isinstance(data, dict) else None
            return text.strip() if isinstance(text, str) else ""
        except Exception:
            logger.debug("proton_config: contact context lookup failed", exc_info=True)
            return ""

    async def chat_turn(
        self,
        session_id: str,
        text: str,
        inbox_id: int | None = None,
        audio_base64: str | None = None,
        audio_mime_type: str | None = None,
        image_base64: str | None = None,
        image_mime_type: str | None = None,
        video_base64: str | None = None,
        video_mime_type: str | None = None,
    ) -> dict | None:
        """Full conversational turn via the backend ADK agent (POST /chat/turn).

        This is the same agent the Proton website uses: it answers KB/spec
        questions with tools and only signals a handoff on genuine intent.
        Returns the parsed response dict — keys ``reply`` (str|None),
        ``handoff`` (dict|None), ``products`` (list), ``forwarded_to_agent``
        (bool) — or None on any error, non-2xx, or non-dict body (fail-open, so
        the caller can degrade to a Chatwoot handoff). The client's x-api-key
        header is LOAD-BEARING here: the backend refuses server-owned session
        ids (``crm-<id>`` among them) on /chat/turn without PROTON_BACKEND_KEY
        (R49), so a missing or wrong key turns every turn into a 403 and a
        fail-open handoff."""
        try:
            # /chat/turn runs the full ADK agent (KB + Gemini + tools) and
            # routinely takes 10-15s — far longer than the client's default 10s
            # (sized for the fast /kb config endpoints). Override per-request so
            # a normal slow turn isn't mistaken for a failure and fail-opened to
            # a handoff.
            payload: dict = {"session_id": session_id, "text": text}
            if inbox_id is not None:
                payload["inbox_id"] = inbox_id
            if audio_base64 is not None:
                payload["audio_base64"] = audio_base64
            if audio_mime_type is not None:
                payload["audio_mime_type"] = audio_mime_type
            if image_base64 is not None:
                payload["image_base64"] = image_base64
            if image_mime_type is not None:
                payload["image_mime_type"] = image_mime_type
            if video_base64 is not None:
                payload["video_base64"] = video_base64
            if video_mime_type is not None:
                payload["video_mime_type"] = video_mime_type
            response = await self._client.post(
                "/chat/turn",
                json=payload,
                timeout=self._slow_timeout,
            )
            response.raise_for_status()
            data = response.json()
        except Exception:
            logger.debug("proton_config: chat_turn failed", exc_info=True)
            return None
        if not isinstance(data, dict):
            return None
        return data

    async def assign_agent(self, conversation_id: int) -> None:
        """Ask the backend to assign the priority agent for this conversation
        (POST /routing/assign). Fail-open: any error is logged and swallowed so
        the handoff (already reopened) is never blocked."""
        try:
            response = await self._client.post(
                "/routing/assign", json={"conversation_id": conversation_id}
            )
            response.raise_for_status()
        except Exception:
            logger.debug("proton_config: assign_agent failed", exc_info=True)

    async def get_escalation_contacts(self) -> dict[str, str] | None:
        """Lower-cased email -> display name for every escalation contact
        (PIC, PIC CC, dealer group members).

        Deliberately NOT cached: this is a security allowlist, and an
        operator adding a dealer in the admin UI must take effect on the
        next reply, not up to a TTL later. Returns None on any failure so
        the caller can tell "unknown sender" from "could not check".
        """
        try:
            response = await self._client.get("/escalation/contacts")
            response.raise_for_status()
            data = response.json()
            contacts = (data or {}).get("contacts") if isinstance(data, dict) else None
            if not isinstance(contacts, list):
                return None
            out: dict[str, str] = {}
            for entry in contacts:
                if not isinstance(entry, dict):
                    continue
                email = str(entry.get("email") or "").strip().lower()
                if email:
                    out[email] = str(entry.get("name") or "")
            return out
        except Exception:
            logger.debug("proton_config: get_escalation_contacts failed", exc_info=True)
            return None

    async def get_escalation_contact_targets(self) -> dict[str, list[str]] | None:
        """Lower-cased email -> the escalation targets that address belongs to
        (`dealer:<slug>` / `dept:<slug>`, the key format of the
        `escalation_notified_targets` record). CRM staff map to []. An address
        the backend gave no `target`/`targets` for (an older backend) is left
        OUT, so the caller can tell "belongs to no target" ([]) from "cannot
        attribute" (absent). None on any failure; never raises.
        """
        try:
            response = await self._client.get("/escalation/contacts")
            response.raise_for_status()
            data = response.json()
            contacts = (data or {}).get("contacts") if isinstance(data, dict) else None
            if not isinstance(contacts, list):
                return None
            out: dict[str, list[str]] = {}
            for entry in contacts:
                if not isinstance(entry, dict):
                    continue
                email = str(entry.get("email") or "").strip().lower()
                if not email:
                    continue
                raw = entry.get("targets")
                if not isinstance(raw, list):
                    if "target" not in entry:
                        continue  # an older backend: cannot attribute
                    raw = [entry.get("target")] if entry.get("target") else []
                out[email] = [str(t).strip().lower() for t in raw if t]
            return out
        except Exception:
            logger.debug("proton_config: get_escalation_contact_targets failed", exc_info=True)
            return None

    async def forward_reply(
        self,
        conversation_id: int,
        *,
        message_id: int,
        sender: str,
        to: list[str],
        cc: list[str],
        subject: str,
        text: str,
    ) -> dict | None:
        """Ask the backend to forward a reply to the people it left out
        (POST /escalation/forward-reply/{id}). The backend decides who; this
        only reports the reply. None on any failure -- never raises."""
        try:
            response = await self._client.post(
                f"/escalation/forward-reply/{conversation_id}",
                json={
                    "message_id": message_id,
                    "sender": sender,
                    "to": to,
                    "cc": cc,
                    "subject": subject,
                    "text": text,
                },
                timeout=self._slow_timeout,
            )
            response.raise_for_status()
            data = response.json()
        except Exception:
            logger.debug("proton_config: forward_reply failed", exc_info=True)
            return None
        return data if isinstance(data, dict) else None

    async def get_escalation_departments(self) -> list[str] | None:
        """Department keys that currently have a PIC configured (GET
        /escalation/departments), for the AI-suggested-department
        classifier's candidate list (`services.dept_suggestion`).

        Deliberately NOT cached, mirroring `get_escalation_contacts`: an
        operator editing PIC routing should be reflected on the very next
        inbound message, not up to a TTL later. Returns None on any failure,
        non-2xx, or bad shape -- never raises -- so the caller can fail-open
        and post no suggestion.
        """
        try:
            response = await self._client.get("/escalation/departments")
            response.raise_for_status()
            data = response.json()
            departments = (data or {}).get("departments") if isinstance(data, dict) else None
            if not isinstance(departments, list):
                return None
            return [str(d) for d in departments if d]
        except Exception:
            logger.debug("proton_config: get_escalation_departments failed", exc_info=True)
            return None

    async def suggest_reply(
        self, conversation_id: str, messages: list[str]
    ) -> str | None:
        """KB-grounded customer-facing draft (POST /assist/suggest). None on
        any failure -- the reply note is posted regardless; only the draft
        is lost."""
        try:
            response = await self._client.post(
                "/assist/suggest",
                json={"conversation_id": conversation_id, "messages": messages},
                # KB retrieval + Gemini: 10.5 s under load was dropped by the
                # default 10 s, losing the escalation-reply AI draft.
                timeout=self._assist_timeout,
            )
            response.raise_for_status()
            draft = (response.json() or {}).get("draft")
        except Exception:
            logger.debug("proton_config: suggest_reply failed", exc_info=True)
            return None
        text = str(draft or "").strip()
        return text or None

    async def describe_media(
        self, conversation_id: int | str, message_id: int | str
    ) -> list[dict] | None:
        """Notes for one message's attachments (POST /assist/describe-media).

        The backend fetches the attachments itself from the Chatwoot API; only
        ids are sent. None on any failure (including a 404 when the backend
        flag is off) -- the caller posts nothing. Never logs the response.
        """
        try:
            response = await self._client.post(
                "/assist/describe-media",
                json={
                    "conversation_id": str(conversation_id),
                    "message_id": str(message_id),
                },
                # Downloads + a Gemini call per attachment (video is slow).
                timeout=self._slow_timeout,
            )
            response.raise_for_status()
            notes = response.json()
        except Exception as exc:
            logger.debug("proton_config: describe_media failed: %s", type(exc).__name__)
            return None
        if not isinstance(notes, list):
            return None
        return [n for n in notes if isinstance(n, dict)]

    async def record_acknowledgement(
        self, conversation_id: int | str, actor: str, remark: str = ""
    ) -> bool:
        """Record that the customer has been acknowledged on this case
        (POST /escalation/acknowledge).

        Fire-and-forget by design: the acknowledgement is an SLA-reporting
        signal, not part of linking the reply. A backend that is down must
        cost the operator a metric, never the note that tells them a dealer
        replied. Returns True only when the backend accepted it, so callers
        can log the difference.
        """
        try:
            response = await self._client.post(
                "/escalation/acknowledge",
                json={
                    "conversation_id": str(conversation_id),
                    "actor": actor,
                    "remark": remark,
                },
            )
            response.raise_for_status()
        except Exception:
            logger.debug("proton_config: record_acknowledgement failed", exc_info=True)
            return False
        return True

    async def notify_email_escalation(
        self,
        conversation_id: int,
        title: str,
        body: str,
        department: str | None,
        dealer: str | None,
        channel_type: str | None = None,
        customer_subject: str | None = None,
        customer_in_reply_to: str | None = None,
        actor_name: str | None = None,
        actor_user_id: int | None = None,
        sla_status: str | None = None,
        departments: list[str] | None = None,
        dealers: list[str] | None = None,
    ) -> EscalationNotifyResult:
        """Ask the backend to send the EM-7 two-thread email escalation for a
        natively-escalated Email-channel conversation (POST
        /escalation/notify). Never raises: any error is logged and swallowed,
        matching assign_agent's pattern.

        The result is accepted (and truthy) only when the backend accepted
        the request. The caller (`sync._maybe_notify_escalation`) stamps its
        once-per-escalation guard on that answer, so a send that never
        happened does not leave a stamp behind that permanently suppresses
        the escalation -- which is why this reports success rather than
        being purely fire-and-forget. ``recorded`` (ruling R30) tells it the
        backend already wrote the stamp with the round's record, so it
        writes nothing (see ``EscalationNotifyResult``).

        ``actor_name`` / ``actor_user_id`` / ``sla_status`` (FIX-17) name who
        escalated and where the SLA stood, for the backend's audit trail. All
        optional and omitted from the request when unknown, so an older backend
        (or a caller that does not know) is unaffected; the backend derives
        them itself when absent.

        ``departments`` / ``dealers`` (Task 8) are the department and dealer
        labels to escalate to -- every one on a first escalation; on a case
        whose ``escalation_notified_targets`` record exists, only the labels
        ADDED in the triggering event that the record does not hold (ruling
        R27) -- where ``department`` / ``dealer`` carry only the first of
        each. With ESCALATE_DIALOG_ENABLED the backend emails only the ones
        not yet notified and records them; with it off the backend ignores
        them. Omitted from the request when None, so a caller that passes
        none sends today's body.
        """
        optional_fields = {
            k: v
            for k, v in (
                ("actor_name", actor_name),
                ("actor_user_id", actor_user_id),
                ("sla_status", sla_status),
                ("departments", departments),
                ("dealers", dealers),
            )
            if v is not None
        }
        try:
            response = await self._client.post(
                "/escalation/notify",
                json={
                    **optional_fields,
                    "conversation_id": str(conversation_id),
                    "title": title,
                    "body": body,
                    "department": department,
                    "dealer": dealer,
                    # The backend resolves this to a customer-ack transport
                    # (features/chat/escalation_ack.py). Sent as the raw
                    # channel so the mapping lives in exactly one service.
                    "channel_type": channel_type,
                    # Only the customer leg uses this; the PIC and dealer legs
                    # keep `title`. See sync._maybe_notify_escalation.
                    "customer_subject": customer_subject,
                    # Threads the acknowledgement onto the customer's own
                    # mail. Customer leg only.
                    "customer_in_reply_to": customer_in_reply_to,
                },
            )
            response.raise_for_status()
        except Exception:
            logger.debug("proton_config: notify_email_escalation failed", exc_info=True)
            return EscalationNotifyResult(accepted=False)
        try:
            data = response.json()
        except ValueError:
            data = None
        # Only a literal true: anything else keeps today's stamp write.
        recorded = isinstance(data, dict) and data.get("recorded") is True
        return EscalationNotifyResult(accepted=True, recorded=recorded)
