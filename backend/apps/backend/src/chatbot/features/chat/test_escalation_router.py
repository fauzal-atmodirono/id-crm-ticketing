from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.chat.escalation_router import build_escalation_router
from chatbot.features.chat.escalation_targets import keys_for
from chatbot.platform.config import Settings


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"proton_backend_key": "test-key-123"}
    base.update(kw)
    return Settings(_env_file=None, **base)


def _client(notifier: AsyncMock, cw_response: dict | None, settings: Settings) -> TestClient:
    async def _fake_cw(method: str, path: str, payload: Any = None) -> dict | None:
        return cw_response

    app = FastAPI()
    app.include_router(build_escalation_router(notifier, _fake_cw, settings))
    return TestClient(app)


def test_notify_rejects_missing_api_key() -> None:
    notifier = AsyncMock()
    client = _client(notifier, {}, _settings())
    resp = client.post("/escalation/notify", json={"conversation_id": "9", "title": "t", "body": "b"})
    assert resp.status_code == 401
    notifier.notify_escalation.assert_not_called()


def test_notify_rejects_wrong_api_key() -> None:
    notifier = AsyncMock()
    client = _client(notifier, {}, _settings())
    resp = client.post(
        "/escalation/notify",
        headers={"x-api-key": "wrong"},
        json={"conversation_id": "9", "title": "t", "body": "b"},
    )
    assert resp.status_code == 401


def test_notify_resolves_customer_email_and_calls_notifier() -> None:
    notifier = AsyncMock()
    cw_response = {"meta": {"sender": {"email": "alex@customer.example"}}}
    client = _client(notifier, cw_response, _settings())
    resp = client.post(
        "/escalation/notify",
        headers={"x-api-key": "test-key-123"},
        json={
            "conversation_id": "9",
            "title": "Late delivery",
            "body": "details",
            "department": "dept_apps",
            "dealer": "kl_pj",
        },
    )
    assert resp.status_code == 200
    notifier.notify_escalation.assert_awaited_once_with(
        conv_id="9",
        title="Late delivery",
        body="details",
        department="dept_apps",
        dealer="kl_pj",
        customer_email="alex@customer.example",
        ack_transport="email",
        customer_subject=None,
        customer_in_reply_to=None,
    )


def test_notify_handles_missing_customer_email() -> None:
    notifier = AsyncMock()
    client = _client(notifier, {"meta": {}}, _settings())
    resp = client.post(
        "/escalation/notify",
        headers={"x-api-key": "test-key-123"},
        json={"conversation_id": "9", "title": "t", "body": "b"},
    )
    assert resp.status_code == 200
    notifier.notify_escalation.assert_awaited_once_with(
        conv_id="9", title="t", body="b", department=None, dealer=None, customer_email=None,
        ack_transport="email", customer_subject=None, customer_in_reply_to=None,
    )


# --- FIX-58: idempotent notify -------------------------------------------------

_H = {"x-api-key": "test-key-123"}


def _notify(client: TestClient, **over: Any):
    body = {"conversation_id": "9", "title": "t", "body": "b", "department": "aftersales"}
    body.update(over)
    return client.post("/escalation/notify", headers=_H, json=body)


def test_notify_twice_same_conv_sends_once() -> None:
    notifier = AsyncMock()
    client = _client(notifier, {"meta": {}}, _settings())
    assert _notify(client).status_code == 200
    r2 = _notify(client)
    assert r2.status_code == 200
    assert r2.json() == {"status": "ok"}
    assert notifier.notify_escalation.await_count == 1


def test_notify_after_window_sends_again(monkeypatch) -> None:
    from chatbot.features.chat import escalation_router as mod

    notifier = AsyncMock()
    client = _client(notifier, {"meta": {}}, _settings())
    clock = [1000.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    _notify(client)
    clock[0] += mod.NOTIFY_IDEMPOTENCY_WINDOW_SECONDS + 1
    _notify(client)
    assert notifier.notify_escalation.await_count == 2


def test_different_step_sends() -> None:
    notifier = AsyncMock()
    client = _client(notifier, {"meta": {}}, _settings())
    _notify(client)
    _notify(client, dealer="petaling_jaya")
    _notify(client, conversation_id="10")
    assert notifier.notify_escalation.await_count == 3


def test_failed_notify_is_retried_not_cached() -> None:
    notifier = AsyncMock()
    notifier.notify_escalation.side_effect = [RuntimeError("boom"), None]
    client = TestClient(
        _client(notifier, {"meta": {}}, _settings()).app, raise_server_exceptions=False
    )
    assert _notify(client).status_code == 500
    assert _notify(client).status_code == 200
    assert notifier.notify_escalation.await_count == 2


def test_retry_while_first_call_in_flight_joins_it() -> None:
    import asyncio

    import httpx

    gate = asyncio.Event()
    calls = 0

    async def _slow(**_: Any) -> None:
        nonlocal calls
        calls += 1
        await gate.wait()

    notifier = AsyncMock()
    notifier.notify_escalation.side_effect = _slow

    async def _fake_cw(method: str, path: str, payload: Any = None) -> dict | None:
        return {"meta": {}}

    app = FastAPI()
    app.include_router(build_escalation_router(notifier, _fake_cw, _settings()))

    async def _run() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            body = {"conversation_id": "9", "title": "t", "body": "b"}
            t1 = asyncio.create_task(c.post("/escalation/notify", headers=_H, json=body))
            await asyncio.sleep(0.05)
            t2 = asyncio.create_task(c.post("/escalation/notify", headers=_H, json=body))
            await asyncio.sleep(0.05)
            gate.set()
            return [(await t1).status_code, (await t2).status_code]

    assert asyncio.run(_run()) == [200, 200]
    assert calls == 1


# --- FIX-57: contacts cache ----------------------------------------------------


def test_contacts_served_from_cache_within_ttl() -> None:
    from chatbot.features.chat.pic_store import PicRecord

    pic_store = AsyncMock()
    pic_store.list_all.return_value = [
        PicRecord(department="sales", pic_name="A", pic_email="a@x.example", pic_whatsapp="")
    ]

    async def _cw(method: str, path: str, payload: Any = None) -> dict | None:
        return {}

    app = FastAPI()
    app.include_router(build_escalation_router(AsyncMock(), _cw, _settings(), pic_store=pic_store))
    client = TestClient(app)
    r1 = client.get("/escalation/contacts", headers=_H)
    r2 = client.get("/escalation/contacts", headers=_H)
    assert r1.json() == r2.json()
    assert r1.json()["contacts"][0]["email"] == "a@x.example"
    assert pic_store.list_all.await_count == 1


# --- review fixes: same key + different content, cache invalidation, degraded ---


def test_same_key_same_body_suppressed_different_body_sends() -> None:
    notifier = AsyncMock()
    client = _client(notifier, {"meta": {}}, _settings())
    _notify(client)
    _notify(client)  # identical retry: suppressed
    assert notifier.notify_escalation.await_count == 1
    _notify(client, body="re-escalated with new details")  # de-escalate then re-escalate
    assert notifier.notify_escalation.await_count == 2
    _notify(client, title="other title")
    assert notifier.notify_escalation.await_count == 3


def _contacts_app(pic_store: Any, cache: Any = None) -> TestClient:
    async def _cw(method: str, path: str, payload: Any = None) -> dict | None:
        return {}

    app = FastAPI()
    app.include_router(
        build_escalation_router(
            AsyncMock(), _cw, _settings(), pic_store=pic_store, contacts_cache=cache
        )
    )
    return TestClient(app)


def _pic(email: str):
    from chatbot.features.chat.pic_store import PicRecord

    return PicRecord(department="sales", pic_name="A", pic_email=email, pic_whatsapp="")


def test_invalidate_makes_edit_visible_immediately() -> None:
    from chatbot.features.chat.escalation_router import ContactsCache

    cache = ContactsCache()
    pic_store = AsyncMock()
    pic_store.list_all.return_value = [_pic("old@x.example")]
    client = _contacts_app(pic_store, cache)
    assert client.get("/escalation/contacts", headers=_H).json()["contacts"][0]["email"] == "old@x.example"
    pic_store.list_all.return_value = [_pic("new@x.example")]
    cache.invalidate()
    assert client.get("/escalation/contacts", headers=_H).json()["contacts"][0]["email"] == "new@x.example"


def test_admin_write_invalidates_contacts_cache() -> None:
    from chatbot.features.authz.deps import require_permission  # noqa: F401
    from chatbot.features.chat.escalation_router import ContactsCache
    from chatbot.features.chat.pic_admin_router import build_pic_admin_router

    cache = ContactsCache()
    pic_store = AsyncMock()
    pic_store.list_all.return_value = [_pic("old@x.example")]
    client = _contacts_app(pic_store, cache)
    client.get("/escalation/contacts", headers=_H)
    assert cache.get() is not None

    from unittest.mock import patch

    with patch("chatbot.features.chat.pic_admin_router.require_permission", lambda *a, **k: (lambda: None)):
        admin = build_pic_admin_router(
            pic_store, AsyncMock(), AsyncMock(), AsyncMock(), _settings(), on_write=cache.invalidate
        )
    app = FastAPI()
    app.include_router(admin)
    r = TestClient(app).put(
        "/admin/escalation/pics/sales",
        json={"pic_name": "B", "pic_email": "new@x.example"},
    )
    assert r.status_code == 200
    assert cache.get() is None
    TestClient(app).delete("/admin/escalation/pics/sales")
    assert cache.get() is None


def test_degraded_or_empty_scan_is_not_cached() -> None:
    from chatbot.features.chat.escalation_router import ContactsCache

    cache = ContactsCache()
    pic_store = AsyncMock()
    pic_store.list_all.side_effect = RuntimeError("firestore down")
    client = _contacts_app(pic_store, cache)
    assert client.get("/escalation/contacts", headers=_H).json() == {"contacts": []}
    assert cache.get() is None
    pic_store.list_all.side_effect = None
    pic_store.list_all.return_value = []  # empty result is not cached either
    client.get("/escalation/contacts", headers=_H)
    assert cache.get() is None
    pic_store.list_all.return_value = [_pic("a@x.example")]
    assert client.get("/escalation/contacts", headers=_H).json()["contacts"]
    assert cache.get() is not None


def test_concurrent_contacts_misses_share_one_scan() -> None:
    import asyncio

    import httpx

    calls = 0

    async def _slow_list() -> list:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.1)
        return [_pic("a@x.example")]

    pic_store = AsyncMock()
    pic_store.list_all.side_effect = _slow_list

    async def _cw(method: str, path: str, payload: Any = None) -> dict | None:
        return {}

    app = FastAPI()
    app.include_router(build_escalation_router(AsyncMock(), _cw, _settings(), pic_store=pic_store))

    async def _run() -> list[int]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            rs = await asyncio.gather(*[c.get("/escalation/contacts", headers=_H) for _ in range(5)])
            return [len(r.json()["contacts"]) for r in rs]

    assert asyncio.run(_run()) == [1] * 5
    assert calls == 1


# --- Task 8: a dept_/dealer_ label added later emails only that person ---------
#
# The agent service sends every current department and dealer label as lists.
# With ESCALATE_DIALOG_ENABLED on, /escalation/notify then runs a round like
# the Escalate dialog: only targets missing from escalation_notified_targets
# are emailed, and only the ones that really went are recorded. Flag off, or
# no lists: today's single-department/dealer path, unchanged.

_AT = "2026-12-10T01:12:00+00:00"
_TARGETS = "escalation_notified_targets"
_STAMP = "escalation_notified_at"
_ACK = "escalation_customer_ack_at"


class _ListCw:
    """Stateful Chatwoot: a merge really changes the conversation, so a
    second round sees what the first recorded."""

    def __init__(
        self,
        attrs: dict[str, Any] | None = None,
        *,
        readable: bool = True,
        merge_lands: bool = True,
    ) -> None:
        self.conv: dict[str, Any] = {
            "id": 9,
            "meta": {"sender": {"name": "Ahmad", "email": "ahmad@customer.example"}},
            "custom_attributes": dict(attrs or {}),
            "labels": ["escalate", "dept_aftersales", "dealer_petaling_jaya"],
        }
        self.readable = readable
        # The real merge writer swallows Chatwoot errors: False = a write
        # that "succeeded" without changing anything.
        self.merge_lands = merge_lands
        self.merges: list[dict[str, Any]] = []
        self.labels: list[str] = []

    async def request(self, method: str, path: str, payload: Any = None, **_: Any) -> Any:
        if method != "GET":
            return {}
        if path == "/conversations/9":
            return copy.deepcopy(self.conv) if self.readable else None
        if path.startswith("/conversations/9/messages"):
            return {"payload": []}
        return None

    async def merge(self, conv_id: str, attrs: dict[str, Any]) -> None:
        self.merges.append(copy.deepcopy(attrs))
        if self.merge_lands:
            self.conv["custom_attributes"].update(copy.deepcopy(attrs))

    async def add_label(self, conv_id: str, label: str) -> None:
        self.labels.append(label)


class _ListNotifier:
    def __init__(self, fail: set[str] | None = None) -> None:
        self.fail = fail or set()
        self.target_calls: list[dict[str, Any]] = []
        self.legacy_calls: list[dict[str, Any]] = []

    async def notify_targets(self, **kwargs: Any) -> dict[str, bool]:
        self.target_calls.append(kwargs)
        keys = keys_for(kwargs["departments"], kwargs["dealers"])
        return {k: k not in self.fail for k in keys}

    async def notify_escalation(self, **kwargs: Any) -> None:
        self.legacy_calls.append(kwargs)


def _list_client(cw: _ListCw, notifier: _ListNotifier, *, on: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(
        build_escalation_router(
            notifier,  # type: ignore[arg-type]
            cw.request,
            _settings(escalate_dialog_enabled=on),
            merge_attributes=cw.merge,
            add_label=cw.add_label,
        )
    )
    return TestClient(app)


def _notify_lists(client: TestClient, **over: Any):
    body: dict[str, Any] = {
        "conversation_id": "9",
        "title": "My dashboard light is on",
        "body": "Ahmad: My dashboard light is on",
        "department": "aftersales",
        "dealer": "petaling_jaya",
        "channel_type": "Channel::Email",
        "customer_subject": "Update on your case (#9)",
        "departments": ["aftersales"],
        "dealers": ["petaling_jaya"],
    }
    body.update(over)
    return client.post("/escalation/notify", headers=_H, json=body)


def test_notify_with_lists_sends_only_new_targets() -> None:
    cw = _ListCw({_TARGETS: {"dept:aftersales": _AT}, _STAMP: _AT})
    notifier = _ListNotifier()

    resp = _notify_lists(_list_client(cw, notifier))

    assert resp.status_code == 200
    # R30: the round is recorded (and read back), so the agent need not
    # stamp anything itself.
    assert resp.json() == {"status": "ok", "recorded": True}
    assert notifier.legacy_calls == []
    [call] = notifier.target_calls
    assert call["departments"] == []
    assert call["dealers"] == ["petaling_jaya"]
    # Not a first escalation: the customer was told the first time.
    assert call["ack_transport"] is None
    assert call["content"].conv_id == "9"
    [write] = cw.merges
    assert set(write) == {_TARGETS}
    assert write[_TARGETS]["dept:aftersales"] == _AT
    assert set(write[_TARGETS]) == {"dept:aftersales", "dealer:petaling_jaya"}
    # The labels triggered this call; the label path never adds any.
    assert cw.labels == []


def test_notify_with_lists_ignored_when_flag_off() -> None:
    cw = _ListCw({_TARGETS: {"dept:aftersales": _AT}, _STAMP: _AT})
    notifier = _ListNotifier()

    resp = _notify_lists(_list_client(cw, notifier, on=False))

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}  # flag off: today's body, no `recorded`
    assert notifier.target_calls == []
    [call] = notifier.legacy_calls
    assert call["department"] == "aftersales"
    assert call["dealer"] == "petaling_jaya"
    assert cw.merges == []


def test_notify_without_lists_unchanged() -> None:
    cw = _ListCw()
    notifier = _ListNotifier()
    client = _list_client(cw, notifier)

    body = {"conversation_id": "9", "title": "t", "body": "b", "department": "aftersales"}
    resp = client.post("/escalation/notify", headers=_H, json=body)

    assert resp.status_code == 200
    assert notifier.target_calls == []
    [call] = notifier.legacy_calls
    assert call["department"] == "aftersales"
    assert call["ack_transport"] == "email"
    assert cw.merges == []


def test_notify_with_empty_lists_takes_todays_path() -> None:
    """`escalate` alone: no department or dealer label. Today's path still
    acknowledges the customer (and, with HANDOFF_NOTE_ENABLED, fills the
    dealer the customer confirmed), so empty lists must not become an empty
    round that tells nobody."""
    cw = _ListCw()
    notifier = _ListNotifier()

    resp = _notify_lists(
        _list_client(cw, notifier), department=None, dealer=None, departments=[], dealers=[]
    )

    assert resp.status_code == 200
    assert notifier.target_calls == []
    assert len(notifier.legacy_calls) == 1


def test_notify_with_lists_first_escalation_acks_and_records_in_one_write() -> None:
    cw = _ListCw()
    notifier = _ListNotifier()

    _notify_lists(_list_client(cw, notifier))

    [call] = notifier.target_calls
    assert call["departments"] == ["aftersales"]
    assert call["dealers"] == ["petaling_jaya"]
    assert call["ack_transport"] == "email"
    assert call["customer_subject"] == "Update on your case (#9)"
    [write] = cw.merges
    assert set(write) == {_TARGETS, _STAMP, _ACK}
    assert set(write[_TARGETS]) == {"dept:aftersales", "dealer:petaling_jaya"}


def test_notify_with_lists_does_not_acknowledge_the_customer_twice() -> None:
    """R20: a round that acknowledged the customer but reached nobody (every
    leg failed) leaves only the ack stamp. The retry is still a first
    escalation for the targets, never for the customer."""
    cw = _ListCw({_ACK: _AT})
    notifier = _ListNotifier()

    _notify_lists(_list_client(cw, notifier))

    [call] = notifier.target_calls
    assert call["ack_transport"] is None
    [write] = cw.merges
    assert set(write) == {_TARGETS, _STAMP}


def test_notify_with_lists_does_not_record_a_failed_leg() -> None:
    cw = _ListCw({_TARGETS: {"dept:aftersales": _AT}, _STAMP: _AT})
    notifier = _ListNotifier(fail={"dealer:shah_alam"})

    _notify_lists(_list_client(cw, notifier), dealers=["petaling_jaya", "shah_alam"])

    [write] = cw.merges
    assert set(write[_TARGETS]) == {"dept:aftersales", "dealer:petaling_jaya"}


def test_notify_with_lists_every_leg_failed_records_only_the_ack() -> None:
    cw = _ListCw()
    notifier = _ListNotifier(fail={"dept:aftersales", "dealer:petaling_jaya"})

    _notify_lists(_list_client(cw, notifier))

    [write] = cw.merges
    assert set(write) == {_ACK}


def test_notify_with_lists_nothing_new_sends_and_writes_nothing() -> None:
    cw = _ListCw({_TARGETS: {"dept:aftersales": _AT, "dealer:petaling_jaya": _AT}, _STAMP: _AT})
    notifier = _ListNotifier()

    resp = _notify_lists(_list_client(cw, notifier))

    assert resp.status_code == 200
    assert notifier.target_calls == []
    assert notifier.legacy_calls == []
    assert cw.merges == []


def test_notify_with_lists_unreadable_conversation_sends_nothing() -> None:
    """Without the conversation nobody knows who was already told. A 502 (not
    a 200) keeps the agent from stamping, so the next event retries."""
    cw = _ListCw(readable=False)
    notifier = _ListNotifier()

    resp = _notify_lists(_list_client(cw, notifier))

    assert resp.status_code == 502
    assert notifier.target_calls == []
    assert notifier.legacy_calls == []
    assert cw.merges == []


def test_notify_with_lists_phone_call_is_not_acknowledged_in_writing() -> None:
    cw = _ListCw({"external_id": "phone-CA1"})
    notifier = _ListNotifier()

    _notify_lists(_list_client(cw, notifier), channel_type="Channel::Api")

    [call] = notifier.target_calls
    assert call["ack_transport"] == "none"
    [write] = cw.merges
    assert _ACK not in write


def test_notify_idempotency_key_includes_the_lists() -> None:
    """Same title and body, a dealer label added: a different request, so it
    must not be suppressed as a timeout retry of the first one."""
    cw = _ListCw()
    notifier = _ListNotifier()
    client = _list_client(cw, notifier)

    _notify_lists(client, dealers=[])
    _notify_lists(client, dealers=[])  # identical retry: suppressed
    _notify_lists(client)  # dealer label added

    assert len(notifier.target_calls) == 2
    assert notifier.target_calls[1]["departments"] == []
    assert notifier.target_calls[1]["dealers"] == ["petaling_jaya"]


def test_flag_off_idempotency_key_is_todays() -> None:
    """R26: the lists join the key only when the list path will run. With
    the flag off two unstamped events with the same first department and
    dealer but different label sets are one escalation, as before this
    branch: the second joins the first instead of mailing everyone again."""
    cw = _ListCw()
    notifier = _ListNotifier()
    client = _list_client(cw, notifier, on=False)

    _notify_lists(client)
    _notify_lists(client, dealers=["petaling_jaya", "shah_alam"])

    assert len(notifier.legacy_calls) == 1
    assert notifier.target_calls == []


# --- R30: the agent skips its own stamp when the round was recorded ----------
#
# The agent's stamp write reads ALL custom attributes and posts them back,
# outside the round lock, so it can put back a record a dialog round wrote in
# between. When this path recorded the round itself (targets and stamp, read
# back), it says so and the agent writes nothing.


def test_notify_with_lists_first_round_is_reported_recorded() -> None:
    cw = _ListCw()
    resp = _notify_lists(_list_client(cw, _ListNotifier()))
    assert resp.json() == {"status": "ok", "recorded": True}


def test_notify_with_lists_not_reported_recorded_when_the_write_did_not_land() -> None:
    """The merge writer swallows Chatwoot errors. Unconfirmed, the agent
    must still stamp, or the next event re-runs the first escalation."""
    cw = _ListCw(merge_lands=False)
    resp = _notify_lists(_list_client(cw, _ListNotifier()))
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_notify_with_lists_every_leg_failed_is_not_reported_recorded() -> None:
    cw = _ListCw()
    notifier = _ListNotifier(fail={"dept:aftersales", "dealer:petaling_jaya"})
    resp = _notify_lists(_list_client(cw, notifier))
    assert resp.json() == {"status": "ok"}


def test_notify_with_lists_nothing_new_is_not_reported_recorded() -> None:
    cw = _ListCw({_TARGETS: {"dept:aftersales": _AT, "dealer:petaling_jaya": _AT}, _STAMP: _AT})
    resp = _notify_lists(_list_client(cw, _ListNotifier()))
    assert resp.json() == {"status": "ok"}


def test_notify_without_lists_is_not_reported_recorded() -> None:
    cw = _ListCw()
    client = _list_client(cw, _ListNotifier())
    body = {"conversation_id": "9", "title": "t", "body": "b", "department": "aftersales"}
    assert client.post("/escalation/notify", headers=_H, json=body).json() == {"status": "ok"}


# --- R29 on the label path ------------------------------------------------------


def test_notify_with_lists_counts_labels_on_a_stamped_case_without_a_record() -> None:
    """A case stamped by an escalation that wrote no record: its dept_/dealer_
    labels were handled by that escalation, as the dialog counts them. Only
    the stamp is evidence here -- `escalate` is why the agent called (the
    first-escalation tests above send every label despite it)."""
    cw = _ListCw({_STAMP: _AT})
    notifier = _ListNotifier()

    _notify_lists(_list_client(cw, notifier), dealers=["petaling_jaya", "shah_alam"])

    [call] = notifier.target_calls
    assert call["departments"] == []
    assert call["dealers"] == ["shah_alam"]
    assert call["ack_transport"] is None
    [write] = cw.merges
    assert write[_TARGETS]["dept:aftersales"] == _AT
    assert write[_TARGETS]["dealer:petaling_jaya"] == _AT
    assert set(write[_TARGETS]) == {"dept:aftersales", "dealer:petaling_jaya", "dealer:shah_alam"}
