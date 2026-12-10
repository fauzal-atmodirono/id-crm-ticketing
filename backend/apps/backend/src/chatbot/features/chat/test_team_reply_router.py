"""The "Reply to dealer & team" API: who may be picked, what is sent, what is recorded.

One ordered effects list holds every side effect (send, Chatwoot writes), so
the tests can pin that a refused send records nothing and that nothing but one
send and one note ever happens.
"""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.authz.data_scope import Scope
from chatbot.features.chat import escalation_round_lock
from chatbot.features.chat.case_notes import build_note, read_note
from chatbot.features.chat.escalation_targets import TARGETS_ATTR
from chatbot.features.chat.pic_store import DealerRecord, PicRecord
from chatbot.features.chat.team_reply_router import build_team_reply_router
from chatbot.platform.config import Settings

_AUTH = {
    "x-chatwoot-access-token": "tok",
    "x-chatwoot-client": "cli",
    "x-chatwoot-uid": "agent@proton.local",
}
_URL = "/escalation/team-reply/335"
_RECIPIENTS_URL = "/escalation/team-reply/335/recipients"
_AT = "2026-12-10T01:12:00+00:00"
_REPLY_TO = "support+case335@proton.example"


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "rbac_enabled": True,
        "team_reply_enabled": True,
        "escalation_reply_to_template": "support+case{conv_id}@proton.example",
        "smtp_from": "noreply@proton.example",
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


def _conv(
    *,
    channel: str = "Channel::Email",
    email: str | None = "ahmad@customer.example",
    attrs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sender: dict[str, Any] = {"id": 77, "name": "Ahmad"}
    if email:
        sender["email"] = email
    return {
        "id": 335,
        "inbox_id": 4,
        "meta": {"channel": channel, "sender": sender},
        "custom_attributes": {
            "vehicle_model": "Proton X50",
            "vehicle_plate": "dmo1101",
            TARGETS_ATTR: {"dept:aftersales": _AT, "dealer:pj": _AT},
            **(attrs or {}),
        },
        "additional_attributes": {},
        "labels": [],
    }


def _msg(mid: int, mtype: int, content: str, at: int, **extra: Any) -> dict[str, Any]:
    return {
        "id": mid,
        "message_type": mtype,
        "content": content,
        "created_at": at,
        "sender": {"name": "Ahmad" if mtype == 0 else "Yuda"},
        **extra,
    }


class Effects:
    """One ordered list: ("send", kwargs) and ("post", path, payload)."""

    def __init__(self) -> None:
        self.items: list[tuple[Any, ...]] = []
        self.message_reads = 0

    def sends(self) -> list[dict[str, Any]]:
        return [i[1] for i in self.items if i[0] == "send"]

    def posts(self) -> list[tuple[Any, ...]]:
        return [i for i in self.items if i[0] == "post"]


class FakeChatwoot:
    def __init__(self, fx: Effects, conv: dict[str, Any]) -> None:
        self.fx = fx
        self.conv = conv
        self.messages: list[dict[str, Any]] = [
            _msg(1, 0, "My dashboard light is on", 1765328400),
            _msg(2, 1, "We are looking into it", 1765332000),
        ]
        self.agents: list[dict[str, Any]] = [
            {"id": 3, "name": "Other", "email": "other@proton.example"},
            {"id": 17, "name": "Yuda", "email": "yuda@proton.example"},
            {"id": 18, "name": "Ahmad Staff", "email": "ahmad@customer.example"},
        ]

    async def request(self, method: str, path: str, payload: Any = None, **_: Any) -> Any:
        if method != "GET":
            self.fx.items.append(("post", path, copy.deepcopy(payload)))
            return {}
        if path == "/conversations/335":
            return copy.deepcopy(self.conv)
        if path.startswith("/conversations/335/messages"):
            self.fx.message_reads += 1
            return {"payload": [] if "before=" in path else copy.deepcopy(self.messages)}
        if path == "/agents":
            return copy.deepcopy(self.agents)
        return None


class FakeSender:
    def __init__(self, fx: Effects, *, accept: bool = True) -> None:
        self.fx = fx
        self.accept = accept
        self.in_flight: list[int] = []

    def send(self, **kwargs: Any) -> bool:
        self.in_flight.append(escalation_round_lock.rounds_in_flight())
        self.fx.items.append(("send", kwargs))
        return self.accept


class FakePicStore:
    async def list_all(self) -> list[PicRecord]:
        return [PicRecord("aftersales", "Aina", "pic@p.example", "", cc_emails=["picc@p.example"])]

    async def get(self, slug: str) -> PicRecord | None:
        recs = {r.department: r for r in await self.list_all()}
        return recs.get(slug)


class FakeDealerStore:
    async def list_all(self) -> list[DealerRecord]:
        return [DealerRecord("pj", ["pj@d.example"], cc_emails=["pjcc@d.example"])]

    async def get(self, slug: str) -> DealerRecord | None:
        recs = {r.dealer: r for r in await self.list_all()}
        return recs.get(slug)


def _setup(
    conv: dict[str, Any] | None = None,
    settings: Settings | None = None,
    *,
    accept: bool = True,
    scope: Scope | None = None,
    perms: frozenset[str] = frozenset({"cases.manage"}),
) -> tuple[TestClient, Effects, FakeChatwoot, FakeSender]:
    fx = Effects()
    cw = FakeChatwoot(fx, conv or _conv())
    sender = FakeSender(fx, accept=accept)
    validator = AsyncMock()
    validator.resolve_identity.return_value = (17, False)
    repo = AsyncMock()
    repo.permissions_for_user.return_value = set(perms)
    repo.effective_scope.return_value = scope or Scope()
    app = FastAPI()
    app.include_router(
        build_team_reply_router(
            chatwoot_request=cw.request,
            settings=settings or _settings(),
            email_sender=sender,  # type: ignore[arg-type]
            pic_store=FakePicStore(),  # type: ignore[arg-type]
            dealer_store=FakeDealerStore(),  # type: ignore[arg-type]
            repo=repo,
            validator=validator,
        )
    )
    return TestClient(app), fx, cw, sender


def _post(client: TestClient, **body: Any) -> httpx.Response:
    body.setdefault("to", ["pj@d.example"])
    body.setdefault("message", "Please confirm the part ETA.")
    return client.post(_URL, json=body, headers=_AUTH)


def test_outside_address_refused() -> None:
    client, fx, _cw, _s = _setup()
    res = _post(client, to=["stranger@else.example"])
    assert res.status_code == 422
    assert "stranger@else.example" in res.json()["detail"]
    assert fx.items == []


def test_customer_address_never_allowed() -> None:
    """The customer's address is also a staff address; Cc'ing it is refused."""
    client, fx, _cw, _s = _setup()
    res = _post(client, cc=["Ahmad@Customer.example"])
    assert res.status_code == 422
    assert "ahmad@customer.example" in res.json()["detail"]
    assert fx.items == []


def test_blocked_recipient_refused() -> None:
    """EMAIL_BLOCKED_RECIPIENTS is dropped at the transport; the API refuses it up front."""
    client, fx, _cw, _s = _setup(settings=_settings(email_blocked_recipients="PJ@D.example"))
    res = _post(client, to=["pj@d.example"])
    assert res.status_code == 422
    assert fx.items == []


def test_history_included_only_when_asked() -> None:
    client, fx, _cw, _s = _setup()
    assert _post(client, include_history=False).status_code == 200
    sent = fx.sends()[0]
    assert "Case history" not in sent["body"]
    assert "Case history" not in sent["html"]

    client, fx, _cw, _s = _setup()
    assert _post(client, include_history=True).status_code == 200
    sent = fx.sends()[0]
    assert "Case history" in sent["body"]
    assert "Case history" in sent["html"]
    assert sent["body"].index("We are looking into it") < sent["body"].index(
        "My dashboard light is on"
    )


def test_note_records_recipients() -> None:
    client, fx, _cw, _s = _setup()
    res = _post(client, to=["pj@d.example"], cc=["pjcc@d.example", "pj@d.example"])
    assert res.status_code == 200
    assert res.json() == {"sent": True, "to": ["pj@d.example"], "cc": ["pjcc@d.example"]}
    (post,) = fx.posts()
    assert post[1] == "/conversations/335/messages"
    note = read_note(post[2])
    assert note is not None
    assert note.kind == "team_message"
    assert note.sender == "Yuda"
    assert note.groups == (("pj@d.example", "pjcc@d.example"),)
    assert note.body == "Please confirm the part ETA."


def test_works_for_whatsapp_and_phone_cases() -> None:
    for channel in ("Channel::Whatsapp", "Channel::Api"):
        client, fx, _cw, _s = _setup(_conv(channel=channel, email=None))
        res = _post(client, to=["pj@d.example", "pic@p.example"])
        assert res.status_code == 200
        (sent,) = fx.sends()
        assert sent["to"] == ["pj@d.example", "pic@p.example"]
        assert sent["cc"] == []
        assert sent["reply_to"] == _REPLY_TO


def test_routes_404_when_flag_off() -> None:
    client, fx, _cw, _s = _setup(settings=_settings(team_reply_enabled=False))
    res = _post(client)
    assert res.status_code == 404
    assert "TEAM_REPLY_ENABLED=false" in res.json()["detail"]
    assert client.get(_RECIPIENTS_URL, headers=_AUTH).status_code == 404
    assert fx.items == []


def test_requires_session_and_permission() -> None:
    client, fx, _cw, _s = _setup(settings=_settings(rbac_enabled=False))
    assert _post(client).status_code == 401
    assert client.get(_RECIPIENTS_URL, headers=_AUTH).status_code == 401
    client, fx, _cw, _s = _setup(perms=frozenset())
    assert _post(client).status_code == 403
    assert fx.items == []


def test_blank_message_is_422_and_sends_nothing() -> None:
    client, fx, _cw, _s = _setup()
    assert _post(client, message="   \n ").status_code == 422
    assert fx.items == []


def test_out_of_scope_case_is_404() -> None:
    scope = Scope.build(inbox_ids=[9])
    client, fx, _cw, _s = _setup(scope=scope, settings=_settings(data_scoped_rbac_enabled=True))
    assert _post(client).status_code == 404
    assert client.get(_RECIPIENTS_URL, headers=_AUTH).status_code == 404
    assert fx.items == []


def test_reply_to_template_required() -> None:
    client, fx, _cw, _s = _setup(settings=_settings(escalation_reply_to_template=""))
    res = _post(client)
    assert res.status_code == 409
    assert "ESCALATION_REPLY_TO_TEMPLATE" in res.json()["detail"]
    assert client.get(_RECIPIENTS_URL, headers=_AUTH).status_code == 409
    assert fx.items == []


def test_send_refused_records_no_note() -> None:
    client, fx, _cw, _s = _setup(accept=False)
    res = _post(client)
    assert res.status_code == 502
    assert res.json()["detail"] == "The email was not sent; nothing was recorded"
    assert len(fx.sends()) == 1
    assert fx.posts() == []


def test_team_reply_writes_no_labels_or_attributes() -> None:
    client, fx, _cw, _s = _setup()
    assert _post(client).status_code == 200
    assert [i[0] for i in fx.items] == ["send", "post"]
    assert fx.items[1][1] == "/conversations/335/messages"


def test_get_recipients_shape() -> None:
    client, fx, _cw, _s = _setup()
    res = client.get(_RECIPIENTS_URL, headers=_AUTH)
    assert res.status_code == 200
    body = res.json()
    assert body["case_no"] == "335"
    assert body["subject"] == "[CASE-335] Re: Escalation: Aftersales and Pj · Ahmad · Proton X50"
    assert [r["email"] for r in body["suggested_to"]] == ["pic@p.example", "pj@d.example"]
    assert [r["email"] for r in body["suggested_cc"]] == ["picc@p.example", "pjcc@d.example"]
    emails = [r["email"] for r in body["allowed"]]
    assert "ahmad@customer.example" not in emails
    assert "noreply@proton.example" not in emails
    assert {"pic@p.example", "pj@d.example", "yuda@proton.example"} <= set(emails)
    assert [(r["kind"], r["name"]) for r in body["allowed"]] == sorted(
        (r["kind"], r["name"]) for r in body["allowed"]
    )
    # Opening a conversation reads no messages and writes nothing.
    assert fx.message_reads == 0
    assert fx.items == []


def test_post_holds_round_lock() -> None:
    client, _fx, _cw, sender = _setup()
    assert _post(client).status_code == 200
    assert sender.in_flight == [1]
    assert escalation_round_lock.rounds_in_flight() == 0


def test_sent_mail_is_internal_and_tagged() -> None:
    client, fx, _cw, _s = _setup()
    assert _post(client).status_code == 200
    sent = fx.sends()[0]
    assert sent["subject"].startswith("[CASE-335] Re: Escalation: Aftersales and Pj")
    assert sent["reply_to"] == _REPLY_TO
    assert sent["attachments"] == []
    assert "Please confirm the part ETA." in sent["body"]
    # Not used here, but pins that build_note is the writer of the marked note.
    assert build_note("team_message", "x", sender="Yuda", mode="first_line")["private"] is True
