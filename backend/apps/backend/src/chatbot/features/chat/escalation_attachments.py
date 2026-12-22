"""Collect a conversation's attachments so escalation mail carries the evidence.

A complaint escalation whose photo of the damaged part stays behind in Chatwoot
forces the PIC to open the CRM to see what the customer sent. Attaching it is
the difference between an actionable email and a notification.

Everything here is best-effort by construction. The escalation is the payload;
the attachments are a courtesy. A download failure, an unreadable message list
or an oversized file produces a *skip note* that the caller appends to the mail
body, never an exception -- losing the photo is a nuisance, losing the
escalation is the defect this package exists to eliminate.

Newest-first is deliberate: when the budget cannot fit everything, the most
recent evidence is the most relevant to whatever was just escalated.
"""

from __future__ import annotations

import mimetypes
from typing import Any, Protocol
from urllib.parse import urlparse, urlunparse

import structlog

_log = structlog.get_logger(__name__)

Attachment = tuple[str, bytes, str]  # (filename, content, mimetype) -- see email_sender

# Deliberately a small allowlist, not a blocklist. Escalation mail is forwarded
# to dealers outside the company, and "everything except the extensions we
# thought of" is not a posture worth defending.
DEFAULT_ALLOWED = (
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/heic",
    "application/pdf",
    "video/mp4",
    "audio/ogg",
    "audio/mpeg",
    "audio/mp4",
)


class AttachmentFetcher(Protocol):
    """The two Chatwoot calls this module needs, named so tests can fake them
    without a transport."""

    async def list_messages(self, conv_id: str) -> list[dict[str, Any]]: ...
    async def download(self, url: str) -> bytes: ...


class ChatwootAttachmentFetcher:
    """The real fetcher: Chatwoot for the message list, plain HTTP for the file.

    ``data_url`` is an absolute URL to the stored blob, so the download is a
    bare GET and deliberately does NOT carry the Chatwoot API token -- the
    token belongs to the API host, and attachment storage may be a different
    origin entirely (GCS, S3) where sending it would leak the credential.
    """

    def __init__(
        self,
        request: Any,
        *,
        timeout: float = 15.0,
        internal_base_url: str | None = None,
    ) -> None:
        self._request = request
        self._timeout = timeout
        self._internal_base_url = (internal_base_url or "").rstrip("/")

    async def list_messages(self, conv_id: str) -> list[dict[str, Any]]:
        data = await self._request("GET", f"/conversations/{conv_id}/messages", None)
        if isinstance(data, dict):
            payload = data.get("payload")
            return list(payload) if isinstance(payload, list) else []
        return list(data) if isinstance(data, list) else []

    def _resolve_download_url(self, url: str) -> str:
        """Rewrite Chatwoot ActiveStorage redirect URLs onto the internal Docker
        host when configured, avoiding GCP external-IP hairpinning before
        following the 302 redirect to GCS signed URLs."""
        if not self._internal_base_url:
            return url
        parsed = urlparse(url)
        if not parsed.path.startswith("/rails/active_storage/"):
            return url
        base = urlparse(self._internal_base_url)
        if not base.scheme or not base.netloc:
            return url
        return urlunparse((base.scheme, base.netloc, parsed.path, parsed.params, parsed.query, ""))

    async def download(self, url: str) -> bytes:
        import httpx

        target = self._resolve_download_url(url)
        async with httpx.AsyncClient() as client:
            res = await client.get(target, timeout=self._timeout, follow_redirects=True)
            res.raise_for_status()
            return bytes(res.content)


def _rows(
    messages: list[dict[str, Any]], *, customer_only: bool = False
) -> list[tuple[int, dict[str, Any]]]:
    """Flatten messages to (created_at, attachment) pairs, newest first."""
    out: list[tuple[int, dict[str, Any]]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        if customer_only and (message.get("private") or message.get("message_type") != 0):
            continue
        try:
            stamp = int(message.get("created_at") or 0)
        except (TypeError, ValueError):
            stamp = 0
        for attachment in message.get("attachments") or []:
            if isinstance(attachment, dict):
                out.append((stamp, attachment))
    out.sort(key=lambda pair: pair[0], reverse=True)
    return out


def _mimetype(attachment: dict[str, Any], name: str = "", *, infer_from_name: bool = False) -> str:
    """The real MIME type of a Chatwoot attachment, or ``""``.

    Chatwoot puts a *category* ("image", "file") in ``file_type`` and the MIME
    type in ``content_type``. Reading ``file_type`` first skipped every real
    photo as "unsupported type image", so only a value containing ``/`` counts.
    When ``infer_from_name`` is True (used by Reply to dealer & team for
    Chatwoot payloads that omit ``content_type``), fall back to guessing from
    the filename or extension.
    """
    for key in ("content_type", "file_type"):
        value = attachment.get(key)
        if isinstance(value, str) and "/" in value:
            return value.split(";", 1)[0].strip().lower()
    if infer_from_name:
        if name:
            guessed, _ = mimetypes.guess_type(name)
            if guessed:
                return guessed.lower()
        ext = attachment.get("extension")
        if isinstance(ext, str) and ext.strip():
            guessed, _ = mimetypes.guess_type(f"file.{ext.strip().lstrip('.')}")
            if guessed:
                return guessed.lower()
    return ""


def _name(attachment: dict[str, Any], index: int) -> str:
    """Name the file as the PIC should see it.

    Chatwoot payloads carry no file name, so derive it from the blob URL's last
    path segment, then fall back to ``attachment-N.<extension>``.
    """
    raw = attachment.get("file_name") or attachment.get("filename")
    if raw:
        return str(raw)
    url = attachment.get("data_url") or attachment.get("thumb_url")
    if url:
        last = urlparse(str(url)).path.rsplit("/", 1)[-1]
        if "." in last:
            return last
    extension = attachment.get("extension")
    if extension:
        return f"attachment-{index}.{str(extension).lstrip('.')}"
    return f"attachment-{index}"


async def collect(
    fetcher: AttachmentFetcher,
    conv_id: str,
    *,
    budget_bytes: int,
    allowed: tuple[str, ...] = DEFAULT_ALLOWED,
    customer_only: bool = False,
    infer_mime_from_name: bool = False,
) -> tuple[list[Attachment], list[str]]:
    """Return ``(attachments, skip_notes)`` for a conversation.

    ``budget_bytes`` of 0 (the default when the feature is off) short-circuits
    before any HTTP call -- the caller must not pay for a fetch whose result it
    discards.

    ``skip_notes`` are human sentences meant to be appended to the mail body,
    so a PIC reading the escalation knows something exists that they did not
    receive, rather than silently not knowing.
    """
    if budget_bytes <= 0:
        return [], []

    try:
        messages = await fetcher.list_messages(conv_id)
    except Exception as exc:
        _log.warning("escalation_attachments_list_failed", conv_id=conv_id, error=str(exc))
        return [], ["Attachments could not be read from the conversation."]

    files: list[Attachment] = []
    skipped: list[str] = []
    used = 0

    for index, (_stamp, attachment) in enumerate(
        _rows(messages, customer_only=customer_only), start=1
    ):
        name = _name(attachment, index)
        mimetype = _mimetype(attachment, name=name, infer_from_name=infer_mime_from_name)
        url = attachment.get("data_url") or attachment.get("thumb_url")

        if mimetype not in allowed:
            skipped.append(f"{name} (unsupported type {mimetype or 'unknown'})")
            continue
        if not url:
            skipped.append(f"{name} (no download URL)")
            continue

        # Chatwoot already tells us the size; trust it to skip before paying
        # for a download we would only discard.
        declared = attachment.get("file_size")
        if isinstance(declared, (int, float)) and used + int(declared) > budget_bytes:
            skipped.append(f"{name} (too large for the {budget_bytes // 1024} KB limit)")
            continue

        try:
            blob = await fetcher.download(str(url))
        except Exception as exc:
            _log.warning(
                "escalation_attachment_download_failed",
                conv_id=conv_id,
                name=name,
                error=str(exc),
            )
            skipped.append(f"{name} (could not be downloaded)")
            continue

        if used + len(blob) > budget_bytes:
            skipped.append(f"{name} (too large for the {budget_bytes // 1024} KB limit)")
            continue

        files.append((name, blob, mimetype))
        used += len(blob)

    if skipped:
        _log.info(
            "escalation_attachments_partial",
            conv_id=conv_id,
            attached=len(files),
            skipped=len(skipped),
        )
    return files, skipped
