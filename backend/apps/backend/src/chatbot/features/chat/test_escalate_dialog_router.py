"""The Escalate dialog API: who is offered, who is emailed, and what is
recorded on the conversation, in which order.

The fakes record every Chatwoot side effect in ONE ordered list, so the tests
can pin the order the label echo depends on (targets written before any label)
as well as the effects themselves. The notifier fake yields once mid-send, so
two requests that are not serialised really do interleave.
"""

from __future__ import annotations

import asyncio
import copy
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.authz.data_scope import Scope
from chatbot.features.chat.case_notes import read_note
from chatbot.features.chat.escalate_dialog_router import build_escalate_dialog_router
from chatbot.features.chat.escalation_targets import TARGETS_ATTR, keys_for
from chatbot.features.chat.pic_store import DealerRecord, PicRecord
from chatbot.platform.config import Settings

_AUTH = {
    "x-chatwoot-access-token": "tok",
    "x-chatwoot-client": "cli",
    "x-chatwoot-uid": "agent@proton.local",
}
_URL = "/escalation/dialog/335"
_AT = "2026-12-10T01:12:00+00:00"
_ACK_ATTR = "escalation_customer_ack_at"


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "rbac_enabled": True,
        "escalate_dialog_enabled": True,
        "escalation_attachment_budget_bytes": 5_000_000,
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


def _conv(
    *,
    channel: str = "Channel::Whatsapp",
    attrs: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": 335,
        "inbox_id": 4,
        "meta": {
            "channel": channel,
            "sender": {"id": 77, "name": "Ahmad", "email": "ahmad@customer.example"},
        },
        "custom_attributes": {
            "vehicle_model": "Proton X50",
            "vehicle_plate": "dmo1101",
            **(attrs or {}),
        },
        "additional_attributes": extra or {},
        "labels": list(labels or []),
    }


_MESSAGES = [
    {
        "id": 1,
        "message_type": 0,
        "content": "My dashboard light is on",
        "created_at": 1765328400,
        "sender": {"name": "Ahmad"},
        "attachments": [
            {
                "file_type": "image",
                "content_type": "image/jpeg",
                "data_url": "https://storage.example/blobs/dashboard.jpg",
                "file_size": 1200000,
            }
        ],
    }
]


class FakeChatwoot:
    """Stateful Chatwoot: merges really change the conversation, so a second
    request sees what the first one recorded."""

    def __init__(self, conv: dict[str, Any], *, merge_lands: bool = True) -> None:
        self.conv = conv
        self.messages = copy.deepcopy(_MESSAGES)
        self.agents = [{"id": 3, "name": "Other"}, {"id": 17, "name": "Yuda"}]
        self.merge_lands = merge_lands
        self.calls: list[tuple[Any, ...]] = []
        self.notes: list[str] = []
        self.posts: list[tuple[str, str, Any]] = []

    async def request(self, method: str, path: str, payload: Any = None, **_: Any) -> Any:
        self.calls.append(("request", method, path))
        if method != "GET":
            self.posts.append((method, path, copy.deepcopy(payload)))
            return {}
        if path == "/conversations/335":
            return copy.deepcopy(self.conv)
        if path.startswith("/conversations/335/messages"):
            return {"payload": [] if "before=" in path else copy.deepcopy(self.messages)}
        if path == "/agents":
            return copy.deepcopy(self.agents)
        return None

    async def merge(self, conv_id: str, attrs: dict[str, Any]) -> None:
        self.calls.append(("merge", conv_id, copy.deepcopy(attrs)))
        if self.merge_lands:
            self.conv["custom_attributes"].update(copy.deepcopy(attrs))

    async def add_label(self, conv_id: str, label: str) -> None:
        self.calls.append(("label", conv_id, label))
        if label not in self.conv["labels"]:
            self.conv["labels"].append(label)

    async def note(self, conv_id: str, text: str) -> None:
        self.calls.append(("note", conv_id, text))
        self.notes.append(text)

    def writes(self) -> list[tuple[Any, ...]]:
        return [c for c in self.calls if c[0] in ("merge", "label", "note")]

    def labels_added(self) -> list[str]:
        return [c[2] for c in self.calls if c[0] == "label"]


class FakeNotifier:
    def __init__(self, fail: set[str] | None = None, *, pause: float = 0.0) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail or set()
        self.pause = pause
        self.routes: dict[str, list[str]] = {
            "dept:aftersales": ["pic@p.example", "picc@p.example"],
            "dealer:pj": ["pj@d.example"],
        }

    async def notify_targets(self, **kwargs: Any) -> dict[str, bool]:
        self.calls.append(kwargs)
        # Suspend mid-send, as SMTP does: an unserialised second request
        # reads the conversation right here, before this round records it.
        await asyncio.sleep(self.pause)
        keys = keys_for(kwargs["departments"], kwargs["dealers"])
        sent_to = kwargs.get("sent_to")
        if sent_to is not None:
            for k in keys:
                if k not in self.fail:
                    sent_to[k] = self.routes.get(k, [])
        return {k: k not in self.fail for k in keys}


class FakePicStore:
    def __init__(self, records: list[PicRecord]) -> None:
        self.records = records

    async def list_all(self) -> list[PicRecord]:
        return list(self.records)


class FakeDealerStore:
    def __init__(self, records: list[DealerRecord]) -> None:
        self.records = records

    async def list_all(self) -> list[DealerRecord]:
        return list(self.records)


def _pics() -> FakePicStore:
    return FakePicStore(
        [
            PicRecord("pre_sales", "Priya", "priya@proton.example", ""),
            PicRecord("aftersales", "Aina", "aina@proton.example", ""),
            PicRecord("sales", "Sam", "", "+60123"),  # no email: not offered
        ]
    )


def _dealers() -> FakeDealerStore:
    return FakeDealerStore(
        [
            DealerRecord("shah_alam", ["sa@dealer.example"]),
            DealerRecord("petaling_jaya", ["pj@dealer.example"]),
            DealerRecord("ampang", []),  # no email: not offered
            DealerRecord("bangsar", ["bangsar@dealer.example"]),
        ]
    )


def _app(
    cw: FakeChatwoot,
    notifier: FakeNotifier,
    settings: Settings | None = None,
    *,
    perms: frozenset[str] = frozenset({"cases.manage"}),
    pic_store: Any = "default",
    dealer_store: Any = "default",
    scope: Scope | None = None,
    customer_dealer_store: Any = None,
) -> FastAPI:
    validator = AsyncMock()
    validator.resolve_identity.return_value = (17, False)
    repo = AsyncMock()
    repo.permissions_for_user.return_value = set(perms)
    # Read only with DATA_SCOPED_RBAC_ENABLED on.
    repo.effective_scope.return_value = scope or Scope()
    app = FastAPI()
    app.include_router(
        build_escalate_dialog_router(
            notifier=notifier,  # type: ignore[arg-type]
            chatwoot_request=cw.request,
            settings=settings or _settings(),
            pic_store=_pics() if pic_store == "default" else pic_store,
            dealer_store=_dealers() if dealer_store == "default" else dealer_store,
            customer_dealer_store=customer_dealer_store,
            merge_attributes=cw.merge,
            add_label=cw.add_label,
            post_private_note=cw.note,
            repo=repo,
            validator=validator,
        )
    )
    return app


def _client(cw: FakeChatwoot, notifier: FakeNotifier, **kw: Any) -> TestClient:
    return TestClient(_app(cw, notifier, **kw))


def _post(client: TestClient, **body: Any) -> httpx.Response:
    return client.post(_URL, json=body, headers=_AUTH)


# --- GET: the dialog's state -------------------------------------------------


def test_state_lists_departments_with_pic_and_dealers_with_email() -> None:
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    res = _client(cw, notifier).get(_URL, headers=_AUTH)

    assert res.status_code == 200
    assert res.json() == {
        "case_no": "335",
        "customer": {"name": "Ahmad", "vehicle": "Proton X50 · DMO 1101", "channel": "WhatsApp"},
        "departments": [
            {"key": "aftersales", "name": "Aftersales"},
            {"key": "pre_sales", "name": "Pre-sales"},
        ],
        "dealers": [
            {"key": "bangsar", "name": "Bangsar"},
            {"key": "petaling_jaya", "name": "Petaling Jaya"},
            {"key": "shah_alam", "name": "Shah Alam"},
        ],
        "suggested_department": None,
        "suggested_dealer": None,
        "suggested_dealer_source": None,
        "customer_dealer": None,
        "notified": [],
        "attachments": [{"name": "dashboard.jpg", "size": 1200000}],
        "first_escalation": True,
    }
    # Opening the dialog sends nothing and writes nothing.
    assert notifier.calls == []
    assert cw.writes() == []
    assert all(c[1] == "GET" for c in cw.calls)


def test_state_offers_no_attachment_when_the_budget_is_zero() -> None:
    """A zero budget means the notifier attaches nothing, so the dialog must
    not offer a photo it will not send."""
    cw = FakeChatwoot(_conv())
    res = _client(cw, FakeNotifier(), settings=_settings(escalation_attachment_budget_bytes=0)).get(
        _URL, headers=_AUTH
    )
    assert res.json()["attachments"] == []


def test_state_with_no_stores_offers_nobody() -> None:
    """R6: a tenant without the routing stores gets empty lists, not a 500."""
    cw = FakeChatwoot(_conv())
    res = _client(cw, FakeNotifier(), pic_store=None, dealer_store=None).get(_URL, headers=_AUTH)
    assert res.status_code == 200
    assert res.json()["departments"] == []
    assert res.json()["dealers"] == []


def test_state_marks_suggested_department_and_customer_dealer() -> None:
    cw = FakeChatwoot(
        _conv(attrs={"suggested_department": "aftersales", "caller_dealer": "shah_alam"})
    )
    body = _client(cw, FakeNotifier()).get(_URL, headers=_AUTH).json()

    assert body["suggested_department"] == "aftersales"
    assert body["customer_dealer"] == "shah_alam"
    # The customer's own dealer leads the list; the rest stay sorted by name.
    assert [d["key"] for d in body["dealers"]] == ["shah_alam", "bangsar", "petaling_jaya"]


def test_state_drops_a_suggestion_or_dealer_nobody_can_be_emailed_at() -> None:
    cw = FakeChatwoot(_conv(attrs={"suggested_department": "sales", "caller_dealer": "ampang"}))
    body = _client(cw, FakeNotifier()).get(_URL, headers=_AUTH).json()
    assert body["suggested_department"] is None
    assert body["customer_dealer"] is None


def test_state_returns_the_ai_suggested_dealer_only_when_it_is_an_option() -> None:
    """MOM #20: the AI's ``suggested_dealer`` attribute, mirrored like
    ``suggested_department`` -- null unless it is one of the dealer options."""
    cw = FakeChatwoot(_conv(attrs={"suggested_dealer": "Bangsar"}))
    body = _client(cw, FakeNotifier()).get(_URL, headers=_AUTH).json()
    assert body["suggested_dealer"] == "bangsar"

    for unknown in ("ampang", "nowhere", "", None):  # no email / not configured / blank
        cw = FakeChatwoot(_conv(attrs={"suggested_dealer": unknown}))
        body = _client(cw, FakeNotifier()).get(_URL, headers=_AUTH).json()
        assert body["suggested_dealer"] is None


def test_state_reports_notified_targets() -> None:
    cw = FakeChatwoot(
        _conv(attrs={TARGETS_ATTR: {"dept:aftersales": _AT}, "escalation_notified_at": _AT})
    )
    body = _client(cw, FakeNotifier()).get(_URL, headers=_AUTH).json()
    assert body["notified"] == [{"key": "dept:aftersales", "name": "Aftersales PIC", "at": _AT}]
    assert body["first_escalation"] is False


def test_state_legacy_stamp_alone_is_not_a_first_escalation() -> None:
    """A case escalated before the targets record existed has only the stamp."""
    cw = FakeChatwoot(_conv(attrs={"escalation_notified_at": _AT}))
    body = _client(cw, FakeNotifier()).get(_URL, headers=_AUTH).json()
    assert body["notified"] == []
    assert body["first_escalation"] is False


def test_state_first_escalation_honours_the_ack_stamp() -> None:
    """R20 on GET too: a round that acknowledged the customer but reached
    nobody must not promise the customer another update."""
    cw = FakeChatwoot(_conv(attrs={_ACK_ATTR: _AT}))
    body = _client(cw, FakeNotifier()).get(_URL, headers=_AUTH).json()
    assert body["notified"] == []
    assert body["first_escalation"] is False


# --- R29: cases escalated without a record -----------------------------------
#
# Escalations from before this deploy, by `escalate` added alone, or by the AI
# write no record. Their dept_/dealer_ labels count as notified when the case
# carries the stamp or the `escalate` label, so the dialog never offers (and
# re-emails) a PIC or dealer the earlier escalation already told.


def test_state_counts_labels_on_a_case_stamped_before_the_record() -> None:
    cw = FakeChatwoot(_conv(attrs={"escalation_notified_at": _AT}, labels=["dept_aftersales"]))
    body = _client(cw, FakeNotifier()).get(_URL, headers=_AUTH).json()
    assert body["notified"] == [{"key": "dept:aftersales", "name": "Aftersales PIC", "at": _AT}]
    assert body["first_escalation"] is False


def test_escalate_never_re_sends_a_label_on_a_case_stamped_before_the_record() -> None:
    cw = FakeChatwoot(_conv(attrs={"escalation_notified_at": _AT}, labels=["dept_aftersales"]))
    notifier = FakeNotifier()
    res = _post(_client(cw, notifier), departments=["aftersales"], dealers=["petaling_jaya"])

    assert res.json() == {
        "sent": [{"key": "dealer:petaling_jaya", "name": "Petaling Jaya dealer", "ok": True}],
        "already": [{"key": "dept:aftersales", "name": "Aftersales PIC", "at": _AT}],
    }
    [call] = notifier.calls
    assert call["departments"] == []
    assert call["dealers"] == ["petaling_jaya"]
    assert call["ack_transport"] is None
    # The first record write seeds the label's PIC, at the stamp's time.
    stored = cw.conv["custom_attributes"][TARGETS_ATTR]
    assert set(stored) == {"dept:aftersales", "dealer:petaling_jaya"}
    assert stored["dept:aftersales"] == _AT


def test_escalate_picking_only_a_pre_record_label_sends_nothing() -> None:
    cw = FakeChatwoot(_conv(attrs={"escalation_notified_at": _AT}, labels=["dept_aftersales"]))
    notifier = FakeNotifier()
    res = _post(_client(cw, notifier), departments=["aftersales"])
    assert res.status_code == 200
    assert res.json()["sent"] == []
    assert notifier.calls == []
    assert cw.writes() == []


def test_state_counts_labels_on_an_escalate_labelled_case_without_a_stamp() -> None:
    """`escalate` added alone, or by the AI: no record, and (the AI) no
    stamp. No time is known, so none is shown."""
    cw = FakeChatwoot(_conv(labels=["escalate", "dept_aftersales"]))
    body = _client(cw, FakeNotifier()).get(_URL, headers=_AUTH).json()
    assert body["notified"] == [{"key": "dept:aftersales", "name": "Aftersales PIC", "at": None}]
    assert body["first_escalation"] is False


def test_escalate_on_an_escalate_labelled_case_sends_only_new_and_never_acks() -> None:
    cw = FakeChatwoot(_conv(labels=["escalate", "dept_aftersales"]))
    notifier = FakeNotifier()
    res = _post(_client(cw, notifier), departments=["aftersales"], dealers=["petaling_jaya"])

    assert res.json()["already"] == [
        {"key": "dept:aftersales", "name": "Aftersales PIC", "at": None}
    ]
    [call] = notifier.calls
    assert call["departments"] == []
    assert call["dealers"] == ["petaling_jaya"]
    # Not a first escalation: the customer was told when it was escalated.
    assert call["ack_transport"] is None
    written = next(c for c in cw.calls if c[0] == "merge")[2]
    # Seeded at this round's time, the time of the stamp it also writes.
    assert written[TARGETS_ATTR]["dept:aftersales"] == written["escalation_notified_at"]
    assert set(written[TARGETS_ATTR]) == {"dept:aftersales", "dealer:petaling_jaya"}
    assert _ACK_ATTR not in written


def test_a_label_without_the_stamp_or_escalate_is_not_notified() -> None:
    """A dept_ label on a case nobody escalated is a category, not a person
    who was told."""
    cw = FakeChatwoot(_conv(labels=["dept_aftersales"]))
    notifier = FakeNotifier()
    client = _client(cw, notifier)
    body = client.get(_URL, headers=_AUTH).json()
    assert body["notified"] == []
    assert body["first_escalation"] is True

    _post(client, departments=["aftersales"])
    [call] = notifier.calls
    assert call["departments"] == ["aftersales"]
    assert call["ack_transport"] == "conversation"


# --- POST: one escalation round ----------------------------------------------


def test_escalate_sends_only_new_targets() -> None:
    cw = FakeChatwoot(
        _conv(attrs={TARGETS_ATTR: {"dept:aftersales": _AT}, "escalation_notified_at": _AT})
    )
    notifier = FakeNotifier()
    res = _post(
        _client(cw, notifier),
        departments=["aftersales"],
        dealers=["petaling_jaya"],
        message="  Please call him today  ",
    )

    assert res.status_code == 200
    assert res.json() == {
        "sent": [{"key": "dealer:petaling_jaya", "name": "Petaling Jaya dealer", "ok": True}],
        "already": [{"key": "dept:aftersales", "name": "Aftersales PIC", "at": _AT}],
    }
    assert len(notifier.calls) == 1
    call = notifier.calls[0]
    assert call["departments"] == []
    assert call["dealers"] == ["petaling_jaya"]
    assert call["customer_subject"] == "Update on your case (#335)"
    assert call["audit_ctx"] == {
        "actor_name": "Yuda",
        "actor_user_id": 17,
        "actor_source": "escalate_dialog",
    }
    assert call["attach_files"] is True
    assert call["content"].conv_id == "335"
    assert call["content"].agent_name == "Yuda"
    assert call["content"].agent_message == "Please call him today"
    stored = cw.conv["custom_attributes"][TARGETS_ATTR]
    assert set(stored) == {"dept:aftersales", "dealer:petaling_jaya"}
    assert stored["dept:aftersales"] == _AT  # the earlier record is kept as it was


def test_escalate_without_a_known_agent_or_message() -> None:
    cw = FakeChatwoot(_conv())
    cw.agents = []
    notifier = FakeNotifier()
    _post(_client(cw, notifier), departments=["aftersales"], message="   ", attach_files=False)
    call = notifier.calls[0]
    assert call["content"].agent_name is None
    assert call["content"].agent_message is None
    assert call["audit_ctx"]["actor_name"] is None
    assert call["attach_files"] is False


def test_second_escalate_with_same_targets_sends_nothing() -> None:
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    client = _client(cw, notifier)
    first = _post(client, departments=["aftersales"], dealers=["petaling_jaya"])
    assert first.status_code == 200
    writes_after_first = len(cw.writes())

    second = _post(client, departments=["dept_Aftersales"], dealers=["dealer_petaling_jaya"])

    assert second.status_code == 200
    assert second.json()["sent"] == []
    assert [a["key"] for a in second.json()["already"]] == [
        "dept:aftersales",
        "dealer:petaling_jaya",
    ]
    assert len(notifier.calls) == 1
    assert len(cw.writes()) == writes_after_first  # no merge, label or note


def test_targets_written_before_labels() -> None:
    cw = FakeChatwoot(_conv(labels=["vip"]))
    _post(_client(cw, FakeNotifier()), departments=["aftersales"], dealers=["petaling_jaya"])

    merges = [i for i, c in enumerate(cw.calls) if c[0] == "merge"]
    labels = [i for i, c in enumerate(cw.calls) if c[0] == "label"]
    assert len(merges) == 1
    assert labels and merges[0] < labels[0]
    written = cw.calls[merges[0]][2]
    assert set(written[TARGETS_ATTR]) == {"dept:aftersales", "dealer:petaling_jaya"}
    assert written["escalation_notified_at"]
    assert cw.labels_added() == ["dept_aftersales", "dealer_petaling_jaya", "escalate"]


def test_existing_stamp_and_labels_are_not_rewritten() -> None:
    cw = FakeChatwoot(
        _conv(attrs={"escalation_notified_at": _AT}, labels=["escalate", "dept_aftersales"])
    )
    _post(_client(cw, FakeNotifier()), departments=["aftersales"], dealers=["petaling_jaya"])
    merge = next(c for c in cw.calls if c[0] == "merge")
    assert "escalation_notified_at" not in merge[2]
    assert cw.conv["custom_attributes"]["escalation_notified_at"] == _AT
    assert cw.labels_added() == ["dealer_petaling_jaya"]


def test_labels_skipped_when_the_targets_write_did_not_land() -> None:
    """The merge writer swallows Chatwoot errors. A label without the record
    would let the agent's label echo email the same people a second time, so
    the labels wait for the record to be confirmed."""
    cw = FakeChatwoot(_conv(), merge_lands=False)
    res = _post(_client(cw, FakeNotifier()), departments=["aftersales"])
    assert res.status_code == 200
    assert cw.labels_added() == []
    assert len(cw.notes) == 1  # the agent is still told who was emailed


def test_failed_leg_is_not_recorded_as_notified() -> None:
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier(fail={"dealer:petaling_jaya"})
    client = _client(cw, notifier)
    res = _post(client, departments=["aftersales"], dealers=["petaling_jaya"])

    assert res.json()["sent"] == [
        {"key": "dept:aftersales", "name": "Aftersales PIC", "ok": True},
        {"key": "dealer:petaling_jaya", "name": "Petaling Jaya dealer", "ok": False},
    ]
    assert set(cw.conv["custom_attributes"][TARGETS_ATTR]) == {"dept:aftersales"}
    assert "dealer_petaling_jaya" not in cw.labels_added()

    # The next attempt retries only the one who was not reached.
    notifier.fail = set()
    _post(client, departments=["aftersales"], dealers=["petaling_jaya"])
    assert notifier.calls[1]["departments"] == []
    assert notifier.calls[1]["dealers"] == ["petaling_jaya"]


def test_nothing_recorded_when_every_leg_fails() -> None:
    """Nobody was told, so no target and no stamp -- only the fact that the
    customer was acknowledged (see the ack tests below)."""
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier(fail={"dept:aftersales"})
    _post(_client(cw, notifier), departments=["aftersales"])
    assert [c[0] for c in cw.writes()] == ["merge", "note"]
    assert set(cw.calls[-2][2]) == {_ACK_ATTR}
    assert TARGETS_ATTR not in cw.conv["custom_attributes"]
    assert "escalation_notified_at" not in cw.conv["custom_attributes"]
    assert cw.labels_added() == []


def test_ack_is_not_repeated_when_every_leg_failed() -> None:
    """Round 1 acknowledged the customer but reached nobody; the retry is
    still a first escalation for the targets, never for the customer."""
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier(fail={"dept:aftersales"})
    client = _client(cw, notifier)
    _post(client, departments=["aftersales"])
    notifier.fail = set()
    _post(client, departments=["aftersales"])

    assert notifier.calls[0]["ack_transport"] == "conversation"
    assert notifier.calls[1]["ack_transport"] is None
    assert cw.conv["custom_attributes"][_ACK_ATTR]


def test_ack_stamp_written_with_the_targets_before_labels() -> None:
    cw = FakeChatwoot(_conv())
    _post(_client(cw, FakeNotifier()), departments=["aftersales"])
    merge = next(c for c in cw.calls if c[0] == "merge")
    assert set(merge[2]) == {TARGETS_ATTR, "escalation_notified_at", _ACK_ATTR}
    assert merge[2][_ACK_ATTR] == merge[2]["escalation_notified_at"]


@pytest.mark.parametrize(
    ("conv", "body"),
    [
        (_conv(), {"notify_customer": False}),
        (_conv(channel="Channel::Api", attrs={"external_id": "phone-CA123"}), {}),
    ],
)
def test_no_ack_stamp_when_no_ack_was_requested(conv: dict[str, Any], body: dict[str, Any]) -> None:
    cw = FakeChatwoot(conv)
    _post(_client(cw, FakeNotifier()), departments=["aftersales"], **body)
    assert _ACK_ATTR not in cw.conv["custom_attributes"]


@pytest.mark.parametrize(
    ("conv", "expected"),
    [
        (_conv(channel="Channel::Whatsapp"), "conversation"),
        (_conv(channel="Channel::Email"), "email"),
        (_conv(channel="Channel::Api", attrs={"external_id": "phone-CA123"}), "none"),
    ],
)
def test_ack_transport_follows_channel_on_first_escalation_only(
    conv: dict[str, Any], expected: str
) -> None:
    cw = FakeChatwoot(conv)
    notifier = FakeNotifier()
    client = _client(cw, notifier)
    _post(client, departments=["aftersales"])
    _post(client, dealers=["petaling_jaya"])

    assert notifier.calls[0]["ack_transport"] == expected
    assert notifier.calls[1]["ack_transport"] is None  # not the first escalation


def test_no_ack_when_the_agent_unticks_notify_customer() -> None:
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    _post(_client(cw, notifier), departments=["aftersales"], notify_customer=False)
    assert notifier.calls[0]["ack_transport"] is None


def test_private_note_summarises_round() -> None:
    cw = FakeChatwoot(_conv())
    _post(
        _client(cw, FakeNotifier()),
        departments=["aftersales"],
        dealers=["petaling_jaya"],
        message="Please call him today",
    )
    assert cw.notes == [
        "Escalation email sent for case #335 to Aftersales PIC and Petaling Jaya dealer. "
        'Message: "Please call him today". Photo attached.'
    ]
    assert cw.calls[-1][0] == "note"  # the round's last write


def test_private_note_names_failed_targets() -> None:
    cw = FakeChatwoot(_conv())
    _post(
        _client(cw, FakeNotifier(fail={"dealer:petaling_jaya"})),
        departments=["aftersales"],
        dealers=["petaling_jaya"],
        attach_files=False,
    )
    assert cw.notes == [
        "Escalation email sent for case #335 to Aftersales PIC. Not sent to: Petaling Jaya dealer."
    ]


def test_private_note_when_nothing_was_sent() -> None:
    cw = FakeChatwoot(_conv())
    _post(_client(cw, FakeNotifier(fail={"dept:aftersales"})), departments=["aftersales"])
    assert cw.notes == ["Escalation email for case #335 was not sent. Not sent to: Aftersales PIC."]


@pytest.mark.parametrize(
    "body",
    [
        {"departments": ["warranty"]},
        {"departments": ["sales"]},  # configured, but nobody to email
        {"dealers": ["warranty"]},
        {"dealers": ["ampang"]},
    ],
)
def test_unknown_department_is_422(body: dict[str, Any]) -> None:
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    res = _post(_client(cw, notifier), **body)
    assert res.status_code == 422
    name = (body.get("departments") or body.get("dealers"))[0]
    assert name in res.json()["detail"]
    assert notifier.calls == []
    assert cw.calls == []  # refused before Chatwoot is touched


def test_targets_are_422_when_the_stores_are_missing() -> None:
    cw = FakeChatwoot(_conv())
    res = _post(
        _client(cw, FakeNotifier(), pic_store=None, dealer_store=None), departments=["aftersales"]
    )
    assert res.status_code == 422


def test_message_over_2000_chars_is_422() -> None:
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    res = _post(_client(cw, notifier), departments=["aftersales"], message="x" * 2001)
    assert res.status_code == 422
    assert notifier.calls == []


def test_unreadable_conversation_sends_nothing() -> None:
    """Without the conversation there is no way to know who was already
    told, so the round is refused rather than sent blind."""
    cw = FakeChatwoot(_conv())

    async def _down(*_: Any, **__: Any) -> Any:
        return None  # what ChatwootAdapter._request returns on any failure

    cw.request = _down  # type: ignore[method-assign]
    notifier = FakeNotifier()
    client = _client(cw, notifier)
    assert _post(client, departments=["aftersales"]).status_code == 502
    assert client.get(_URL, headers=_AUTH).status_code == 502
    assert notifier.calls == []


async def test_concurrent_escalations_send_once() -> None:
    """Review focus 1: a double click. Each person gets exactly one email."""
    cw = FakeChatwoot(_conv())
    # The pause dwarfs the second request's own path to its read, so without
    # the lock it always reads "nobody notified" while the first is sending.
    notifier = FakeNotifier(pause=0.2)
    transport = httpx.ASGITransport(app=_app(cw, notifier))
    body = {"departments": ["aftersales"], "dealers": ["petaling_jaya"]}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first, second = await asyncio.gather(
            client.post(_URL, json=body, headers=_AUTH),
            client.post(_URL, json=body, headers=_AUTH),
        )

    assert first.status_code == second.status_code == 200
    sent = [k for call in notifier.calls for k in keys_for(call["departments"], call["dealers"])]
    assert sorted(sent) == ["dealer:petaling_jaya", "dept:aftersales"]
    assert sorted(len(r.json()["sent"]) for r in (first, second)) == [0, 2]
    assert len(cw.notes) == 1


def test_requires_cases_manage() -> None:
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    client = _client(cw, notifier, perms=frozenset({"cases.view"}))
    assert client.get(_URL, headers=_AUTH).status_code == 403
    assert _post(client, departments=["aftersales"]).status_code == 403
    # No session at all is a 401, and the shared secret is not a session.
    assert client.get(_URL, headers={"x-api-key": "shared"}).status_code == 401
    assert notifier.calls == []
    assert cw.calls == []


def test_conversation_outside_data_scope_is_404() -> None:
    """Same rule as case_fields_router: an inbox-scoped agent cannot read or
    escalate a case in another inbox, and 404 (not 403) so case ids cannot
    be probed. The conversation sits in inbox 4."""
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    client = _client(
        cw,
        notifier,
        settings=_settings(data_scoped_rbac_enabled=True),
        scope=Scope.build(inbox_ids=[9]),
    )
    get = client.get(_URL, headers=_AUTH)
    post = _post(client, departments=["aftersales"])

    assert (get.status_code, get.json()["detail"]) == (404, "Case not found")
    assert (post.status_code, post.json()["detail"]) == (404, "Case not found")
    assert notifier.calls == []
    assert cw.writes() == []


def test_conversation_inside_data_scope_is_served() -> None:
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    client = _client(
        cw,
        notifier,
        settings=_settings(data_scoped_rbac_enabled=True),
        scope=Scope.build(inbox_ids=[4]),
    )
    assert client.get(_URL, headers=_AUTH).status_code == 200
    assert _post(client, departments=["aftersales"]).json()["sent"][0]["ok"] is True
    assert len(notifier.calls) == 1


def _phone_named_conv() -> dict[str, Any]:
    """A WhatsApp contact nobody renamed: Chatwoot names it by its number."""
    conv = _conv()
    conv["meta"]["sender"]["name"] = "+60123456789"
    return conv


def test_customer_name_masked_for_a_caller_without_pii_view() -> None:
    cw = FakeChatwoot(_phone_named_conv())
    client = _client(cw, FakeNotifier(), settings=_settings(pii_masking_enabled=True))
    name = client.get(_URL, headers=_AUTH).json()["customer"]["name"]
    assert name != "+60123456789"
    assert "•" in name
    assert name.endswith("6789")


def test_customer_name_real_for_a_caller_with_pii_view() -> None:
    cw = FakeChatwoot(_phone_named_conv())
    client = _client(
        cw,
        FakeNotifier(),
        settings=_settings(pii_masking_enabled=True),
        perms=frozenset({"cases.manage", "pii.view"}),
    )
    assert client.get(_URL, headers=_AUTH).json()["customer"]["name"] == "+60123456789"


def test_masking_follows_the_tenant_pii_rules_for_names() -> None:
    """Parity, not a new rule: privacy/pii.py deliberately leaves a real
    person's name and the vehicle readable for masked callers (an agent needs
    both to work the case); only identifier-shaped values are masked."""
    cw = FakeChatwoot(_conv())
    client = _client(cw, FakeNotifier(), settings=_settings(pii_masking_enabled=True))
    customer = client.get(_URL, headers=_AUTH).json()["customer"]
    assert customer == {"name": "Ahmad", "vehicle": "Proton X50 · DMO 1101", "channel": "WhatsApp"}


def test_404_when_flag_off() -> None:
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    client = _client(cw, notifier, settings=_settings(escalate_dialog_enabled=False))
    assert client.get(_URL, headers=_AUTH).status_code == 404
    assert _post(client, departments=["aftersales"]).status_code == 404
    assert client.get(_URL).status_code == 404  # before auth, so nothing leaks
    assert notifier.calls == []
    assert cw.calls == []


# --- Phase 2: the round note is marked with who was emailed -----------------


def _marked_post(cw: FakeChatwoot) -> dict[str, Any]:
    (post,) = [p for p in cw.posts if p[1] == "/conversations/335/messages"]
    assert post[0] == "POST"
    return post[2]


def _round(settings: Settings, *, fail: set[str] | None = None) -> FakeChatwoot:
    cw = FakeChatwoot(_conv())
    res = _post(
        _client(
            cw,
            FakeNotifier(fail),
            settings=settings,
            dealer_store=FakeDealerStore([DealerRecord("pj", ["pj@d.example"])]),
        ),
        departments=["aftersales"],
        dealers=["pj"],
        attach_files=False,
    )
    assert res.status_code == 200
    return cw


def test_escalation_note_is_marked_with_recipients() -> None:
    cw = _round(_settings(team_reply_enabled=True))
    payload = _marked_post(cw)
    assert payload["content"].startswith(
        "[Escalation sent]\nFrom: Yuda\n"
        "Recipients: pic@p.example, picc@p.example\nRecipients: pj@d.example\n\n"
        "Escalation email sent for case #335 to "
    )
    assert payload["private"] is True
    note = read_note(payload)
    assert note is not None
    assert note.groups == (("pic@p.example", "picc@p.example"), ("pj@d.example",))
    assert cw.notes == []  # post_private_note is not used


def test_escalation_note_content_attributes_mode() -> None:
    cw = _round(_settings(team_reply_enabled=True, case_note_marker="content_attributes"))
    payload = _marked_post(cw)
    assert payload["content"].startswith("From: Yuda\nRecipients: ")
    assert payload["content_attributes"] == {
        "proton_kind": "escalation_sent",
        "recipients": ["pic@p.example", "picc@p.example", "pj@d.example"],
    }


def test_failed_leg_is_not_in_note_recipients() -> None:
    cw = _round(_settings(team_reply_enabled=True), fail={"dealer:pj"})
    payload = _marked_post(cw)
    assert payload["content"].count("Recipients:") == 1
    assert "Not sent to: Pj dealer." in payload["content"]


def test_round_note_unchanged_with_team_reply_off() -> None:
    cw = _round(_settings())
    assert len(cw.notes) == 1
    assert cw.notes[0].startswith("Escalation email sent for case #335 to ")
    assert [p for p in cw.posts if p[1] == "/conversations/335/messages"] == []


# --- master and child cases --------------------------------------------------


def test_a_child_case_is_escalated_on_its_master() -> None:
    cw = FakeChatwoot(_conv(attrs={"master_case_id": 300}))
    notifier = FakeNotifier()
    settings = _settings(master_child_cases_enabled=True)
    res = _post(_client(cw, notifier, settings=settings), departments=["aftersales"])
    assert res.status_code == 409
    assert res.json()["detail"] == (
        "Case #335 is handled under master case #300. Escalate the master case instead."
    )
    assert notifier.calls == []
    assert cw.writes() == []


def test_a_reopened_child_the_agent_unlinked_escalates_like_any_case() -> None:
    """A child the customer reopened has its master_case_id cleared to null by
    the agent (master_child.maybe_unlink_reopened_child): no 409 any more."""
    cw = FakeChatwoot(_conv(attrs={"master_case_id": None}))
    notifier = FakeNotifier()
    settings = _settings(master_child_cases_enabled=True)
    res = _post(_client(cw, notifier, settings=settings), departments=["aftersales"])
    assert res.status_code == 200
    assert [s["key"] for s in res.json()["sent"]] == ["dept:aftersales"]
    assert len(notifier.calls) == 1


# --- Task 17: the customer-to-dealer mapping fills a missing AI suggestion ----


class FakeCustomerDealerStore:
    def __init__(self, found: str | None = None, *, boom: bool = False, slow: bool = False) -> None:
        self.found = found
        self.boom = boom
        self.slow = slow
        self.asked: list[tuple[str | None, str | None]] = []

    async def find_dealer(self, phone: str | None, plate: str | None) -> str | None:
        self.asked.append((phone, plate))
        if self.boom:
            raise RuntimeError("firestore is down")
        if self.slow:
            await asyncio.sleep(30)
        return self.found


def _mapped_client(conv: dict[str, Any], store: Any) -> TestClient:
    return TestClient(_app(FakeChatwoot(conv), FakeNotifier(), customer_dealer_store=store))


def _conv_with_phone(**attrs: Any) -> dict[str, Any]:
    conv = _conv(attrs=attrs)
    conv["meta"]["sender"]["phone_number"] = "+60123456789"
    return conv


def test_mapping_pre_selects_the_dealer_when_the_ai_has_none() -> None:
    store = FakeCustomerDealerStore("bangsar")
    body = _mapped_client(_conv_with_phone(), store).get(_URL, headers=_AUTH).json()
    assert body["suggested_dealer"] == "bangsar"
    assert body["suggested_dealer_source"] == "mapping"
    # Both identifiers are handed over: the contact's phone and the plate.
    assert store.asked == [("+60123456789", "DMO 1101")]


def test_ai_suggestion_wins_over_the_mapping() -> None:
    store = FakeCustomerDealerStore("shah_alam")
    body = (
        _mapped_client(_conv_with_phone(suggested_dealer="bangsar"), store)
        .get(_URL, headers=_AUTH)
        .json()
    )
    assert body["suggested_dealer"] == "bangsar"
    assert body["suggested_dealer_source"] == "ai"
    assert store.asked == []  # no lookup needed


def test_no_suggestion_has_a_null_source() -> None:
    body = (
        _mapped_client(_conv_with_phone(), FakeCustomerDealerStore(None))
        .get(_URL, headers=_AUTH)
        .json()
    )
    assert body["suggested_dealer"] is None
    assert body["suggested_dealer_source"] is None
    # A dealer nobody can be emailed at is not suggested either.
    body = (
        _mapped_client(_conv_with_phone(), FakeCustomerDealerStore("ampang"))
        .get(_URL, headers=_AUTH)
        .json()
    )
    assert body["suggested_dealer"] is None
    assert body["suggested_dealer_source"] is None


def test_mapping_lookup_failure_leaves_no_suggestion(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = _mapped_client(_conv_with_phone(), FakeCustomerDealerStore("bangsar", boom=True)).get(
        _URL, headers=_AUTH
    )
    assert resp.status_code == 200
    assert resp.json()["suggested_dealer"] is None
    assert resp.json()["suggested_dealer_source"] is None

    # A hung store is cut off, so the dialog still opens promptly.
    monkeypatch.setattr(
        "chatbot.features.chat.escalate_dialog_router._MAPPING_LOOKUP_SECONDS", 0.05
    )
    resp = _mapped_client(_conv_with_phone(), FakeCustomerDealerStore("bangsar", slow=True)).get(
        _URL, headers=_AUTH
    )
    assert resp.status_code == 200
    assert resp.json()["suggested_dealer_source"] is None
