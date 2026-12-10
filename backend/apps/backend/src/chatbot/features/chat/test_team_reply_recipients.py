"""Who a "Reply to dealer & team" may reach: Escalation Routing contacts and CRM staff only."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from chatbot.features.chat.escalation_contacts import (
    agent_display_name,
    read_agents,
    scan_contacts,
    staff_contacts,
)
from chatbot.features.chat.pic_store import DealerRecord, PicRecord
from chatbot.features.chat.team_reply_recipients import (
    allowed_recipients,
    own_addresses,
    suggested_recipients,
)


class _PicStore:
    async def list_all(self) -> list[PicRecord]:
        return [PicRecord("aftersales", "Aduy", "pic@p.example", "", ["picc@p.example"])]

    async def get(self, department: str) -> PicRecord | None:
        return next((r for r in await self.list_all() if r.department == department), None)


class _DealerStore:
    async def list_all(self) -> list[DealerRecord]:
        return [
            DealerRecord(
                "pj", emails=["pj@d.example", "ahmad@c.example"], cc_emails=["pjcc@d.example"]
            )
        ]

    async def get(self, dealer: str) -> DealerRecord | None:
        return next((r for r in await self.list_all() if r.dealer == dealer), None)


class _Failing:
    async def list_all(self) -> list[Any]:
        raise RuntimeError("down")

    async def get(self, _k: str) -> Any:
        raise RuntimeError("down")


AGENTS = [
    {"id": 1, "name": "Yuda", "email": "Yuda@proton.example"},
    {"id": 2, "name": "Ahmad Agent", "email": "ahmad@c.example"},
    {"id": 3, "name": "No Email", "email": ""},
]


async def test_customer_address_never_allowed() -> None:
    allowed = await allowed_recipients(
        pic_store=_PicStore(),
        dealer_store=_DealerStore(),
        agents=AGENTS,
        customer_email="Ahmad@C.example",
        own=set(),
    )
    assert "ahmad@c.example" not in allowed
    assert "pj@d.example" in allowed


async def test_staff_from_chatwoot_agents_allowed() -> None:
    allowed = await allowed_recipients(
        pic_store=None, dealer_store=None, agents=AGENTS, customer_email=None, own=set()
    )
    assert allowed["yuda@proton.example"].kind == "staff"
    assert allowed["yuda@proton.example"].as_dict() == {
        "email": "yuda@proton.example",
        "name": "Yuda",
        "kind": "staff",
    }
    assert len(allowed) == 2  # the agent without an email is not a recipient


async def test_first_entry_wins() -> None:
    allowed = await allowed_recipients(
        pic_store=None, dealer_store=_DealerStore(), agents=AGENTS, customer_email=None, own=set()
    )
    assert allowed["ahmad@c.example"].kind == "dealer"


async def test_own_addresses_excluded() -> None:
    settings = SimpleNamespace(
        escalation_reply_to_template="crm+case{conv_id}@proton.example",
        smtp_from="Proton <crm@proton.example>",
    )
    own = own_addresses(settings, "335")
    assert own == {"crm+case335@proton.example", "crm@proton.example"}
    agents = [{"id": 9, "name": "Bot", "email": "CRM@proton.example"}]
    allowed = await allowed_recipients(
        pic_store=None, dealer_store=None, agents=agents, customer_email=None, own=own
    )
    assert allowed == {}


async def test_own_addresses_include_bare_inbox_address() -> None:
    settings = SimpleNamespace(
        escalation_reply_to_template="crm+case{conv_id}@proton.example",
        smtp_from="",
    )
    own = own_addresses(settings, "335")
    assert own == {"crm+case335@proton.example", "crm@proton.example"}
    agents = [{"id": 9, "name": "Bot", "email": "crm@proton.example"}]
    allowed = await allowed_recipients(
        pic_store=None, dealer_store=None, agents=agents, customer_email=None, own=own
    )
    assert allowed == {}


async def test_blocked_recipients_never_allowed() -> None:
    allowed = await allowed_recipients(
        pic_store=_PicStore(),
        dealer_store=_DealerStore(),
        agents=AGENTS,
        customer_email=None,
        own=set(),
        blocked={"pic@p.example", "YUDA@proton.example"},
    )
    assert "pic@p.example" not in allowed
    assert "yuda@proton.example" not in allowed
    assert "pj@d.example" in allowed


async def test_store_failure_gives_fewer_recipients() -> None:
    allowed = await allowed_recipients(
        pic_store=_Failing(),
        dealer_store=_DealerStore(),
        agents=AGENTS,
        customer_email=None,
        own=set(),
    )
    assert "pic@p.example" not in allowed
    assert "pj@d.example" in allowed


async def _allowed() -> dict:
    return await allowed_recipients(
        pic_store=_PicStore(),
        dealer_store=_DealerStore(),
        agents=AGENTS,
        customer_email=None,
        own=set(),
    )


async def test_suggested_from_notified_targets() -> None:
    allowed = await _allowed()
    to, cc = await suggested_recipients(
        {"dept:aftersales": "t", "dealer:pj": "t"},
        pic_store=_PicStore(),
        dealer_store=_DealerStore(),
        allowed=allowed,
    )
    assert [r.email for r in to] == ["pic@p.example", "pj@d.example", "ahmad@c.example"]
    assert [r.email for r in cc] == ["picc@p.example", "pjcc@d.example"]


async def test_suggested_skips_addresses_not_allowed() -> None:
    allowed = await allowed_recipients(
        pic_store=_PicStore(),
        dealer_store=_DealerStore(),
        agents=[],
        customer_email="ahmad@c.example",
        own={"picc@p.example"},
    )
    to, cc = await suggested_recipients(
        {"dept:aftersales": "t", "dealer:pj": "t", "dept:unknown": "t"},
        pic_store=_PicStore(),
        dealer_store=_DealerStore(),
        allowed=allowed,
    )
    assert [r.email for r in to] == ["pic@p.example", "pj@d.example"]
    assert [r.email for r in cc] == ["pjcc@d.example"]


async def test_suggested_has_no_duplicates_and_cc_excludes_to() -> None:
    allowed = await _allowed()
    to, cc = await suggested_recipients(
        {"dealer:pj": "t", "dealer:pj ": "t", "dept:aftersales": "t"},
        pic_store=_PicStore(),
        dealer_store=_DealerStore(),
        allowed=allowed,
    )
    assert len({r.email for r in to}) == len(to)
    assert not {r.email for r in to} & {r.email for r in cc}


async def test_suggested_store_failure_is_empty() -> None:
    allowed = await _allowed()
    to, cc = await suggested_recipients(
        {"dept:aftersales": "t"}, pic_store=_Failing(), dealer_store=None, allowed=allowed
    )
    assert (to, cc) == ([], [])


async def test_scan_contacts_degraded_flag() -> None:
    contacts, degraded = await scan_contacts(_Failing(), _DealerStore())
    assert degraded is True
    assert contacts


async def test_read_agents_and_helpers() -> None:
    async def ok(_m: str, path: str, _b: Any = None) -> Any:
        assert path == "/agents"
        return AGENTS

    async def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("x")

    assert await read_agents(ok) == AGENTS
    assert await read_agents(boom) == []
    assert [c["email"] for c in staff_contacts(AGENTS)] == [
        "yuda@proton.example",
        "ahmad@c.example",
    ]
    assert agent_display_name(AGENTS, 2) == "Ahmad Agent"
    assert agent_display_name(AGENTS, 99) is None


# --- reply_group / missing_recipients (forward a reply to the people it left out) ---


def _note(kind: str, *groups: tuple[str, ...]) -> Any:
    from chatbot.features.chat.case_notes import MarkedNote

    return MarkedNote(kind=kind, sender="Yuda", groups=groups, body="x")  # type: ignore[arg-type]


def test_reply_group_is_the_newest_group_holding_the_sender() -> None:
    from chatbot.features.chat.team_reply_recipients import reply_group

    newest = _note("team_message", ("a@x.test", "b@x.test"))
    older = _note("escalation_sent", ("b@x.test", "c@x.test"))
    assert reply_group([newest, older], "b@x.test") == ("a@x.test", "b@x.test")
    assert reply_group([newest, older], "c@x.test") == ("b@x.test", "c@x.test")
    assert reply_group([newest, older], "nobody@x.test") is None
    assert reply_group([_note("dealer_reply", ("a@x.test",))], "a@x.test") is None


def test_missing_recipients_subtracts_the_reply_the_sender_and_the_excluded() -> None:
    from chatbot.features.chat.team_reply_recipients import Recipient, missing_recipients

    allowed = {
        a: Recipient(a, a, "staff") for a in ("b@x.test", "c@x.test", "d@x.test", "e@x.test")
    }
    out = missing_recipients(
        ("a@x.test", "B@x.test", "c@x.test", "d@x.test", "e@x.test", "z@x.test"),
        to=["b@x.test"],
        cc=[],
        sender="A@x.test",
        excluded={"d@x.test"},
        allowed=allowed,
    )
    assert out == ["c@x.test", "e@x.test"]
