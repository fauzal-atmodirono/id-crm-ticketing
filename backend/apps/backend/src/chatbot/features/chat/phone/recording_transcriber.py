"""Post-call transcription of a finished Twilio call recording.

**Why this exists.** The live transcript stops at the handoff. `<Connect>
<Stream>` is what feeds Gemini Live, and `_attempt_transfer` REPLACES it with
`<Dial>` the moment a human is reached -- so the conversation between the human
agent and the customer is never transcribed, only the AI portion is. Recording
captures the whole call (it records the PARENT leg, which survives the bridge),
so transcribing the finished recording is how the human half gets into the CRM
without touching the live call path at all.

**Deliberately post-call, not live.** Nothing here runs while a caller is on the
line: it is invoked from the recording-status webhook, after Twilio has finished
writing the file, as a background task. That is the whole safety argument -- a
slow or failed transcription cannot add latency to a call, cannot break TwiML,
and cannot drop anybody. The cost is that the transcript lands seconds to
minutes after the call ends rather than during it. Conference mode (see the
agent-softphone design doc's "Future" section) is the live alternative, and a
much larger job.

Fail-open throughout: every failure logs and returns None, leaving the recording
URL attached to the conversation exactly as it was. A missing transcript is a
degraded record; a raised exception here would surface as an unretrieved
background-task error and change nothing for the better.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

import structlog

from chatbot.features.chat.phone.call_sync import sync_call_to_chatwoot
from chatbot.features.chat.phone.recording_archive import (
    archive_call,
    note_archive_locations,
)
from chatbot.features.chat.phone.recording_glossary import (
    BACKGROUND_TAG_SENTENCE,
    PROTON_GLOSSARY,
    build_transcribe_prompt,
    glossary_terms,
)
from chatbot.features.chat.phone.twilio_recording_cleanup import (
    recording_sid_from_url,
    remove_twilio_copy,
)
from chatbot.features.chat.ports import ConversationLogResult

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# Twilio serves the recording at `<RecordingUrl>.mp3`. MP3 rather than WAV on
# purpose: an 8 kHz call is small either way, but MP3 keeps a long call
# comfortably inside the model's inline-audio limit, and the codec loss is
# irrelevant against telephony audio that is already mu-law 8 kHz.
_RECORDING_FORMAT = ".mp3"
_TRANSLATE_CHUNK_CHARS = 6000
# Total wall-clock allowance for the whole translation step. It runs LAST (after
# the archive and the Twilio cleanup) and is purely additive, so it may be cut
# off but must never hold anything else up.
_TRANSLATE_BUDGET_SECONDS = 90
# Invalid PHONE_TRANSCRIPT_TRANSLATE_TO values already reported (log once, not
# once per call).
_WARNED_TARGETS: set[str] = set()
_SPEAKER_PREFIX_RE = re.compile(r"^(CUSTOMER|AGENT):\s*")
_ANY_SPEAKER_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,24}:\s*")

# The original prompt, byte-identical to what shipped before the [background]
# wording existed, used on every tenant that has not turned on
# PHONE_TRANSCRIPT_GLOSSARY_ENABLED (and not the background flag either).
_TRANSCRIBE_PROMPT = (
    "This is a recording of a customer support phone call. It has two channels: "
    "the customer and the support side (which may be an AI assistant for part of "
    "the call and a human agent for the rest). Transcribe the entire call "
    "verbatim in the language actually spoken -- the callers code-switch between "
    "English, Bahasa Melayu and Chinese, so do NOT translate. Label every turn "
    "as CUSTOMER: or AGENT:. If a passage is genuinely unintelligible write "
    "[inaudible] rather than guessing at words."
)
_TRANSCRIBE_PROMPT_BACKGROUND = _TRANSCRIBE_PROMPT.replace(
    "as CUSTOMER: or AGENT:. ", f"as CUSTOMER: or AGENT:. {BACKGROUND_TAG_SENTENCE} "
)


def build_default_prompt(*, background_tag: bool = False) -> str:
    return _TRANSCRIBE_PROMPT_BACKGROUND if background_tag else _TRANSCRIBE_PROMPT


async def _current_prompt(settings: Settings) -> str:
    """The Proton glossary prompt (static vocabulary + DealerStore dealers +
    the four-language/no-noise-script rules, see recording_glossary.py) when
    the tenant enabled it, else the original prompt. Never costs a transcript:
    a glossary failure falls back to the original."""
    tag = bool(getattr(settings, "phone_transcript_background_tag_enabled", False))
    if not getattr(settings, "phone_transcript_glossary_enabled", False):
        return build_default_prompt(background_tag=tag)
    try:
        return build_transcribe_prompt(await glossary_terms(), background_tag=tag)
    except Exception as e:
        _log.warning("recording_glossary_failed", error=str(e))
        return build_transcribe_prompt(PROTON_GLOSSARY, background_tag=tag)


async def fetch_recording(settings: Settings, recording_url: str) -> bytes | None:
    """Download the recording from Twilio. Returns None on any failure.

    Twilio recording URLs require account auth even though they look public,
    which is also why this cannot be handed to the model as a URL.
    """
    if not recording_url:
        return None
    sid = settings.twilio_account_sid
    token = settings.twilio_auth_token
    if not sid or not token:
        _log.warning("recording_transcribe_no_twilio_credentials")
        return None
    url = (
        recording_url
        if recording_url.endswith(_RECORDING_FORMAT)
        else recording_url + _RECORDING_FORMAT
    )
    try:
        import httpx  # noqa: PLC0415 -- deferred, matches this package's style

        async with httpx.AsyncClient() as client:
            res = await client.get(url, auth=(sid, token), timeout=60.0)
            res.raise_for_status()
            return bytes(res.content)
    except Exception as e:
        _log.error("recording_fetch_failed", error=str(e))
        return None


def _transcribe_sync(
    settings: Settings,
    audio: bytes,
    prompt: str | None = None,
    mime_type: str = "audio/mp3",
) -> str | None:
    """Blocking Gemini call. Run via asyncio.to_thread by the caller -- the
    google-genai SDK is synchronous and this package never blocks the loop."""
    try:
        from google.genai import types  # noqa: PLC0415

        from chatbot.platform.metered_genai import (  # noqa: PLC0415
            SURFACE_PHONE_TRANSCRIBE,
            build_metered_genai_client,
        )

        # Never `genai.Client()` directly: build_metered_genai_client is the
        # ONLY place in this backend that constructs a Gemini client, so a new
        # call site is metered by construction rather than by remembering.
        # test_metered_genai.py scans the tree and fails on a direct
        # construction -- which is exactly how this call site got caught.
        client = build_metered_genai_client(settings, surface=SURFACE_PHONE_TRANSCRIBE)
        if client is None:
            return None
        res = client.models.generate_content(
            model=settings.recording_transcription_model,
            contents=[
                prompt or _TRANSCRIBE_PROMPT,
                types.Part.from_bytes(data=audio, mime_type=mime_type),
            ],
        )
        text = (res.text or "").strip()
        return text or None
    except Exception as e:
        _log.error("recording_transcribe_failed", error=str(e))
        return None


async def transcribe_recording(settings: Settings, recording_url: str) -> str | None:
    """Download and transcribe. None means "no transcript" for any reason --
    callers must treat it as "leave the conversation as it is", never as an
    error worth surfacing to a customer."""
    if not settings.phone_recording_transcription_enabled:
        return None
    audio = await fetch_recording(settings, recording_url)
    if not audio:
        return None
    return await transcribe_audio(settings, audio)


async def transcribe_audio(
    settings: Settings, audio: bytes, mime_type: str = "audio/mp3"
) -> str | None:
    """Transcribe bytes already in hand. Shared by the post-call path and the
    player's re-transcribe action, so both send the model exactly the same
    instructions. `mime_type` follows the archived object's suffix (the
    archive format may be wav). None on any failure."""
    _log.info("recording_transcribe_started", bytes=len(audio))
    prompt = await _current_prompt(settings)
    if mime_type == "audio/mp3":
        text = await asyncio.to_thread(_transcribe_sync, settings, audio, prompt)
    else:
        text = await asyncio.to_thread(_transcribe_sync, settings, audio, prompt, mime_type)
    if text:
        _log.info("recording_transcribe_succeeded", chars=len(text))
    return text


def _object_name(settings: Settings, uri: str | None) -> str:
    """`gs://<archive bucket>/<object>` -> `<object>`; "" for anything else."""
    head = f"gs://{settings.phone_recording_archive_bucket}/"
    return uri[len(head):] if uri and uri.startswith(head) else ""


async def _stamp_archive_attributes(
    settings: Settings, log_port: Any, ticket_id: str, uris: dict[str, str]
) -> None:
    """Record the archived object names as conversation custom attributes
    (`call_recording_object` / `call_recording_transcript_object`) -- what
    `recording_router.py` reads to find a call's audio. Duck-typed: a port
    without the method (Zendesk, test fakes) simply has no player. Never
    raises; the archive note is the fallback the player also parses."""
    writer = getattr(log_port, "set_call_recording_archive", None)
    audio_object = _object_name(settings, uris.get("audio"))
    if writer is None or not audio_object:
        return
    try:
        await writer(
            ticket_id,
            audio_object=audio_object,
            transcript_object=_object_name(settings, uris.get("transcript")),
        )
    except Exception as e:
        _log.error("recording_archive_attribute_failed", ticket_id=ticket_id, error=str(e))


def _chunk_transcript(text: str, max_chars: int = _TRANSLATE_CHUNK_CHARS) -> list[str]:
    """Split a transcript into chunks of at most `max_chars` characters,
    preferring line boundaries so speaker turns stay intact."""
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines():
        if len(line) > max_chars:
            if current:
                chunks.append("\n".join(current))
                current, current_len = [], 0
            for i in range(0, len(line), max_chars):
                chunks.append(line[i : i + max_chars])
            continue
        added = len(line) + (1 if current else 0)
        if current and current_len + added > max_chars:
            chunks.append("\n".join(current))
            current, current_len = [line], len(line)
        else:
            current.append(line)
            current_len += added
    if current:
        chunks.append("\n".join(current))
    return chunks


def _preserve_speaker_labels(original: str, translated: str) -> str:
    """Keep CUSTOMER:/AGENT: prefixes verbatim on every turn, even if the
    translation model localised or lowercased them (e.g. PELANGGAN:/Customer:)."""
    orig_lines = original.splitlines()
    trans_lines = translated.splitlines()
    if len(orig_lines) == len(trans_lines):
        out: list[str] = []
        for o_line, t_line in zip(orig_lines, trans_lines, strict=True):
            m = _SPEAKER_PREFIX_RE.match(o_line)
            if not m:
                out.append(t_line)
                continue
            label = m.group(1)
            stripped = _SPEAKER_PREFIX_RE.sub("", t_line)
            if stripped == t_line:
                stripped = _ANY_SPEAKER_PREFIX_RE.sub("", t_line)
            out.append(f"{label}: {stripped}".rstrip())
        return "\n".join(out)
    # Fallback when the model changed line count: normalise case on known labels.
    return re.sub(
        r"(?mi)^(customer|agent)\s*:\s*",
        lambda m: f"{m.group(1).upper()}: ",
        translated,
    )


def _same_language(detected: str, target: str) -> bool:
    d = (detected or "").strip().lower().split("-")[0]
    t = (target or "").strip().lower().split("-")[0]
    return bool(d and t and d == t)


def _translate_target(settings: Settings) -> str:
    """The configured target as a primary subtag ("EN-GB" -> "en"), or "" when
    blank or not a language the translator serves (logged once)."""
    from chatbot.features.assist.translate_router import _LANGUAGE_NAMES  # noqa: PLC0415

    raw = (getattr(settings, "phone_transcript_translate_to", "") or "").strip()
    if not raw:
        return ""
    primary = raw.lower().replace("_", "-").split("-")[0]
    if primary in _LANGUAGE_NAMES:
        return primary
    if raw not in _WARNED_TARGETS:
        _WARNED_TARGETS.add(raw)
        _log.warning(
            "recording_transcript_translate_target_invalid",
            value=raw,
            allowed=sorted(_LANGUAGE_NAMES),
        )
    return ""


async def _maybe_post_translation(
    settings: Settings, log_port: Any, ticket_id: str, transcript: str
) -> bool:
    """Post a second private note with the translated transcript when
    `phone_transcript_translate_to` is set and the call was in another
    language (MOM 10 Dec #31). Fail-open: never raises."""
    if not (getattr(settings, "phone_transcript_translate_to", "") or "").strip():
        return False
    try:
        target = _translate_target(settings)
        if not target:
            return False
        from chatbot.features.assist.translate_router import translate_text  # noqa: PLC0415
        from chatbot.platform.metered_genai import (  # noqa: PLC0415
            SURFACE_PHONE_TRANSCRIBE,
            build_metered_genai_client,
        )

        # Credential load happens in the constructor; keep it off the loop like
        # `_transcribe_sync` does. Billed to the phone surface it belongs to.
        client = await asyncio.to_thread(
            build_metered_genai_client, settings, surface=SURFACE_PHONE_TRANSCRIBE
        )
        if client is None:
            return False
        chunks = _chunk_transcript(transcript)
        translated_parts: list[str] = []
        source_lang: str | None = None
        for chunk in chunks:
            res = await translate_text(client, settings.assist_gemini_model, chunk, target)
            detected = (res.get("detected_source_language") or "").strip().lower()
            if detected and not _same_language(detected, target) and source_lang is None:
                source_lang = detected
            translated_parts.append(_preserve_speaker_labels(chunk, res.get("translation") or ""))
        if source_lang is None:
            return False
        body = f"[Translation {source_lang} \u2192 {target}]\n\n" + "\n".join(translated_parts)
        await log_port.append_conversation_comment(ticket_id, body)
        _log.info(
            "recording_transcript_translated",
            ticket_id=ticket_id,
            source=source_lang,
            target=target,
            chunks=len(chunks),
        )
        return True
    except Exception as e:
        _log.warning("recording_transcript_translate_failed", ticket_id=ticket_id, error=str(e))
        return False


async def _translate_within_budget(
    settings: Settings, log_port: Any, ticket_id: str, transcript: str
) -> None:
    """The translation step, last in `process_recording`, capped at
    `_TRANSLATE_BUDGET_SECONDS` in total. A timeout is logged and dropped."""
    try:
        await asyncio.wait_for(
            _maybe_post_translation(settings, log_port, ticket_id, transcript),
            timeout=_TRANSLATE_BUDGET_SECONDS,
        )
    except TimeoutError:
        _log.warning(
            "recording_transcript_translate_failed",
            ticket_id=ticket_id,
            reason="timeout",
            budget_seconds=_TRANSLATE_BUDGET_SECONDS,
        )
    except Exception as e:  # belt and braces: nothing here may raise
        _log.warning(
            "recording_transcript_translate_failed",
            ticket_id=ticket_id,
            reason="error",
            error=str(e),
        )


async def process_recording(
    settings: Settings,
    log_port: Any,
    ticket_id: str,
    recording_url: str,
    call_sid: str = "",
    recording_sid: str = "",
) -> bool:
    """Download the recording ONCE, then transcribe it, attach the transcript
    to the conversation, and archive both to Cloud Storage. Once the AUDIO is
    archived, hand Twilio's copy to `remove_twilio_copy` (Task 17), which
    deletes it only after proving the archived object holds these bytes.
    `recording_sid` falls back to the SID inside `recording_url`.

    One download on purpose: transcription and archiving need the same bytes,
    and fetching twice would double Twilio egress and wall-clock for every
    call. It also guarantees the archived audio is byte-identical to what was
    transcribed, so a disputed transcript can be checked against the exact file
    it came from.

    Each stage is independent -- a failed archive still leaves the transcript
    on the conversation, a failed transcription still archives the audio.
    Returns True if anything at all was written.

    Idempotency is the caller's problem: Twilio redelivers this callback on any
    non-2xx and `append_conversation_comment` is an APPEND.
    """
    wrote = False
    audio: bytes | None = None
    if settings.phone_recording_transcription_enabled or settings.phone_recording_archive_enabled:
        audio = await fetch_recording(settings, recording_url)

    text: str | None = None
    transcript_posted = False
    if audio and settings.phone_recording_transcription_enabled:
        text = await transcribe_audio(settings, audio)
        if text:
            try:
                posted = await log_port.append_conversation_comment(
                    ticket_id,
                    "[Full call transcript \u2014 includes the human agent portion, which "
                    "the live AI transcript cannot cover]\n\n" + text,
                )
                _log.info("recording_transcript_attached", ticket_id=ticket_id)
                wrote = True
                # The adapter returns FAILED instead of raising: a translation
                # must not land without the original it translates.
                transcript_posted = posted != ConversationLogResult.FAILED
            except Exception as e:
                _log.error("recording_transcript_attach_failed", ticket_id=ticket_id, error=str(e))

    uris: dict[str, str] = {}
    if settings.phone_recording_archive_enabled:
        sid = recording_sid or recording_sid_from_url(recording_url)
        uris = await archive_call(
            settings, call_sid, audio, text, conversation_id=ticket_id, recording_sid=sid
        )
        if uris:
            await note_archive_locations(log_port, ticket_id, uris)
            await _stamp_archive_attributes(settings, log_port, ticket_id, uris)
            wrote = True
        # Last, after the CRM already points at the archive. Never on a
        # transcript-only archive: Twilio's copy would then be the only audio.
        if audio and uris.get("audio"):
            await remove_twilio_copy(
                settings, sid, _object_name(settings, uris["audio"]), len(audio)
            )
    if call_sid and (text or uris):
        sid = recording_sid or recording_sid_from_url(recording_url)
        await sync_call_to_chatwoot(
            log_port,
            call_sid=call_sid,
            ticket_id=ticket_id,
            direction="incoming",
            status="completed",
            transcript=text,
            meta={
                "recording_sid": sid,
                "call_recording_object": _object_name(settings, uris.get("audio")),
                "call_recording_transcript_object": _object_name(settings, uris.get("transcript")),
                "to_number": settings.twilio_phone_number,
            },
        )
    # Last of all: additive, bounded, and only after the archive and the Twilio
    # cleanup (the retention/residency step) can no longer be delayed by it.
    if text and transcript_posted:
        await _translate_within_budget(settings, log_port, ticket_id, text)
    return wrote
