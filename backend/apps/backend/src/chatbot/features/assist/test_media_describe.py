"""POST /assist/describe-media: private-note content for voice notes, photos,
videos and PDFs. Gemini is stubbed; downloads are stubbed with respx.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.assist.media_describe_router import build_media_describe_router
from chatbot.platform.config import Settings

_KEY = "testkey"
_HEADERS = {"x-api-key": _KEY}
_AUDIO = "https://crm.example.test/blobs/voice.ogg"
_PHOTO = "https://crm.example.test/blobs/dash.jpg"
_VIDEO = "https://crm.example.test/blobs/clip.mp4"
_PDF = "https://crm.example.test/blobs/quote.pdf"
_EVIL = "http://169.254.169.254/latest/meta-data/"


def _msg(attachments: list[dict], mid: int = 77) -> dict:
    return {"id": mid, "message_type": 0, "private": False, "attachments": attachments}


class _Context:
    def __init__(self, messages: list[dict]) -> None:
        self._messages = messages

    async def get_messages(self, conversation_id: str) -> list[dict]:
        return self._messages


def _response(**fields: object) -> MagicMock:
    base = {
        "language": "",
        "transcript": "",
        "english": "",
        "summary": "",
        "likely_issue": "",
        "follow_ups": [],
    }
    base.update(fields)
    r = MagicMock()
    r.text = json.dumps(base)
    return r


def _build(
    messages: list[dict], responses: list[MagicMock], *, max_bytes: int = 1_000_000
) -> tuple[TestClient, MagicMock]:
    genai = MagicMock()
    genai.aio.models.generate_content = AsyncMock(side_effect=responses)
    app = FastAPI()
    app.include_router(
        build_media_describe_router(
            Settings(
                proton_backend_key=_KEY,
                assist_gemini_model="gemini-2.5-flash",
                assist_media_describe_enabled=True,
                assist_media_max_bytes=max_bytes,
            ),
            genai,
            _Context(messages),
        )
    )
    return TestClient(app), genai


def _serve(url: str, content: bytes, ctype: str) -> None:
    respx.get(url).mock(
        return_value=httpx.Response(200, content=content, headers={"content-type": ctype})
    )


def _post(client: TestClient, **extra: object) -> httpx.Response:
    body = {"conversation_id": "42", "message_id": "77", **extra}
    return client.post("/assist/describe-media", json=body, headers=_HEADERS)


@respx.mock
def test_voice_note_returns_transcript_and_english() -> None:
    _serve(_AUDIO, b"ogg", "audio/ogg")
    client, _ = _build(
        [_msg([{"file_type": "audio", "data_url": _AUDIO}])],
        [_response(language="ms", transcript="Kereta saya tak boleh hidup", english="My car won't start")],
    )
    notes = _post(client).json()
    assert len(notes) == 1
    assert notes[0]["kind"] == "voice_note"
    assert notes[0]["language"] == "ms"
    assert notes[0]["transcript"] == "Kereta saya tak boleh hidup"
    assert notes[0]["english"]


@respx.mock
def test_english_voice_note_has_no_translation() -> None:
    _serve(_AUDIO, b"ogg", "audio/ogg")
    client, _ = _build(
        [_msg([{"file_type": "audio", "data_url": _AUDIO}])],
        # Even if the model fills english, an English note must not carry one.
        [_response(language="en", transcript="My tyre is flat", english="My tyre is flat")],
    )
    note = _post(client).json()[0]
    assert note["language"] == "en"
    assert not note.get("english")


@respx.mock
def test_photo_returns_issue_and_at_most_three_follow_ups() -> None:
    _serve(_PHOTO, b"jpg", "image/jpeg")
    client, _ = _build(
        [_msg([{"file_type": "image", "data_url": _PHOTO}])],
        [
            _response(
                summary="Dashboard with a red battery light",
                likely_issue="Charging system fault",
                follow_ups=["q1", "q2", "q3", "q4", "q5"],
            )
        ],
    )
    note = _post(client).json()[0]
    assert note["kind"] == "photo"
    assert note["likely_issue"] == "Charging system fault"
    assert len(note["follow_ups"]) == 3


@respx.mock
def test_pdf_returns_summary_without_transcript() -> None:
    _serve(_PDF, b"%PDF-1.4", "application/pdf")
    client, _ = _build(
        [_msg([{"file_type": "file", "data_url": _PDF}])],
        # The model wrongly returns a transcript; a document must not carry one.
        [_response(summary="Workshop invoice for brake pads", likely_issue="Disputed charge", transcript="x", english="y")],
    )
    note = _post(client).json()[0]
    assert note["kind"] == "document"
    assert note["summary"] == "Workshop invoice for brake pads"
    assert note["likely_issue"] == "Disputed charge"
    assert not note.get("transcript")
    assert not note.get("english")


@respx.mock
def test_oversize_video_posts_skip_note() -> None:
    respx.get(_VIDEO).mock(
        return_value=httpx.Response(
            200, content=b"x" * 50, headers={"content-type": "video/mp4", "content-length": "5000"}
        )
    )
    client, genai = _build(
        [_msg([{"file_type": "video", "data_url": _VIDEO}])], [], max_bytes=1000
    )
    notes = _post(client).json()
    assert notes == [{"kind": "video", "skipped": "too_large"}]
    genai.aio.models.generate_content.assert_not_called()


@respx.mock
def test_oversize_pdf_is_skipped_like_a_video() -> None:
    respx.get(_PDF).mock(
        return_value=httpx.Response(
            200, content=b"x", headers={"content-type": "application/pdf", "content-length": "5000"}
        )
    )
    client, genai = _build([_msg([{"file_type": "file", "data_url": _PDF}])], [], max_bytes=1000)
    assert _post(client).json() == [{"kind": "document", "skipped": "too_large"}]
    genai.aio.models.generate_content.assert_not_called()


@respx.mock
def test_attachment_urls_from_chatwoot_api_only() -> None:
    _serve(_PHOTO, b"jpg", "image/jpeg")
    evil = respx.get(_EVIL).mock(return_value=httpx.Response(200, content=b"secret"))
    client, _ = _build(
        [_msg([{"file_type": "image", "data_url": _PHOTO}])],
        [_response(summary="s")],
    )
    r = _post(client, data_url=_EVIL, attachments=[{"file_type": "image", "data_url": _EVIL}])
    assert r.status_code == 200
    assert not evil.called


@respx.mock
def test_unreadable_attachment_is_skipped_not_an_error() -> None:
    respx.get(_PHOTO).mock(return_value=httpx.Response(404))
    client, genai = _build([_msg([{"file_type": "image", "data_url": _PHOTO}])], [])
    r = _post(client)
    assert r.status_code == 200
    assert r.json() == [{"kind": "photo", "skipped": "unreadable"}]
    genai.aio.models.generate_content.assert_not_called()


@respx.mock
def test_gemini_failure_is_unreadable_not_an_error() -> None:
    _serve(_PHOTO, b"jpg", "image/jpeg")
    client, _ = _build(
        [_msg([{"file_type": "image", "data_url": _PHOTO}])], [RuntimeError("boom")]  # type: ignore[list-item]
    )
    r = _post(client)
    assert r.status_code == 200
    assert r.json() == [{"kind": "photo", "skipped": "unreadable"}]


@respx.mock
def test_attachments_beyond_the_part_cap_are_skipped_too_many() -> None:
    _serve(_PHOTO, b"jpg", "image/jpeg")
    attachments = [{"file_type": "image", "data_url": _PHOTO}] * 10
    client, genai = _build(
        [_msg(attachments)], [_response(summary="s") for _ in range(8)]
    )
    notes = _post(client).json()
    assert len(notes) == 10
    assert [n.get("skipped") for n in notes[8:]] == ["too_many", "too_many"]
    assert genai.aio.models.generate_content.call_count == 8


@respx.mock
def test_model_text_is_trimmed() -> None:
    _serve(_AUDIO, b"ogg", "audio/ogg")
    client, _ = _build(
        [_msg([{"file_type": "audio", "data_url": _AUDIO}])],
        [_response(language="ms", transcript="a" * 5000, english="b" * 5000)],
    )
    note = _post(client).json()[0]
    assert len(note["transcript"]) <= 1000
    assert len(note["english"]) <= 1000


def test_wrong_api_key_is_rejected() -> None:
    client, _ = _build([], [])
    r = client.post(
        "/assist/describe-media",
        json={"conversation_id": "42", "message_id": "77"},
        headers={"x-api-key": "nope"},
    )
    assert r.status_code == 401


def test_flag_off_route_not_mounted() -> None:
    from chatbot.main import _wire_media_describe

    body = {"conversation_id": "42", "message_id": "77"}
    off = FastAPI()
    _wire_media_describe(off, Settings(proton_backend_key=_KEY), MagicMock(), None)
    assert TestClient(off).post("/assist/describe-media", json=body).status_code == 404

    on = FastAPI()
    _wire_media_describe(
        on, Settings(proton_backend_key=_KEY, assist_media_describe_enabled=True), MagicMock(), None
    )
    # Mounted: reaches the auth check instead of a 404.
    assert TestClient(on).post("/assist/describe-media", json=body).status_code == 401
