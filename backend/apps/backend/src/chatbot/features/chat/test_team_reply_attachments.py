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
