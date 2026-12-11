"""Master and child cases on the agent side: resolving a master resolves its
open children (note, optional one-time customer message, resolve), a child
gets no survey, and a child's `escalate` label emails nobody."""

import hashlib
import hmac
import json
import time

import httpx
import respx
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.main import create_app
from app.services import lifecycle, master_child, sync

CHATWOOT = "http://chatwoot-rails:3000"
API = f"{CHATWOOT}/api/v1/accounts/1"


def _enable(monkeypatch, notify=False):
    monkeypatch.setattr(get_settings(), "master_child_cases_enabled", True)
    monkeypatch.setattr(get_settings(), "master_child_notify_customer_enabled", notify)


def _conv(conv_id, status="open", master=None, extra=None):
    attrs = {"master_case_id": master} if master is not None else {}
    return {
        "id": conv_id,
        "status": status,
        "custom_attributes": attrs,
        "additional_attributes": extra or {},
    }


def _resolved(conv_id=300, attrs=None):
    return {
        "event": "conversation_status_changed",
        "id": conv_id,
        "status": "resolved",
        "custom_attributes": attrs or {},
    }


class _Chatwoot:
    """Routes for one master and its children; records every write in order."""

    def __init__(self, convs):
        self.convs = {c["id"]: c for c in convs}
        self.writes = []
        self.filter_bodies = []
        # conversation id -> the response its live GET gives instead
        self.live = {}
        respx.post(f"{API}/conversations/filter").mock(side_effect=self._filter)
        respx.get(url__regex=rf"{API}/conversations/\d+$").mock(side_effect=self._get)
        respx.post(url__regex=rf"{API}/conversations/\d+/messages$").mock(
            side_effect=self._message
        )
        respx.post(url__regex=rf"{API}/conversations/\d+/toggle_status$").mock(
            side_effect=self._toggle
        )

    @staticmethod
    def _id(request):
        return int(str(request.url.path).split("/conversations/")[1].split("/")[0])

    def _filter(self, request):
        body = json.loads(request.content)
        self.filter_bodies.append((body, request.url.params.get("page")))
        wanted = body["payload"][0]["values"][0]
        hits = [
            c
            for c in self.convs.values()
            if c["custom_attributes"].get("master_case_id") == wanted
        ]
        return httpx.Response(200, json={"payload": hits})

    def _get(self, request):
        if self._id(request) in self.live:
            return self.live[self._id(request)]
        conv = self.convs.get(self._id(request))
        return httpx.Response(200, json=conv) if conv else httpx.Response(404)

    def _message(self, request):
        body = json.loads(request.content)
        self.writes.append(("message", self._id(request), body["content"], body["private"]))
        return httpx.Response(200, json={"id": 1})

    def _toggle(self, request):
        conv_id = self._id(request)
        self.writes.append(("toggle", conv_id, json.loads(request.content)["status"]))
        self.convs[conv_id]["status"] = "resolved"
        return httpx.Response(200, json={})


@respx.mock
async def test_resolving_a_master_closes_each_open_child_with_a_note(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot(
        [
            _conv(300, status="resolved"),
            _conv(336, master=300),
            _conv(337, status="pending", master=300),
            _conv(338, status="resolved", master=300),
            _conv(339, master=999),
        ]
    )
    await master_child.maybe_close_children(_resolved(300))

    assert cw.writes == [
        ("message", 336, "Closed with master case #300.", True),
        ("toggle", 336, "resolved"),
        ("message", 337, "Closed with master case #300.", True),
        ("toggle", 337, "resolved"),
    ]
    body, page = cw.filter_bodies[0]
    assert body["payload"][0]["attribute_key"] == "master_case_id"
    assert body["payload"][0]["values"] == [300]
    assert page == "1"


@respx.mock
async def test_the_customer_hears_once_when_the_flag_is_on(monkeypatch):
    _enable(monkeypatch, notify=True)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300)])
    await master_child.maybe_close_children(_resolved(300))

    assert cw.writes == [
        ("message", 336, "Closed with master case #300.", True),
        ("message", 336, "Your request has been resolved under case #300.", False),
        ("toggle", 336, "resolved"),
    ]
    # The child is reopened by the customer, then the master is resolved again:
    # the child is closed again, but the customer is not told a second time.
    cw.convs[336]["status"] = "open"
    cw.writes.clear()
    await master_child.maybe_close_children(_resolved(300))
    assert [w for w in cw.writes if w[0] == "message" and w[3] is False] == []
    assert ("toggle", 336, "resolved") in cw.writes


@respx.mock
async def test_a_phone_call_child_gets_no_customer_message(monkeypatch):
    _enable(monkeypatch, notify=True)
    cw = _Chatwoot(
        [
            _conv(300, status="resolved"),
            _conv(336, master=300, extra={"session_id": "phone-CA123"}),
        ]
    )
    await master_child.maybe_close_children(_resolved(300))
    assert [w for w in cw.writes if w[0] == "message"] == [
        ("message", 336, "Closed with master case #300.", True)
    ]


@respx.mock
async def test_a_child_unlinked_meanwhile_is_left_alone(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300)])
    # The filter still lists it, but the live conversation no longer has the link.
    cw.live[336] = httpx.Response(200, json=_conv(336))
    await master_child.maybe_close_children(_resolved(300))
    assert cw.writes == []


@respx.mock
async def test_a_child_resolving_does_not_look_for_children(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(336, status="resolved", master=300)])
    await master_child.maybe_close_children(_resolved(336, {"master_case_id": 300}))
    assert cw.filter_bodies == []


@respx.mock
async def test_a_failed_child_does_not_stop_the_next(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300), _conv(337, master=300)])
    cw.live[336] = httpx.Response(500)
    await master_child.maybe_close_children(_resolved(300))
    assert ("toggle", 337, "resolved") in cw.writes
    assert all(w[1] != 336 for w in cw.writes)


@respx.mock
async def test_children_that_cannot_be_listed_are_logged_not_raised(monkeypatch):
    _enable(monkeypatch)
    respx.post(f"{API}/conversations/filter").mock(return_value=httpx.Response(422))
    await master_child.maybe_close_children(_resolved(300))  # must not raise


@respx.mock
async def test_flag_off_makes_no_call(monkeypatch):
    monkeypatch.setattr(get_settings(), "master_child_cases_enabled", False)
    route = respx.post(f"{API}/conversations/filter")
    await master_child.maybe_close_children(_resolved(300))
    assert not route.called


@respx.mock
async def test_children_are_paged(monkeypatch):
    _enable(monkeypatch)
    page1 = [_conv(n, master=300) for n in range(1, 26)]
    calls = []

    def _filter(request):
        page = request.url.params.get("page")
        calls.append(page)
        return httpx.Response(200, json={"payload": page1 if page == "1" else []})

    respx.post(f"{API}/conversations/filter").mock(side_effect=_filter)
    children = await master_child._find_children(
        master_child.get_chatwoot_client(), 300
    )
    assert [c["id"] for c in children] == list(range(1, 26))
    assert calls == ["1", "2"]


def test_case_id_reads_editable_values():
    assert master_child.case_id(300) == 300
    assert master_child.case_id("#300") == 300
    assert master_child.case_id(300.0) == 300
    assert master_child.case_id(True) is None
    assert master_child.case_id("x") is None
    assert master_child.case_id(None) is None


# --- a child gets no survey and emails nobody --------------------------------


async def test_a_resolved_child_gets_no_survey(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(get_settings(), "lifecycle_survey_enabled", True)
    closed = []

    async def _close(conversation_id):
        closed.append(conversation_id)

    async def _never(*_a, **_k):
        raise AssertionError("no survey for a child")

    monkeypatch.setattr(lifecycle, "_close_quietly", _close)
    monkeypatch.setattr(lifecycle.lifecycle_store, "get_state", _never)
    await lifecycle.on_human_resolved(_resolved(336, {"master_case_id": 300}))
    assert closed == [336]


async def test_a_childs_escalate_label_emails_nobody(monkeypatch):
    _enable(monkeypatch)

    async def _never(*_a, **_k):
        raise AssertionError("a child is escalated on its master")

    monkeypatch.setattr(sync, "_maybe_notify_escalation", _never)
    await sync.maybe_escalate(
        {"id": 336, "labels": ["escalate"], "custom_attributes": {"master_case_id": 300}}
    )


async def test_with_the_flag_off_a_master_case_id_changes_nothing(monkeypatch):
    monkeypatch.setattr(get_settings(), "master_child_cases_enabled", False)
    seen = []

    async def _notify(conversation_id, labels, payload):
        seen.append(conversation_id)

    monkeypatch.setattr(sync, "_maybe_notify_escalation", _notify)
    await sync.maybe_escalate(
        {"id": 336, "labels": ["escalate"], "custom_attributes": {"master_case_id": 300}}
    )
    assert seen == [336]


# --- webhook dispatch --------------------------------------------------------


def _signed(body):
    stamp = str(int(time.time()))
    mac = hmac.new(b"test-chatwoot-webhook-secret", f"{stamp}.".encode() + body, hashlib.sha256)
    return {
        "X-Chatwoot-Signature": f"sha256={mac.hexdigest()}",
        "X-Chatwoot-Timestamp": stamp,
        "Content-Type": "application/json",
    }


async def _post_status(monkeypatch, enabled, status, delivery):
    monkeypatch.setattr(get_settings(), "master_child_cases_enabled", enabled)
    monkeypatch.setattr(get_settings(), "lifecycle_enabled", False)
    seen = []

    async def _fake(payload):
        seen.append(payload["id"])

    monkeypatch.setattr(master_child, "maybe_close_children", _fake)
    body = json.dumps({"event": "conversation_status_changed", "id": 300, "status": status})
    headers = {**_signed(body.encode()), "X-Chatwoot-Delivery": delivery}
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://t") as c:
        res = await c.post("/webhooks/chatwoot", content=body.encode(), headers=headers)
    assert res.status_code == 200
    return seen


async def test_a_resolve_is_dispatched_with_the_flag_on(monkeypatch):
    assert await _post_status(monkeypatch, True, "resolved", "mc-1") == [300]


async def test_nothing_is_dispatched_with_the_flag_off(monkeypatch):
    assert await _post_status(monkeypatch, False, "resolved", "mc-2") == []


async def test_a_reopen_is_not_dispatched(monkeypatch):
    assert await _post_status(monkeypatch, True, "open", "mc-3") == []
