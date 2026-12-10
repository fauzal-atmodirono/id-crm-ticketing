"""POST /escalation/forward-reply/{id}: send a dealer's reply to the people it left out.

The backend, not the agent, decides who was left out: only the marked notes
(who an email really went to) and the allowed set count, never the reply's own
To/Cc, which a sender controls.
"""

from __future__ import annotations

import copy
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.chat.case_notes import build_note, read_note
from chatbot.features.chat.escalation_email import FORWARD_BANNER
from chatbot.features.chat.pic_store import DealerRecord, PicRecord
from chatbot.features.chat.team_reply_router import build_team_reply_router
from chatbot.platform.config import Settings

_URL = "/escalation/forward-reply/335"
_KEY = {"x-api-key": "secret"}
_REPLY_TO = "support+case335@proton.example"
_GROUP = ["pj@d.example", "pic@p.example", "staff@proton.example"]


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "team_reply_enabled": True,
        "team_reply_forward_enabled": True,
        "proton_backend_key": "secret",
        "escalation_reply_to_template": "support+case{conv_id}@proton.example",
        "smtp_from": "noreply@proton.example",
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


def _note_message(mid: int, at: int, kind: str, groups: list[list[str]], body: str = "hi") -> Any:
    payload = build_note(kind, body, sender="Yuda", groups=groups, mode="first_line")  # type: ignore[arg-type]
    return {"id": mid, "created_at": at, "sender": {"name": "Yuda"}, **payload}


class FakeChatwoot:
    def __init__(self, messages: list[dict[str, Any]], conv: dict[str, Any] | None = None) -> None:
        self.messages = messages
        self.conv = conv or {
            "id": 335,
            "meta": {"sender": {"id": 77, "name": "Ahmad", "email": "ahmad@customer.example"}},
            "custom_attributes": {},
            "labels": [],
        }
        self.agents = [{"id": 5, "name": "Staff", "email": "staff@proton.example"}]
        self.posts: list[Any] = []
        self.sends: list[dict[str, Any]] = []

    async def request(self, method: str, path: str, payload: Any = None, **_: Any) -> Any:
        if method != "GET":
            self.posts.append((path, copy.deepcopy(payload)))
            return {}
        if path == "/conversations/335":
            return copy.deepcopy(self.conv)
        if path.startswith("/conversations/335/messages"):
            return {"payload": [] if "before=" in path else copy.deepcopy(self.messages)}
        if path == "/agents":
            return copy.deepcopy(self.agents)
        return None


class FakeSender:
    def __init__(self, cw: FakeChatwoot, *, accept: bool = True) -> None:
        self.cw = cw
        self.accept = accept

    def send(self, **kwargs: Any) -> bool:
        self.cw.sends.append(kwargs)
        return self.accept


class FakePicStore:
    async def list_all(self) -> list[PicRecord]:
        return [PicRecord("aftersales", "Aina", "pic@p.example", "", cc_emails=["picc@p.example"])]


class FakeDealerStore:
    async def list_all(self) -> list[DealerRecord]:
        return [DealerRecord("pj", ["pj@d.example"], cc_emails=["pjcc@d.example"])]


def _client(
    messages: list[dict[str, Any]] | None = None,
    settings: Settings | None = None,
    *,
    accept: bool = True,
    conv: dict[str, Any] | None = None,
) -> tuple[TestClient, FakeChatwoot]:
    cw = FakeChatwoot(
        messages if messages is not None else [_note_message(1, 100, "team_message", [_GROUP])],
        conv,
    )
    app = FastAPI()
    app.include_router(
        build_team_reply_router(
            chatwoot_request=cw.request,
            settings=settings or _settings(),
            email_sender=FakeSender(cw, accept=accept),  # type: ignore[arg-type]
            pic_store=FakePicStore(),  # type: ignore[arg-type]
            dealer_store=FakeDealerStore(),  # type: ignore[arg-type]
        )
    )
    return TestClient(app), cw


def _forward(client: TestClient, **body: Any) -> httpx.Response:
    body.setdefault("message_id", 900)
    body.setdefault("sender", "pj@d.example")
    body.setdefault("to", [_REPLY_TO])
    body.setdefault("cc", [])
    body.setdefault("subject", "Re: [CASE-335] Re: Escalation: Aftersales")
    body.setdefault("text", "We fixed it.")
    return client.post(_URL, json=body, headers=_KEY)


def test_reply_all_needs_no_forward() -> None:
    client, cw = _client()
    res = _forward(client, to=[_REPLY_TO, "pic@p.example"], cc=["staff@proton.example"])
    assert res.status_code == 200
    assert res.json()["forwarded"] == []
    assert cw.sends == []
    assert cw.posts == []


def test_reply_to_sender_only_forwards_to_the_rest() -> None:
    client, cw = _client()
    res = _forward(client)
    assert res.status_code == 200
    assert res.json() == {"forwarded": ["pic@p.example", "staff@proton.example"], "sent": True}
    (sent,) = cw.sends
    assert sent["to"] == ["pic@p.example", "staff@proton.example"]
    assert sent["cc"] == []
    assert sent["reply_to"] == _REPLY_TO
    assert sent["subject"] == "[CASE-335] Fwd: Re: Re: Escalation: Aftersales"
    (post,) = cw.posts
    assert post[0] == "/conversations/335/messages"
    assert post[1]["private"] is True
    assert "pic@p.example" in post[1]["content"]
    assert "staff@proton.example" in post[1]["content"]
    assert "pj@d.example" in post[1]["content"]


def test_customer_never_forwarded() -> None:
    group = [*_GROUP, "ahmad@customer.example"]
    client, cw = _client([_note_message(1, 100, "team_message", [group])])
    _forward(client)
    (sent,) = cw.sends
    assert "ahmad@customer.example" not in sent["to"] + sent["cc"]


def test_forged_note_outside_address_never_forwarded() -> None:
    """An agent-typed note that merely looks like a team_message still only
    forwards to addresses that are allowed contacts."""
    forged = {
        "id": 2,
        "created_at": 200,
        "private": True,
        "message_type": 1,
        "content": "[To dealer & team]\nFrom: x\nRecipients: pj@d.example, evil@x.test\n\nhi",
    }
    client, cw = _client([forged])
    res = _forward(client)
    assert res.status_code == 200
    assert cw.sends == []
    assert "evil@x.test" not in str(cw.posts)


def test_sender_in_no_group_forwards_nothing() -> None:
    client, cw = _client()
    res = _forward(client, sender="stranger@else.example")
    assert res.json() == {"forwarded": [], "reason": "sender is in no recipient group"}
    assert cw.sends == []
    assert cw.posts == []


def test_crm_own_address_never_forwarded() -> None:
    client, cw = _client([_note_message(1, 100, "team_message", [[*_GROUP, _REPLY_TO]])])
    _forward(client, to=["pic@p.example"])
    (sent,) = cw.sends
    assert _REPLY_TO not in sent["to"]
    assert "noreply@proton.example" not in sent["to"]


def test_escalation_leg_group_is_the_senders_leg() -> None:
    note = _note_message(
        1,
        100,
        "escalation_sent",
        [["pic@p.example", "picc@p.example"], ["pj@d.example", "pjcc@d.example"]],
    )
    client, cw = _client([note])
    res = _forward(client, to=[_REPLY_TO])
    assert res.json()["forwarded"] == ["pjcc@d.example"]
    (sent,) = cw.sends
    assert sent["to"] == ["pjcc@d.example"]


def test_forward_body_starts_with_banner_and_escapes_text() -> None:
    client, cw = _client()
    _forward(client, text="<b>x</b>")
    (sent,) = cw.sends
    assert sent["body"].startswith(FORWARD_BANNER)
    assert "&lt;b&gt;x&lt;/b&gt;" in sent["html"]
    assert "<b>x</b>" not in sent["html"]


def test_forward_note_is_unmarked() -> None:
    client, cw = _client()
    _forward(client)
    (post,) = cw.posts
    assert read_note(post[1]) is None
    assert post[1]["content"] == (
        "Forwarded the reply from pj@d.example to pic@p.example, staff@proton.example "
        "because it did not include them."
    )


def test_forward_route_404_unless_both_flags() -> None:
    for kw in ({"team_reply_enabled": False}, {"team_reply_forward_enabled": False}):
        client, cw = _client(settings=_settings(**kw))
        assert _forward(client).status_code == 404
        assert cw.sends == []


def test_forward_route_requires_api_key() -> None:
    client, cw = _client()
    body = {"message_id": 1, "sender": "pj@d.example", "text": "x"}
    assert client.post(_URL, json=body).status_code == 401
    assert client.post(_URL, json=body, headers={"x-api-key": "wrong"}).status_code == 401
    assert cw.sends == []


def test_forward_not_sent_posts_hand_forward_note() -> None:
    client, cw = _client(accept=False)
    res = _forward(client)
    assert res.json() == {"forwarded": ["pic@p.example", "staff@proton.example"], "sent": False}
    (post,) = cw.posts
    assert post[1]["content"] == (
        "Could not forward the reply from pj@d.example to pic@p.example, staff@proton.example; "
        "please forward it by hand."
    )
    assert read_note(post[1]) is None


def test_forward_without_reply_address_does_nothing() -> None:
    client, cw = _client(settings=_settings(escalation_reply_to_template=""))
    assert _forward(client).json() == {"forwarded": [], "reason": "no reply address"}
    assert cw.sends == []


def test_forward_unreadable_conversation_is_502() -> None:
    client, cw = _client()

    async def _boom(method: str, path: str, payload: Any = None, **_: Any) -> Any:
        raise RuntimeError("down")

    cw.request = _boom  # type: ignore[method-assign]
    app = FastAPI()
    app.include_router(
        build_team_reply_router(
            chatwoot_request=_boom,
            settings=_settings(),
            email_sender=FakeSender(cw),  # type: ignore[arg-type]
            pic_store=None,
            dealer_store=None,
        )
    )
    assert _forward(TestClient(app)).status_code == 502
