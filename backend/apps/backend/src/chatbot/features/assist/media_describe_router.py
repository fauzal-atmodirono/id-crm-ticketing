"""POST /assist/describe-media: notes for one customer message's attachments.

The body is `{conversation_id, message_id}` and nothing else. Attachment URLs
come from the Chatwoot API response for that conversation, never from the
request: a client-supplied URL would make this an SSRF gadget (see the module
docstring of `assist_media.py`). Extra body fields are ignored.

Auth is the same shared-secret `x-api-key` check as the other /assist routes,
constant-time. The route is mounted only when
`assist_media_describe_enabled` is on (see `main._wire_media_describe`).

Never an HTTP error for a bad attachment: an oversized, unreadable or
over-the-cap attachment comes back as `{kind, skipped}`. The per-message cap
(`MAX_ATTACHMENTS_PER_MESSAGE`) bounds the Gemini calls one message can cost;
it is not a per-chat limit.
"""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import APIRouter, Header, HTTPException
from google.genai import types
from pydantic import BaseModel

from chatbot.features.assist.assist_media import fetch_attachment_outcome
from chatbot.features.assist.media_describe import (
    MediaNote,
    NoteKind,
    describe_attachment,
    kind_for_mime,
)
from chatbot.features.assist.media_registry import kind_for

if TYPE_CHECKING:
    from chatbot.features.assist.chatwoot_context import ChatwootContextClient
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_MESSAGE_TYPE_INCOMING = 0
MAX_ATTACHMENTS_PER_MESSAGE = 8

# Fallback note kind for a skipped attachment, from Chatwoot's file_type.
_KIND_BY_FILE_TYPE: dict[str, NoteKind] = {
    "audio": "voice_note",
    "image": "photo",
    "video": "video",
    "file": "document",
}


class DescribeMediaRequest(BaseModel):
    conversation_id: str
    message_id: str


def build_media_describe_router(
    settings: Settings,
    genai_client: Any,
    chatwoot_context: ChatwootContextClient | None,
    tenant_settings_store: Any | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/assist", tags=["assist"])

    def _authorize(x_api_key: str | None) -> None:
        key = settings.proton_backend_key
        if not key:
            raise HTTPException(status_code=503, detail="Assist endpoints not configured")
        if x_api_key is None or not hmac.compare_digest(x_api_key.encode(), key.encode()):
            raise HTTPException(status_code=401, detail="Unauthorized")

    async def _model() -> str:
        if tenant_settings_store is not None:
            from chatbot.features.chat.settings_facade import get_effective_value  # noqa: PLC0415

            return await get_effective_value(tenant_settings_store, settings, "assist_gemini_model")
        return settings.assist_gemini_model

    @router.post(
        "/describe-media",
        response_model=list[MediaNote],
        response_model_exclude_none=True,
    )
    async def describe_media(
        body: DescribeMediaRequest,
        x_api_key: str | None = Header(default=None),
    ) -> list[MediaNote]:
        _authorize(x_api_key)
        if chatwoot_context is None:
            return []
        try:
            messages = await chatwoot_context.get_messages(body.conversation_id)
        except Exception as exc:
            _log.warning("media_describe_context_failed", error_type=type(exc).__name__)
            return []
        message = next(
            (
                m
                for m in messages
                if str(m.get("id")) == body.message_id
                and m.get("message_type") == _MESSAGE_TYPE_INCOMING
                and not m.get("private")
            ),
            None,
        )
        if message is None:
            return []

        notes: list[MediaNote] = []
        model = await _model()
        for index, attachment in enumerate(message.get("attachments") or []):
            file_type = (attachment.get("file_type") or "").strip().lower()
            fallback_kind = _KIND_BY_FILE_TYPE.get(file_type)
            data_url = attachment.get("data_url")
            if fallback_kind is None or not kind_for(file_type).downloadable:
                continue
            if index >= MAX_ATTACHMENTS_PER_MESSAGE:
                notes.append(MediaNote(kind=fallback_kind, skipped="too_many"))
                continue
            if not data_url:
                notes.append(MediaNote(kind=fallback_kind, skipped="unreadable"))
                continue
            media, reason = await fetch_attachment_outcome(
                data_url, file_type, settings.assist_media_max_bytes
            )
            kind = kind_for_mime(media.mime) if media else fallback_kind
            if media is None or kind is None:
                notes.append(MediaNote(kind=fallback_kind, skipped=reason or "unreadable"))
                continue
            try:
                part = types.Part.from_bytes(data=media.data, mime_type=media.mime)
            except Exception:
                notes.append(MediaNote(kind=kind, skipped="unreadable"))
                continue
            notes.append(await describe_attachment(genai_client, model, part, kind))
        _log.info(
            "media_describe_done",
            conversation_id=body.conversation_id,
            message_id=body.message_id,
            kinds=[n.kind for n in notes],
        )
        return notes

    return router
