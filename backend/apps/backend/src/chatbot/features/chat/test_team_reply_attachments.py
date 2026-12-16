"""Multipart document/file attachment tests for POST /escalation/team-reply/{id}."""

from __future__ import annotations

from typing import Any

import chatbot.features.chat.team_reply_router as tr_mod
from chatbot.features.chat.test_team_reply_router import (
    _AUTH,
    _URL,
    Effects,
    FakeChatwoot,
    FakeDealerStore,
    FakePicStore,
    FakeSender,
    _conv,
    _settings,
)
from chatbot.features.authz.data_scope import Scope
from chatbot.features.chat.team_reply_router import build_team_reply_router
from fastapi import FastAPI
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock


def _setup_with_multipart_note():
    fx = Effects()
    cw = FakeChatwoot(fx, _conv())
    sender = FakeSender(fx, accept=True)
    validator = AsyncMock()
    validator.resolve_identity.return_value = (17, False)
    repo = AsyncMock()
    repo.permissions_for_user.return_value = {"cases.manage"}
    repo.effective_scope.return_value = Scope()

    async def fake_multipart(conv_id: str, payload: dict[str, Any], atts: list[tuple[str, bytes, str]]):
        fx.items.append(("multipart_note", conv_id, payload, [(n, len(b), m) for n, b, m in atts]))
        return {"id": 999}

    app = FastAPI()
    app.include_router(
        build_team_reply_router(
            chatwoot_request=cw.request,
            settings=_settings(),
            email_sender=sender,  # type: ignore[arg-type]
            pic_store=FakePicStore(),  # type: ignore[arg-type]
            dealer_store=FakeDealerStore(),  # type: ignore[arg-type]
            repo=repo,
            validator=validator,
            post_note_with_attachments=fake_multipart,
        )
    )
    return TestClient(app), fx


def test_multipart_with_pdf_and_image_sends_attachments_and_uploads_note():
    client, fx = _setup_with_multipart_note()
    res = client.post(
        _URL,
        headers=_AUTH,
        data={
            "to": ["pj@d.example"],
            "cc": ["pic@p.example"],
            "message": "Please find the refund form and receipt attached.",
            "include_history": "true",
        },
        files=[
            ("files", ("Refund Form.pdf", b"%PDF-1.4 sample", "application/pdf")),
            ("files", ("receipt.png", b"\x89PNG\r\n\x1a\n", "image/png")),
        ],
    )
    assert res.status_code == 200
    assert res.json() == {
        "sent": True,
        "to": ["pj@d.example"],
        "cc": ["pic@p.example"],
        "attachments": ["Refund Form.pdf", "receipt.png"],
    }
    sends = fx.sends()
    assert len(sends) == 1
    assert [(n, m) for n, _, m in sends[0]["attachments"]] == [
        ("Refund Form.pdf", "application/pdf"),
        ("receipt.png", "image/png"),
    ]
    mp_notes = [i for i in fx.items if i[0] == "multipart_note"]
    assert len(mp_notes) == 1
    _, conv_id, payload, att_meta = mp_notes[0]
    assert conv_id == "335"
    assert payload["private"] is True
    assert "Attached (2): Refund Form.pdf, receipt.png" in payload["content"]
    assert att_meta == [
        ("Refund Form.pdf", len(b"%PDF-1.4 sample"), "application/pdf"),
        ("receipt.png", 8, "image/png"),
    ]


def test_multipart_rejects_disallowed_executable_mime():
    client, fx = _setup_with_multipart_note()
    res = client.post(
        _URL,
        headers=_AUTH,
        data={"to": ["pj@d.example"], "message": "Check file"},
        files=[("files", ("malware.exe", b"MZ1234", "application/x-msdownload"))],
    )
    assert res.status_code == 422
    assert "Unsupported file type" in res.json()["detail"]
    assert fx.sends() == []


def test_multipart_enforces_total_byte_budget(monkeypatch):
    monkeypatch.setattr(tr_mod, "TEAM_REPLY_MAX_TOTAL_BYTES", 20)
    client, fx = _setup_with_multipart_note()
    res = client.post(
        _URL,
        headers=_AUTH,
        data={"to": ["pj@d.example"], "message": "Large doc"},
        files=[("files", ("big.pdf", b"x" * 25, "application/pdf"))],
    )
    assert res.status_code == 422
    assert "50 MB" in res.json()["detail"]
    assert fx.sends() == []


def test_chatwoot_adapter_post_multipart_message_uses_real_async_client(respx_mock):
    import asyncio
    import httpx
    from chatbot.features.chat.adapters.chatwoot import ChatwootAdapter
    from chatbot.platform.config import get_settings

    settings = get_settings().model_copy(
        update={
            "chatwoot_enabled": True,
            "chatwoot_api_url": "https://cw.example",
            "chatwoot_account_id": 1,
            "chatwoot_api_token": "tok-123",
        }
    )
    adapter = ChatwootAdapter(settings)
    captured: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["content_type"] = request.headers.get("content-type", "")
        captured["body"] = request.content.decode("latin1")
        return httpx.Response(200, json={"id": 555, "attachments": [{"id": 1}]})

    respx_mock.post("https://cw.example/api/v1/accounts/1/conversations/552/messages").mock(
        side_effect=_handler
    )

    result = asyncio.run(
        adapter.post_multipart_message(
            "552",
            {
                "content": "Hi dealer\n\nAttached (1): brochure.pdf",
                "message_type": "outgoing",
                "private": True,
                "content_attributes": {
                    "proton_note_type": "team_reply",
                    "proton_note_recipients": ["a@d.example", "b@p.example"],
                },
            },
            [("brochure.pdf", b"%PDF-1.4 test", "application/pdf")],
        )
    )
    assert result == {"id": 555, "attachments": [{"id": 1}]}
    assert captured["content_type"].startswith("multipart/form-data; boundary=")
    assert 'name="private"\r\n\r\ntrue' in captured["body"]
    assert 'name="content_attributes[proton_note_type]"\r\n\r\nteam_reply' in captured["body"]
    assert 'name="content_attributes[proton_note_recipients][]"\r\n\r\na@d.example' in captured["body"]
    assert 'name="content_attributes[proton_note_recipients][]"\r\n\r\nb@p.example' in captured["body"]
    assert 'filename="brochure.pdf"' in captured["body"]
    assert "%PDF-1.4 test" in captured["body"]
