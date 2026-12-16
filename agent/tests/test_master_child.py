"""Master and child cases on the agent side: resolving a master resolves its
open children (note, optional one-time customer message, resolve) exactly
once each, a child the customer reopens is unlinked and becomes a normal
case, a child gets no survey, and a child's `escalate` label emails nobody."""

import asyncio
import hashlib
import hmac
import json
import time
from collections import Counter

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
        # conversation id -> how many of its next resolves fail with a 500
        self.failing_toggles = Counter()
        self.attrs_fail = False
        respx.post(f"{API}/conversations/filter").mock(side_effect=self._filter)
        respx.get(url__regex=rf"{API}/conversations/\d+$").mock(side_effect=self._get)
        respx.post(url__regex=rf"{API}/conversations/\d+/messages$").mock(
            side_effect=self._message
        )
        respx.post(url__regex=rf"{API}/conversations/\d+/toggle_status$").mock(
            side_effect=self._toggle
        )
        respx.post(url__regex=rf"{API}/conversations/\d+/custom_attributes$").mock(
            side_effect=self._attrs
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
        if self.failing_toggles[conv_id]:
            self.failing_toggles[conv_id] -= 1
            self.writes.append(("toggle_failed", conv_id))
            return httpx.Response(500)
        self.writes.append(("toggle", conv_id, json.loads(request.content)["status"]))
        self.convs[conv_id]["status"] = "resolved"
        return httpx.Response(200, json={})

    def _attrs(self, request):
        conv_id = self._id(request)
        if self.attrs_fail:
            return httpx.Response(500)
        attrs = json.loads(request.content)["custom_attributes"]
        self.writes.append(("attrs", conv_id, attrs))
        self.convs[conv_id]["custom_attributes"] = attrs
        return httpx.Response(200, json={"custom_attributes": attrs})

    def per_child(self, kind, content=None):
        """How many writes of one kind each conversation got."""
        return Counter(
            w[1] for w in self.writes if w[0] == kind and (content is None or w[2] == content)
        )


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


CLOSED_300 = "Closed with master case #300."
# One note and one resolve for each open, pending and snoozed child; nothing
# at all for the child that was already resolved (339).
ONCE_EACH = {336: 1, 337: 1, 338: 1}


def _master_with_every_kind_of_child():
    return [
        _conv(300, status="resolved"),
        _conv(336, master=300),
        _conv(337, status="pending", master=300),
        _conv(338, status="snoozed", master=300),
        _conv(339, status="resolved", master=300),
    ]


def _slow_reads(monkeypatch):
    """Every live read of a conversation takes a moment, as a real HTTP call
    does, so two runs started together both read every child before either
    of them writes: the window the per-child claim has to close."""
    client = master_child.get_chatwoot_client()
    read = client.get_conversation

    async def _slow(conversation_id):
        conv = await read(conversation_id)
        await asyncio.sleep(0.05)
        return conv

    monkeypatch.setattr(client, "get_conversation", _slow)


@respx.mock
async def test_the_same_resolve_twice_closes_each_child_once(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot(_master_with_every_kind_of_child())
    payload = _resolved(300)

    await master_child.maybe_close_children(payload)
    await master_child.maybe_close_children(payload)

    assert cw.per_child("message", CLOSED_300) == ONCE_EACH
    assert cw.per_child("toggle") == ONCE_EACH
    assert all(w[1] != 339 for w in cw.writes)


@respx.mock
async def test_two_concurrent_runs_of_one_resolve_close_each_child_once(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot(_master_with_every_kind_of_child())
    _slow_reads(monkeypatch)
    payload = _resolved(300)

    await asyncio.gather(
        master_child.maybe_close_children(payload),
        master_child.maybe_close_children(dict(payload)),
    )

    assert cw.per_child("message", CLOSED_300) == ONCE_EACH
    assert cw.per_child("toggle") == ONCE_EACH
    assert all(w[1] != 339 for w in cw.writes)


@respx.mock
async def test_a_child_whose_resolve_failed_is_closed_by_the_next_resolve(monkeypatch):
    """A failed close gives its claim back: the next resolve of the master
    closes the child instead of finding it already claimed."""
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300)])
    cw.failing_toggles[336] = 1
    await master_child.maybe_close_children(_resolved(300))
    assert cw.per_child("toggle_failed") == {336: 1}
    assert cw.per_child("toggle") == {}

    await master_child.maybe_close_children(_resolved(300))
    assert cw.per_child("toggle") == {336: 1}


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
    # The same resolve delivered again tells nobody anything twice.
    cw.writes.clear()
    await master_child.maybe_close_children(_resolved(300))
    assert cw.writes == []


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


# --- a reopened child is unlinked --------------------------------------------

CHILD_REOPENED = (
    "Reopened by the customer — now handled as its own case (was under master case #300)."
)
MASTER_TOLD = "Child case #336 was reopened by the customer and is now handled on its own."


def _status_event(
    conv_id=336,
    *,
    status="open",
    previous="resolved",
    master=300,
    event="conversation_status_changed",
):
    """A Chatwoot status event for a conversation: `conversation_updated`
    carries the same `changed_attributes` shape for a status change."""
    return {
        "event": event,
        "id": conv_id,
        "status": status,
        "custom_attributes": {"master_case_id": master} if master is not None else {},
        "changed_attributes": [
            {"status": {"previous_value": previous, "current_value": status}}
        ],
    }


@respx.mock
async def test_a_reopened_child_is_unlinked_and_treated_as_a_normal_case(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300)])
    cw.convs[336]["custom_attributes"]["case_category"] = "Aftersales"

    await master_child.maybe_unlink_reopened_child(_status_event())

    assert cw.writes == [
        # Only the link goes; every other attribute stays.
        ("attrs", 336, {"master_case_id": None, "case_category": "Aftersales"}),
        ("message", 336, CHILD_REOPENED, True),
        ("message", 300, MASTER_TOLD, True),
    ]
    after = cw.convs[336]
    assert master_child.master_of(after) is None
    assert master_child.is_child(after) is False

    # From now on it is a normal case: its escalate label emails again ...
    seen = []

    async def _notify(conversation_id, labels, payload):
        seen.append(conversation_id)

    monkeypatch.setattr(sync, "_maybe_notify_escalation", _notify)
    await sync.maybe_escalate({**after, "labels": ["escalate"]})
    assert seen == [336]

    # ... its next resolve goes down the survey path, not a child's quiet close ...
    monkeypatch.setattr(get_settings(), "lifecycle_survey_enabled", True)
    survey_path = []

    async def _never_quiet(_conversation_id):
        raise AssertionError("a reopened child is no longer closed as a child")

    async def _state(conversation_id):
        survey_path.append(conversation_id)
        return lifecycle.CLOSED  # stop there: the path taken is the point

    monkeypatch.setattr(lifecycle, "_close_quietly", _never_quiet)
    monkeypatch.setattr(lifecycle.lifecycle_store, "get_state", _state)
    await lifecycle.on_human_resolved({**after, "status": "resolved"})
    assert survey_path == [336]

    # ... and the master resolving again leaves it alone.
    cw.writes.clear()
    await master_child.maybe_close_children(_resolved(300))
    assert cw.writes == []


@respx.mock
async def test_a_child_reopened_to_pending_is_unlinked_too(monkeypatch):
    """A bot inbox reopens to pending, not open: the same reopen."""
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, status="pending", master=300)])
    await master_child.maybe_unlink_reopened_child(_status_event(status="pending"))
    assert cw.convs[336]["custom_attributes"] == {"master_case_id": None}
    assert cw.per_child("message") == {336: 1, 300: 1}


@respx.mock
async def test_the_cascades_own_resolve_does_not_trigger_the_unlink(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300)])
    await master_child.maybe_close_children(_resolved(300))
    cascade = list(cw.writes)

    # The child's own events from that resolve (open -> resolved), on both
    # webhook events Chatwoot sends for it, change nothing.
    for event in ("conversation_status_changed", "conversation_updated"):
        await master_child.maybe_unlink_reopened_child(
            _status_event(status="resolved", previous="open", event=event)
        )

    assert cw.writes == cascade
    assert master_child.master_of(cw.convs[336]) == 300


@respx.mock
async def test_moves_that_are_not_a_reopen_change_nothing(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300), _conv(336, master=300)])
    for event in (
        _status_event(status="open", previous="pending"),  # never resolved
        _status_event(status="pending", previous="open"),
        _status_event(status="snoozed", previous="resolved"),
        {**_status_event(), "changed_attributes": None},  # cannot tell
        _status_event(master=None),  # not a child
    ):
        await master_child.maybe_unlink_reopened_child(event)
    assert cw.writes == []


@respx.mock
async def test_a_reopen_with_the_flag_off_changes_nothing(monkeypatch):
    monkeypatch.setattr(get_settings(), "master_child_cases_enabled", False)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300)])
    await master_child.maybe_unlink_reopened_child(_status_event())
    assert cw.writes == []


@respx.mock
async def test_a_reopened_child_linked_elsewhere_meanwhile_is_left_alone(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=290)])
    await master_child.maybe_unlink_reopened_child(_status_event())
    assert cw.writes == []


@respx.mock
async def test_both_events_of_one_reopen_unlink_once(monkeypatch):
    """Chatwoot sends conversation_status_changed AND conversation_updated for
    one reopen, near-simultaneously: one unlink, one note on each case."""
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300)])
    _slow_reads(monkeypatch)
    await asyncio.gather(
        master_child.maybe_unlink_reopened_child(_status_event()),
        master_child.maybe_unlink_reopened_child(_status_event(event="conversation_updated")),
    )
    assert cw.per_child("attrs") == {336: 1}
    assert cw.per_child("message", CHILD_REOPENED) == {336: 1}
    assert cw.per_child("message", MASTER_TOLD) == {300: 1}


@respx.mock
async def test_a_child_relinked_after_its_reopen_closes_with_its_master_again(monkeypatch):
    """The unlink gives back the child's claims, so a new link is a new link:
    the master's next resolve closes the child and tells its customer."""
    _enable(monkeypatch, notify=True)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300)])
    await master_child.maybe_close_children(_resolved(300))

    cw.convs[336]["status"] = "open"  # the customer wrote again
    await master_child.maybe_unlink_reopened_child(_status_event())
    cw.convs[336]["custom_attributes"]["master_case_id"] = 300  # an agent relinks it
    cw.writes.clear()

    await master_child.maybe_close_children(_resolved(300))
    assert cw.writes == [
        ("message", 336, CLOSED_300, True),
        ("message", 336, "Your request has been resolved under case #300.", False),
        ("toggle", 336, "resolved"),
    ]


@respx.mock
async def test_a_failed_unlink_posts_no_note(monkeypatch):
    _enable(monkeypatch)
    cw = _Chatwoot([_conv(300, status="resolved"), _conv(336, master=300)])
    cw.attrs_fail = True
    await master_child.maybe_unlink_reopened_child(_status_event())  # must not raise
    assert [w for w in cw.writes if w[0] == "message"] == []
    assert master_child.master_of(cw.convs[336]) == 300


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


async def _post_reopen(monkeypatch, enabled, event, status, delivery):
    monkeypatch.setattr(get_settings(), "master_child_cases_enabled", enabled)
    monkeypatch.setattr(get_settings(), "lifecycle_enabled", False)
    monkeypatch.setattr(get_settings(), "duplicate_detection_enabled", False)
    seen = []

    async def _fake(payload):
        seen.append(payload["event"])

    async def _quiet(_payload):
        return None

    monkeypatch.setattr(master_child, "maybe_unlink_reopened_child", _fake)
    for name in (
        "maybe_escalate",
        "maybe_stamp_dealer_escalation",
        "maybe_validate_follow_up_date",
        "record_conversation_status",
    ):
        monkeypatch.setattr(sync, name, _quiet)
    body = json.dumps(_status_event(status=status, event=event))
    headers = {**_signed(body.encode()), "X-Chatwoot-Delivery": delivery}
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://t") as c:
        res = await c.post("/webhooks/chatwoot", content=body.encode(), headers=headers)
    assert res.status_code == 200
    return seen


async def test_a_reopen_is_checked_for_an_unlink_on_both_events(monkeypatch):
    assert await _post_reopen(
        monkeypatch, True, "conversation_status_changed", "open", "mc-4"
    ) == ["conversation_status_changed"]
    assert await _post_reopen(
        monkeypatch, True, "conversation_updated", "pending", "mc-5"
    ) == ["conversation_updated"]


async def test_no_unlink_check_with_the_flag_off_or_on_a_resolve(monkeypatch):
    assert await _post_reopen(monkeypatch, False, "conversation_updated", "open", "mc-6") == []
    assert await _post_reopen(
        monkeypatch, True, "conversation_updated", "resolved", "mc-7"
    ) == []
