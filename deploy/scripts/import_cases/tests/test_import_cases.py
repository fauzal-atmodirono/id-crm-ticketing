"""Historical case importer: safety and fidelity tests. Fakes only -- no real
Chatwoot, no Postgres."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import importer
from client import UnsafeInboxError

API_INBOX = {"channel_type": "Channel::Api", "id": 7}
NO_BOT = {"agent_bot": {}}


class FakeApi:
    """Records every call; `writes` holds only the mutating ones."""

    def __init__(self, inbox=None, bot=None, existing=None):
        self.inbox = inbox if inbox is not None else API_INBOX
        self.bot = bot if bot is not None else NO_BOT
        self.existing = existing or {}  # phone -> list of conversation dicts
        self.writes: list[tuple] = []
        self._next_msg = 1000
        self._next_conv = 500

    async def get_inbox(self, inbox_id):
        return self.inbox

    async def get_agent_bot(self, inbox_id):
        return self.bot

    async def find_contact_by_phone(self, phone):
        return 42 if phone in self.existing else None

    async def list_contact_conversations(self, contact_id):
        return [c for convs in self.existing.values() for c in convs]

    async def create_contact(self, name, phone, plate):
        self.writes.append(("create_contact", phone))
        return 43

    async def create_conversation(self, contact_id, source_id, status):
        self.writes.append(("create_conversation", source_id, status))
        self._next_conv += 1
        return {"id": self._next_conv, "status": status}

    async def set_attributes(self, display_id, attributes):
        self.writes.append(("set_attributes", display_id, dict(attributes)))

    async def post_message(self, display_id, role, text):
        self.writes.append(("post_message", display_id, role, text))
        self._next_msg += 1
        return self._next_msg

    async def resolve(self, display_id):
        self.writes.append(("resolve", display_id))
        return "resolved"


class FakeBackdater:
    def __init__(self):
        self.calls: list[dict] = []

    def backdate(self, *, display_id, case_id, created_at, stamps, last_activity_at):
        self.calls.append(
            dict(display_id=display_id, case_id=case_id, created_at=created_at, stamps=stamps, last=last_activity_at)
        )


T0 = datetime(2025, 3, 1, 9, 0, tzinfo=timezone(timedelta(hours=8)))


def make_case(case_id="C-1", n=2, status="resolved", phone="+60000000000"):
    msgs = [
        {
            "at": (T0 + timedelta(minutes=7 * i)).isoformat(),
            "from": "customer" if i % 2 == 0 else "agent",
            "text": f"message {i}",
            "attachments": [],
        }
        for i in range(n)
    ]
    return {
        "case_id": case_id,
        "created_at": T0.isoformat(),
        "customer": {"name": "Test Customer", "phone": phone, "plate": "TEST 1234"},
        "messages": msgs,
        "status": status,
        "agent_email": "agent@example.com",
    }


def parse(*raw_cases):
    cases, errors = importer.parse_cases(json.dumps(c) for c in raw_cases)
    assert errors == []
    return cases


async def run(cases, api, backdater, *, apply, inbox_id=7):
    return await importer.run_import(
        cases, api=api, backdater=backdater, inbox_id=inbox_id, apply=apply, out=lambda *_: None
    )


async def test_dry_run_creates_nothing():
    api, bd = FakeApi(), FakeBackdater()
    report = await run(parse(make_case("C-1"), make_case("C-2", phone="+60000000001")), api, bd, apply=False)
    assert api.writes == []
    assert bd.calls == []
    assert report.would_import == 2 and report.imported == 0


async def test_one_case_with_20_messages_keeps_order_and_timestamps():
    api, bd = FakeApi(), FakeBackdater()
    raw = make_case("C-20", n=20)
    report = await run(parse(raw), api, bd, apply=True)
    assert report.imported == 1

    posted = [w for w in api.writes if w[0] == "post_message"]
    assert [w[3] for w in posted] == [f"message {i}" for i in range(20)]
    assert [w[2] for w in posted] == ["incoming" if i % 2 == 0 else "outgoing" for i in range(20)]

    (call,) = bd.calls
    assert call["case_id"] == "C-20"
    assert call["created_at"] == T0
    expected = [(1001 + i, T0 + timedelta(minutes=7 * i)) for i in range(20)]
    assert call["stamps"] == expected
    assert call["last"] == T0 + timedelta(minutes=7 * 19)

    # attributes carry the idempotency marker, written before any message
    first_attr = next(i for i, w in enumerate(api.writes) if w[0] == "set_attributes")
    first_msg = next(i for i, w in enumerate(api.writes) if w[0] == "post_message")
    assert first_attr < first_msg
    assert api.writes[first_attr][2]["imported_case_id"] == "C-20"
    # closed with the original status, after the messages
    assert api.writes[-1][0] in {"resolve", "set_attributes"}
    assert ("resolve", 501) in api.writes


@pytest.mark.parametrize(
    "channel", ["Channel::Whatsapp", "Channel::Email", "Channel::Sms", "Channel::FacebookPage", "Channel::TwilioSms"]
)
async def test_refuses_a_whatsapp_inbox(channel):
    api = FakeApi(inbox={"channel_type": channel})
    bd = FakeBackdater()
    with pytest.raises(UnsafeInboxError, match="Channel::Api"):
        await run(parse(make_case()), api, bd, apply=True)
    assert api.writes == [] and bd.calls == []


async def test_refuses_an_inbox_with_an_agent_bot():
    api = FakeApi(bot={"agent_bot": {"id": 3, "name": "bot"}})
    with pytest.raises(UnsafeInboxError, match="agent bot"):
        await run(parse(make_case()), api, FakeBackdater(), apply=True)
    assert api.writes == []


async def test_rerun_skips_an_already_imported_case():
    done = [{"id": 9, "custom_attributes": {"imported_case_id": "C-1", "import_complete": True}}]
    api = FakeApi(existing={"+60000000000": done})
    report = await run(parse(make_case("C-1"), make_case("C-2")), api, FakeBackdater(), apply=True)
    assert report.skipped == 1 and report.imported == 1
    created = [w for w in api.writes if w[0] == "create_conversation"]
    assert len(created) == 1 and "C-2" in created[0][1]
    assert not any(w[0] == "create_contact" for w in api.writes)  # contact reused


async def test_incomplete_earlier_import_is_reported_not_duplicated():
    half = [{"id": 9, "custom_attributes": {"imported_case_id": "C-1", "import_complete": False}}]
    api = FakeApi(existing={"+60000000000": half})
    report = await run(parse(make_case("C-1")), api, FakeBackdater(), apply=True)
    assert api.writes == []
    assert report.incomplete == ["C-1"]


def test_parse_reports_every_bad_line():
    bad_ts = make_case("C-1")
    bad_ts["created_at"] = "2025-03-01 09:00:00"  # no offset
    bad_status = make_case("C-2")
    bad_status["status"] = "pending"
    bad_phone = make_case("C-3", phone="0812345")
    dup = make_case("C-4")
    lines = [json.dumps(c) for c in (bad_ts, bad_status, bad_phone, dup, dup)] + ["not json", ""]
    cases, errors = importer.parse_cases(lines)
    assert [c.case_id for c in cases] == ["C-4"]
    text = "\n".join(errors)
    for needle in ("line 1", "line 2", "line 3", "line 5", "line 6"):
        assert needle in text


def test_attachments_are_linked_in_the_message_text_never_fetched():
    raw = make_case(n=1)
    raw["messages"][0]["attachments"] = ["https://files.example.com/a.jpg"]
    (case,) = parse(raw)
    assert "https://files.example.com/a.jpg" in case.messages[0].text


def test_backdate_guard_attribute_is_whitelisted():
    from backdate import backdate_conversation

    with pytest.raises(ValueError):
        backdate_conversation(object(), 1, 1, T0, "x", guard_attribute="x'; DROP TABLE conversations; --")


def test_pg_backdater_guards_on_imported_case_id():
    calls = []

    class Cur:
        rowcount = 1

        def execute(self, sql, params=None):
            calls.append((sql, params))

        def fetchone(self):
            return (77, T0 + timedelta(days=400))

    class Conn:
        def cursor(self):
            return self

        def __enter__(self):
            return Cur()

        def __exit__(self, *a):
            return False

        def commit(self):
            calls.append(("commit", None))

    bd = importer.PgBackdater(Conn(), account_id=1)
    bd.backdate(display_id=5, case_id="C-1", created_at=T0, stamps=[(1, T0)], last_activity_at=T0)
    assert "imported_case_id" in calls[0][0] and "demo_seed" not in calls[0][0]
    assert calls[0][1]["batch_id"] == "C-1"
    assert any("UPDATE messages" in c[0] for c in calls)
    assert calls[-1][0] == "commit"
