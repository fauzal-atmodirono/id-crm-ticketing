"""Private notes that transcribe voice notes and read photos, videos and PDFs.

Media already reaches the AI, but the human agent still had to play every voice
note and open every video. On an incoming WhatsApp message with attachments this
posts one **private note** per attachment, written from the backend's
`POST /assist/describe-media` (the backend downloads the attachments itself from
the Chatwoot API; only ids cross this boundary).

NEVER POST TWICE. The `media-note:<message_id>` key is claimed in
`processed_deliveries` BEFORE the backend is called. If the backend then fails,
nothing is posted and the key stays claimed: a lost note is acceptable, a
duplicate note is not (a Gemini call per attachment is also not free to repeat).
This is deliberately the opposite of `release_claim`'s usage elsewhere.

Model output is untrusted text. Notes are plain private-note text only, each
field trimmed, markdown link/image syntax neutralised (so model text cannot
plant a clickable link), and model text is never put in a URL or a log. Logs carry ids,
kind and error type only.

Runs as a FastAPI background task: it never raises, and it is a separate task
from the bot's so it cannot delay the bot reply. Flag-gated
(`media_agent_notes_enabled`, default off).
"""

from __future__ import annotations

import logging
import re

from app.clients.deps import get_chatwoot_client, get_proton_config_client
from app.config import get_settings
from app.services.dedupe import claim_delivery

logger = logging.getLogger(__name__)

_MAX_TRANSCRIPT = 1000
_MAX_SHORT = 300
_MAX_FOLLOW_UPS = 3

# Twilio-WhatsApp is modelled as Channel::TwilioSms with medium=whatsapp; some
# tenants use Channel::Whatsapp (same set as the orchestrator's formatter).
_WHATSAPP_CHANNELS = {"Channel::TwilioSms", "Channel::Whatsapp"}

_LANGUAGES = {
    "ms": "Bahasa Melayu",
    "id": "Bahasa Indonesia",
    "en": "English",
    "zh": "Chinese",
    "ta": "Tamil",
}

_ICONS = {
    "voice_note": "\U0001f399",
    "photo": "\U0001f4f7",
    "video": "\U0001f3a5",
    "document": "\U0001f4c4",
}
_LABELS = {
    "voice_note": "Voice note",
    "photo": "Photo",
    "video": "Video",
    "document": "Document",
}


# Final review M5: an inline markdown link or image (`[text](url)`,
# `![alt](url)`) keeps only its text. Innermost first, repeated, so nested
# brackets unwrap too; any `](` left over is broken with a space so no inline
# link or image can form from model text.
_MD_INLINE_LINK = re.compile(r"!?\[([^\[\]]*)\]\([^()]*\)")


def _neutralise_links(text: str) -> str:
    previous = None
    while previous != text:
        previous, text = text, _MD_INLINE_LINK.sub(r"\1", text)
    return text.replace("](", "] (")


def _clip(value: object, limit: int) -> str:
    """Whitespace-collapsed, link-neutralised, trimmed model text."""
    return _neutralise_links(" ".join(str(value or "").split()))[:limit]


def _is_whatsapp(inbox: dict | None) -> bool:
    inbox = inbox or {}
    channel = inbox.get("channel_type")
    if channel not in _WHATSAPP_CHANNELS:
        return False
    if channel == "Channel::TwilioSms":
        return str(inbox.get("medium") or "whatsapp").lower() == "whatsapp"
    return True


def format_note(note: dict) -> str | None:
    """Plain private-note text for one backend note, or None to post nothing."""
    kind = note.get("kind")
    if kind not in _LABELS:
        return None
    label = _LABELS[kind]
    icon = _ICONS[kind]

    skipped = note.get("skipped")
    if skipped == "too_large":
        return f"{icon} {label} is too large to read automatically. Please open it."
    if skipped:
        return None

    language_code = _clip(note.get("language"), 16).lower()
    language = _LANGUAGES.get(language_code[:2], language_code)
    transcript = _clip(note.get("transcript"), _MAX_TRANSCRIPT)
    english = _clip(note.get("english"), _MAX_TRANSCRIPT)
    summary = _clip(note.get("summary"), _MAX_SHORT)
    issue = _clip(note.get("likely_issue"), _MAX_SHORT)
    questions = [
        q
        for q in (
            _clip(q, _MAX_SHORT)
            for q in (note.get("follow_ups") or [])[:_MAX_FOLLOW_UPS]
        )
        if q
    ]

    if kind == "voice_note":
        if not transcript:
            return None
        text = f"{icon} {label}" + (f" ({language})" if language else "") + f": '{transcript}'"
        if english:
            text += f" / In English: '{english}'"
        return text

    parts = [f"{icon} {label}:"]
    if summary:
        parts.append(summary)
    if issue:
        parts.append(f"Likely issue: {issue}")
    if questions:
        parts.append("Ask: " + " / ".join(questions))
    if kind == "video" and transcript:
        spoken = f"Says{f' ({language})' if language else ''}: '{transcript}'"
        if english:
            spoken += f" / In English: '{english}'"
        parts.append(spoken)
    if len(parts) == 1:
        return None
    return " ".join(parts)


async def maybe_post_media_notes(payload: dict) -> None:
    """Handle a Chatwoot `message_created` event: on an incoming, non-private
    message with attachments on a WhatsApp inbox, post a private note per
    attachment. Every failure is logged (ids/kinds/error type only) and
    swallowed -- see module docstring.
    """
    settings = get_settings()
    if not settings.media_agent_notes_enabled:
        return
    if payload.get("message_type") != "incoming" or payload.get("private"):
        return
    if not payload.get("attachments"):
        return

    message_id = payload.get("id")
    conversation_id = (payload.get("conversation") or {}).get("id")
    inbox_id = (payload.get("inbox") or {}).get("id")
    if message_id is None or conversation_id is None or inbox_id is None:
        return

    try:
        proton = get_proton_config_client()
        if proton is None:
            return
        chatwoot = get_chatwoot_client()
        if not _is_whatsapp(await chatwoot.get_inbox(inbox_id)):
            return

        # Claim BEFORE calling the backend; never released (module docstring).
        if not await claim_delivery(f"media-note:{message_id}", "media-note"):
            return

        notes = await proton.describe_media(conversation_id, message_id)
        if not notes:
            return
        for note in notes:
            text = format_note(note)
            if text is None:
                continue
            try:
                await chatwoot.create_message(conversation_id, text, private=True)
            except Exception as exc:
                logger.warning(
                    "media_notes: note post failed conversation=%s message=%s kind=%s error=%s",
                    conversation_id,
                    message_id,
                    note.get("kind"),
                    type(exc).__name__,
                )
    except Exception as exc:
        logger.warning(
            "media_notes: failed conversation=%s message=%s error=%s",
            conversation_id,
            message_id,
            type(exc).__name__,
        )
