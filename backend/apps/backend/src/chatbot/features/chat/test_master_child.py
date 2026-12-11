"""Master and child cases: the shared rules, and every engine that must
leave a child alone (SLA scan, escalation ladder, BigQuery sync) -- only
while MASTER_CHILD_CASES_ENABLED is on."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chatbot.features.chat import master_child
from chatbot.features.chat.adapters.audit_log import InMemoryAuditLog
from chatbot.features.chat.escalation_ladder import describe_in_flight, sweep_ladder
from chatbot.features.chat.master_child import (
    case_id,
    channel_label,
    ensure_attribute_definition,
    find_children,
    is_child_case,
    link_problem,
    master_of,
    related_ids,
)
from chatbot.features.chat.sla import NO_RESPONSE_BREACH, scan_conversations
from chatbot.features.metrics.sync import run_sync
from chatbot.platform.config import Settings

_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def _on(**kw: Any) -> Settings:
    return Settings(_env_file=None, master_child_cases_enabled=True, **kw)


def _off(**kw: Any) -> Settings:
    return Settings(_env_file=None, **kw)


# --- the rules ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (300, 300),
        (300.0, 300),
        ("300", 300),
        (" #300 ", 300),
        (0, None),
        (-3, None),
        (300.5, None),
        (True, None),
        ("abc", None),
        (None, None),
        ([300], None),
    ],
)
def test_case_id_reads_what_an_editable_attribute_can_hold(raw: Any, want: int | None) -> None:
    assert case_id(raw) == want


def test_a_child_is_a_child_only_with_the_flag_on() -> None:
    child = {"custom_attributes": {"master_case_id": 300}}
    assert master_of(child) == 300
    assert is_child_case(child, _on()) is True
    assert is_child_case(child, _off()) is False
    assert is_child_case({"custom_attributes": {"master_case_id": None}}, _on()) is False
    assert is_child_case({}, _on()) is False


def test_related_ids_drop_repeats_junk_and_the_case_itself() -> None:
    conv = {"id": 335, "custom_attributes": {"related_case_ids": "301, 300,301,x,335"}}
    assert related_ids(conv) == [301, 300]


@pytest.mark.parametrize(
    ("conv", "want"),
    [
        ({"meta": {"channel": "Channel::Whatsapp"}}, "WhatsApp"),
        ({"meta": {"channel": "Channel::Email"}}, "Email"),
        (
            {
                "meta": {"channel": "Channel::TwilioSms"},
                "additional_attributes": {"medium": "whatsapp"},
            },
            "WhatsApp",
        ),
        ({"meta": {"channel": "Channel::TwilioSms"}}, "WhatsApp / SMS"),
        (
            {
                "meta": {"channel": "Channel::Api"},
                "custom_attributes": {"external_id": "phone-CA1"},
            },
            "Phone",
        ),
        ({"meta": {"channel": "Channel::Api"}}, "API"),
        ({}, None),
    ],
)
def test_channel_label(conv: dict[str, Any], want: str | None) -> None:
    assert channel_label(conv) == want


def test_link_problem_passes_a_plain_pair() -> None:
    assert (
        link_problem(
            child_id=336,
            child={"status": "open"},
            master_id=300,
            master={"status": "pending"},
            child_has_children=0,
        )
        is None
    )


def test_link_problem_names_two_children_in_the_plural() -> None:
    problem = link_problem(
        child_id=336,
        child={"status": "open"},
        master_id=300,
        master={"status": "open"},
        child_has_children=2,
    )
    assert problem == (
        409,
        "Case #336 is a master case with 2 child cases, so it cannot become a child.",
    )


# --- Chatwoot helpers --------------------------------------------------------


async def test_find_children_pages_and_rechecks_every_row() -> None:
    pages = {
        1: [{"id": n, "custom_attributes": {"master_case_id": 300}} for n in range(1, 26)],
        2: [
            {"id": 26, "custom_attributes": {"master_case_id": 300}},
            {"id": 27, "custom_attributes": {"master_case_id": 301}},  # loose match
            {"id": 300, "custom_attributes": {"master_case_id": 300}},  # itself
        ],
    }
    seen: list[str] = []

    async def request(_method: str, path: str, payload: Any = None, **_: Any) -> Any:
        seen.append(path)
        assert payload["payload"][0]["attribute_key"] == "master_case_id"
        assert payload["payload"][0]["values"] == [300]
        return {"payload": pages[int(path.split("page=")[1])]}

    children = await find_children(request, 300)
    assert children is not None
    assert [c["id"] for c in children] == list(range(1, 27))
    assert seen == ["/conversations/filter?page=1", "/conversations/filter?page=2"]


async def test_find_children_unknown_is_none() -> None:
    async def request(*_a: Any, **_k: Any) -> Any:
        return None

    assert await find_children(request, 300) is None


async def test_definition_is_created_once_and_remembered() -> None:
    master_child.reset_definition_memo()
    calls: list[tuple[str, str]] = []
    definitions: list[dict[str, Any]] = []

    async def request(method: str, path: str, payload: Any = None, **_: Any) -> Any:
        calls.append((method, path))
        if method == "GET":
            return list(definitions)
        definitions.append(payload["custom_attribute_definition"])
        return {"id": 1}

    assert await ensure_attribute_definition(request) is True
    assert await ensure_attribute_definition(request) is True
    assert [m for m, _ in calls] == ["GET", "POST"]
    master_child.reset_definition_memo()


async def test_definition_failure_is_false_and_retried() -> None:
    master_child.reset_definition_memo()

    async def request(*_a: Any, **_k: Any) -> Any:
        return None

    assert await ensure_attribute_definition(request) is False
    assert master_child._definition_ready is False


# --- the engines leave a child alone -----------------------------------------


def _stale(conv_id: int, **attrs: Any) -> dict[str, Any]:
    return {
        "id": conv_id,
        "status": "open",
        "created_at": int((_NOW - timedelta(hours=10)).timestamp()),
        "custom_attributes": dict(attrs),
    }


async def test_sla_scan_skips_a_child_but_not_its_master() -> None:
    convs = [_stale(300), _stale(336, master_case_id=300)]
    settings = _on(sla_response_hours=8, sla_resolution_hours=1000)
    fired = await scan_conversations(settings, InMemoryAuditLog(), now=_NOW, fetch=lambda _s: convs)
    assert [(e.ticket_id, e.to_state) for e in fired] == [("300", NO_RESPONSE_BREACH)]


async def test_sla_scan_with_the_flag_off_treats_a_child_as_any_case() -> None:
    convs = [_stale(336, master_case_id=300)]
    settings = _off(sla_response_hours=8, sla_resolution_hours=1000)
    fired = await scan_conversations(settings, InMemoryAuditLog(), now=_NOW, fetch=lambda _s: convs)
    assert [e.ticket_id for e in fired] == ["336"]


def _escalated_child(**attrs: Any) -> dict[str, Any]:
    return {
        "id": 336,
        "status": "open",
        "inbox_id": 4,
        "labels": ["escalate", "dealer_kl"],
        "custom_attributes": {
            "escalation_notified_at": (_NOW - timedelta(hours=60)).isoformat(),
            **attrs,
        },
    }


class _Notifier:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    def send_ladder_step(self, **kw: Any) -> tuple[bool, str]:
        self.calls.append(kw)
        return True, ""

    async def raise_phone_task(self, **kw: Any) -> bool:
        self.calls.append(kw)
        return True


async def test_ladder_never_climbs_for_a_child() -> None:
    notifier = _Notifier()
    settings = _on(escalation_policy_enabled=True, escalation_policy_dry_run=False)
    acted = await sweep_ladder(
        [_escalated_child(master_case_id=300)],
        settings=settings,
        notifier=cast(Any, notifier),
        now=_NOW,
    )
    assert acted == []
    assert notifier.calls == []
    rows = await describe_in_flight(
        [_escalated_child(master_case_id=300)], settings=settings, now=_NOW
    )
    assert rows[0]["state"] == "child_case"


async def test_ladder_with_the_flag_off_does_not_name_a_child() -> None:
    settings = _off(escalation_policy_enabled=True, escalation_policy_dry_run=False)
    rows = await describe_in_flight(
        [_escalated_child(master_case_id=300)], settings=settings, now=_NOW
    )
    assert rows[0]["state"] != "child_case"


def _sync_settings(enabled: bool) -> Settings:
    return cast(
        Settings,
        SimpleNamespace(
            chatwoot_api_url="https://cw.example.com",
            chatwoot_api_token="tok",
            chatwoot_account_id=1,
            chatwoot_inbox_id=7,
            bigquery_project_id="proj",
            bigquery_dataset="ds",
            bigquery_conversations_table="conversations",
            metrics_exclude_demo_seed=False,
            master_child_cases_enabled=enabled,
        ),
    )


@pytest.mark.parametrize(("enabled", "want"), [(True, ["300"]), (False, ["300", "336"])])
def test_reports_count_the_master_only(enabled: bool, want: list[str]) -> None:
    convs = [
        {
            "id": 300,
            "inbox_id": 7,
            "status": "resolved",
            "labels": ["csat_5"],
            "meta": {"sender": {"identifier": "whatsapp-+60"}},
        },
        {
            "id": 336,
            "inbox_id": 7,
            "status": "resolved",
            "labels": ["csat_4"],
            "meta": {"sender": {"identifier": "whatsapp-+61"}},
            "custom_attributes": {"master_case_id": 300},
        },
    ]
    loaded: list[Any] = []
    run_sync(
        _sync_settings(enabled),
        fetch=lambda _s: convs,
        fetch_inbox=lambda _s, _i: None,
        load=lambda _s, rows: loaded.extend(rows),
        fetch_csat=lambda _s: {},
    )
    assert [r.conversation_id for r in loaded] == want


# --- a reopened child, unlinked by the agent, is a normal case again ---------
# The agent clears master_case_id to null when a child reopens
# (agent/app/services/master_child.py, maybe_unlink_reopened_child). Every
# engine here reads the link live, so nothing else has to change.


async def test_a_reopened_child_is_unlinked_and_treated_as_a_normal_case() -> None:
    unlinked = _stale(336, master_case_id=None)
    assert master_of(unlinked) is None
    assert is_child_case(unlinked, _on()) is False

    # The SLA scan times it again ...
    settings = _on(sla_response_hours=8, sla_resolution_hours=1000)
    fired = await scan_conversations(
        settings, InMemoryAuditLog(), now=_NOW, fetch=lambda _s: [unlinked]
    )
    assert [(e.ticket_id, e.to_state) for e in fired] == [("336", NO_RESPONSE_BREACH)]

    # ... the ladder no longer names it a child ...
    ladder = _on(escalation_policy_enabled=True, escalation_policy_dry_run=False)
    rows = await describe_in_flight(
        [_escalated_child(master_case_id=None)], settings=ladder, now=_NOW
    )
    assert rows[0]["state"] != "child_case"

    # ... and reports count it as a case of its own.
    loaded: list[Any] = []
    run_sync(
        _sync_settings(True),
        fetch=lambda _s: [
            {
                "id": 336,
                "inbox_id": 7,
                "status": "resolved",
                "labels": ["csat_4"],
                "meta": {"sender": {"identifier": "whatsapp-+61"}},
                "custom_attributes": {"master_case_id": None},
            }
        ],
        fetch_inbox=lambda _s, _i: None,
        load=lambda _s, rows: loaded.extend(rows),
        fetch_csat=lambda _s: {},
    )
    assert [r.conversation_id for r in loaded] == ["336"]
