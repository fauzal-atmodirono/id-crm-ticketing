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


def test_include_history_auto_attaches_customer_images_to_dealer_email_only():
    class _CustomerAttachmentFetcher:
        def __init__(self) -> None:
            self.list_calls = 0

        async def list_messages(self, conv_id: str) -> list[dict[str, Any]]:
            self.list_calls += 1
            return [
                {
                    "created_at": 10,
                    "message_type": 0,
                    "private": False,
                    "attachments": [
                        {
                            "file_type": "image",
                            "data_url": "https://crm.example/rails/active_storage/blobs/1/no4g-screen.jpg",
                            "file_size": 7,
                        }
                    ],
                },
                {
                    "created_at": 20,
                    "message_type": 1,
                    "private": True,
                    "attachments": [
                        {
                            "file_type": "file",
                            "content_type": "application/pdf",
                            "data_url": "https://crm.example/internal.pdf",
                            "file_size": 5,
                        }
                    ],
                },
            ]

        async def download(self, url: str) -> bytes:
            return b"IMGDATA" if "no4g-screen" in url else b"%PDF-"

    fx = Effects()
    cw = FakeChatwoot(fx, _conv())
    sender = FakeSender(fx, accept=True)
    validator = AsyncMock()
    validator.resolve_identity.return_value = (17, False)
    repo = AsyncMock()
    repo.permissions_for_user.return_value = {"cases.manage"}
    repo.effective_scope.return_value = Scope()
    fetcher = _CustomerAttachmentFetcher()

    async def fake_multipart(conv_id: str, payload: dict[str, Any], atts: list[tuple[str, bytes, str]]):
        fx.items.append(("multipart_note", conv_id, payload, [n for n, _, _ in atts]))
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
            attachment_fetcher=fetcher,
        )
    )
    client = TestClient(app)

    # 1. include_history=true -> auto-attaches customer photo to dealer email,
    #    excludes private note PDF, and uploads ONLY agent's manual file to note.
    res = client.post(
        _URL,
        headers=_AUTH,
        data={"to": ["pj@d.example"], "message": "Please check", "include_history": "true"},
        files=[("files", ("brochure.pdf", b"%PDF-1.4", "application/pdf"))],
    )
    assert res.status_code == 200
    assert res.json() == {
        "sent": True,
        "to": ["pj@d.example"],
        "cc": [],
        "attachments": ["brochure.pdf"],
        "customer_attachments": ["no4g-screen.jpg"],
    }
    assert [(n, m) for n, _, m in fx.sends()[0]["attachments"]] == [
        ("brochure.pdf", "application/pdf"),
        ("no4g-screen.jpg", "image/jpeg"),
    ]
    mp_notes = [i for i in fx.items if i[0] == "multipart_note"]
    assert mp_notes[0][3] == ["brochure.pdf"]
    assert "Included customer attachments (1): no4g-screen.jpg" in mp_notes[0][2]["content"]

    # 2. include_history=false -> does NOT fetch or attach customer images.
    before_calls = fetcher.list_calls
    res2 = client.post(
        _URL,
        headers=_AUTH,
        json={"to": ["pj@d.example"], "message": "Quick note", "include_history": False},
    )
    assert res2.status_code == 200
    assert "customer_attachments" not in res2.json()
    assert fetcher.list_calls == before_calls
    assert fx.sends()[1]["attachments"] == []
