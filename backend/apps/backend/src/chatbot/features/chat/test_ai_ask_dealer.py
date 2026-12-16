"""MOM #20: the WhatsApp AI asks a low/medium-priority customer for their dealer.

Covers the four backend pieces behind AI_ASK_DEALER_ENABLED (default off):
the instruction rule, the ``record_dealer_tool`` matcher, the crm- handoff
writing ``suggested_dealer`` (first write wins) plus the handoff-note line.
The Escalate dialog's ``suggested_dealer`` field is tested beside the router
(test_escalate_dialog_router.py). Fixtures use invented dealer names only.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from chatbot.features.chat.adapters.mock import (
    InMemoryChatAdapter,
    InMemoryKnowledgeAdapter,
    InMemoryTicketingAdapter,
    MockVoiceAdapter,
)
from chatbot.features.chat.agents import build_ai_agent
from chatbot.features.chat.dealer_ask import (
    ASK_DEALER_RULE,
    SUGGESTED_DEALER_ATTR,
    write_suggested_dealer,
)
from chatbot.features.chat.handoff_note import HandoffNoteService
from chatbot.features.chat.pic_store import DealerRecord
from chatbot.features.chat.prompts import AGENT_INSTRUCTION
from chatbot.features.chat.service import OrchestratorService
from chatbot.features.chat.test_service import _FakeEvent
from chatbot.platform.config import Settings, get_settings

DEALERS = [
    DealerRecord("proton_glenmarie", ["g@dealer.example"], region="Shah Alam"),
    DealerRecord("bangsar", ["b@dealer.example"], region="Kuala Lumpur"),
    DealerRecord("petaling_jaya", ["pj@dealer.example"], region="Selangor"),
    DealerRecord("shah_alam_seksyen_15", ["s@dealer.example"], region="Selangor"),
    DealerRecord("kepong", ["k@dealer.example"], region="Kuala Lumpur"),
]


def _settings(**over: Any) -> Settings:
    return get_settings().model_copy(update=over)


def _tool_names(agent: Any) -> list[str]:
    return [getattr(getattr(t, "func", t), "__name__", "") for t in agent.tools]


def _find_tool(agent: Any, name: str) -> Any:
    for tool in agent.tools:
        func = getattr(tool, "func", tool)
        if getattr(func, "__name__", "") == name:
            return func
    raise AssertionError(f"tool {name} not registered")


def _agent(enabled: bool, records: Any = DEALERS) -> Any:
    async def source() -> list[Any]:
        if isinstance(records, Exception):
            raise records
        return list(records)

    return build_ai_agent(
        _settings(ai_ask_dealer_enabled=enabled),
        InMemoryTicketingAdapter(),
        InMemoryKnowledgeAdapter(),
        dealer_source=source,
    )


# --- flag and tool list ------------------------------------------------------------


def test_flag_defaults_off() -> None:
    assert Settings(_env_file=None).ai_ask_dealer_enabled is False


def test_flag_off_keeps_the_tool_list_unchanged() -> None:
    base = build_ai_agent(
        _settings(ai_ask_dealer_enabled=False),
        InMemoryTicketingAdapter(),
        InMemoryKnowledgeAdapter(),
    )
    off = _agent(False)
    assert _tool_names(off) == _tool_names(base)
    assert "record_dealer_tool" not in _tool_names(off)


def test_flag_on_offers_record_dealer() -> None:
    names = _tool_names(_agent(True))
    assert names[-1] == "record_dealer_tool"
    assert names[:-1] == _tool_names(_agent(False))


# --- record_dealer_tool --------------------------------------------------------------


async def _record(said: str, records: Any = DEALERS) -> tuple[str, dict[str, Any]]:
    tool = _find_tool(_agent(True, records), "record_dealer_tool")
    ctx = SimpleNamespace(state={})
    out = await tool(ctx, dealer=said)
    return out, ctx.state


@pytest.mark.parametrize("said", ["Proton Glenmarie", "glenmarie", "the Glenmarie service centre"])
async def test_one_match_is_recorded(said: str) -> None:
    out, state = await _record(said)
    assert state["dealer_slug"] == "proton_glenmarie"
    assert state["dealer_name"] == "Proton Glenmarie"
    assert "Proton Glenmarie" in out
    assert not out.startswith(("AMBIGUOUS", "NO_MATCH"))


async def test_exact_name_wins_over_a_longer_one() -> None:
    records = [*DEALERS, DealerRecord("shah_alam", ["x@dealer.example"])]
    _, state = await _record("Shah Alam", records)
    assert state["dealer_slug"] == "shah_alam"


async def test_area_match_with_one_dealer_is_recorded() -> None:
    records = [DealerRecord("edar_utara", ["u@dealer.example"], region="Alor Setar")]
    _, state = await _record("I'm in Alor Setar", records)
    assert state["dealer_slug"] == "edar_utara"


async def test_several_matches_are_ambiguous_with_up_to_five_names() -> None:
    out, state = await _record("Kuala Lumpur")
    assert out.startswith("AMBIGUOUS:")
    assert "Bangsar" in out and "Kepong" in out
    assert "dealer_slug" not in state

    many = [
        DealerRecord(f"selangor_{i}", ["x@dealer.example"], region="Selangor") for i in range(8)
    ]
    out, _ = await _record("Selangor", many)
    assert out.startswith("AMBIGUOUS:")
    assert out.count("Selangor ") == 5


async def test_no_match_is_reported_and_nothing_is_stored() -> None:
    out, state = await _record("Ipoh Garden")
    assert out.startswith("NO_MATCH")
    assert state == {}


async def test_a_store_error_is_no_match_never_raises() -> None:
    out, state = await _record("Glenmarie", RuntimeError("firestore down"))
    assert out.startswith("NO_MATCH")
    assert state == {}


async def test_plain_slugs_from_the_env_map_are_matched_too() -> None:
    _, state = await _record("Kota Bharu", ["kota_bharu", "kuantan"])
    assert state["dealer_slug"] == "kota_bharu"


# --- the instruction -----------------------------------------------------------------


class _Ctx:
    def __init__(self, session_id: str) -> None:
        self.session = SimpleNamespace(id=session_id)
        self.state: dict[str, Any] = {}
        self.user_content = None


def _provider_svc(enabled: bool) -> OrchestratorService:
    svc = OrchestratorService.__new__(OrchestratorService)
    svc._instruction_by_session = {}
    svc._assistant_by_session = {}
    svc._settings = _settings(
        ai_ask_dealer_enabled=enabled,
        sentiment_classifier_enabled=False,
        sentiment_tone_adjustment_enabled=False,
        media_diagnosis_prompt_enabled=False,
    )
    return svc


def test_flag_off_instruction_is_byte_identical() -> None:
    assert _provider_svc(False)._chat_instruction_provider(_Ctx("crm-1")) == AGENT_INSTRUCTION


def test_flag_on_appends_the_ask_dealer_rule() -> None:
    text = _provider_svc(True)._chat_instruction_provider(_Ctx("crm-1"))
    assert text == f"{AGENT_INSTRUCTION}\n\n{ASK_DEALER_RULE}"


def test_rule_wording() -> None:
    rule = ASK_DEALER_RULE
    assert "LOW or MEDIUM" in rule
    assert "Never ask on HIGH or URGENT" in rule
    assert "record_dealer_tool" in rule
    assert "hand off anyway" in rule
    for kind in ("service", "repair", "parts", "warranty", "delivery"):
        assert kind in rule
    assert "once" in rule


# --- writing suggested_dealer -------------------------------------------------------------


class _Chatwoot:
    def __init__(self, attrs: dict[str, Any] | None = None, *, readable: bool = True) -> None:
        self.attrs = dict(attrs or {})
        self.readable = readable
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.reads = 0

    async def get_conversation(self, ticket_id: str) -> dict[str, Any] | None:
        self.reads += 1
        if not self.readable:
            return None
        return {"id": int(ticket_id), "custom_attributes": dict(self.attrs), "labels": []}

    async def set_conversation_attributes(self, ticket_id: str, attributes: dict[str, Any]) -> None:
        self.writes.append((ticket_id, attributes))
        self.attrs.update(attributes)


async def test_write_suggested_dealer_first_write_wins() -> None:
    cw = _Chatwoot()
    assert await write_suggested_dealer(cw, "42", "bangsar") is True
    assert cw.writes == [("42", {SUGGESTED_DEALER_ATTR: "bangsar"})]
    # Already set (by an earlier handoff or a person): never overwritten.
    assert await write_suggested_dealer(cw, "42", "kepong") is True
    assert cw.writes == [("42", {SUGGESTED_DEALER_ATTR: "bangsar"})]


async def test_write_suggested_dealer_unreadable_conversation_writes_nothing() -> None:
    cw = _Chatwoot(readable=False)
    assert await write_suggested_dealer(cw, "42", "bangsar") is False
    assert cw.writes == []


async def test_write_suggested_dealer_never_raises() -> None:
    class _Boom(_Chatwoot):
        async def get_conversation(self, ticket_id: str) -> dict[str, Any] | None:
            raise RuntimeError("chatwoot down")

    assert await write_suggested_dealer(_Boom(), "42", "bangsar") is False


# --- the crm- handoff ------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _memory_sessions() -> None:
    get_settings().session_store = "memory"


class _Runner:
    def __init__(self, svc: OrchestratorService, sid: str, state: dict[str, Any] | None) -> None:
        self._svc, self._sid, self._state = svc, sid, state

    async def run_async(self, **_: Any) -> AsyncIterator[_FakeEvent]:
        if self._state is not None:
            s = self._svc._adk_sessions.sessions["chatbot"][self._sid][self._sid]
            s.state["handoff_triggered"] = True
            s.state["handoff_reason"] = "help_request"
            s.state.update(self._state)
        yield _FakeEvent("partial")


def _svc(cw: Any, sid: str, plan: list[dict[str, Any] | None], *, enabled: bool = True) -> Any:
    it = iter(plan)
    holder: dict[str, OrchestratorService] = {}

    def factory(_agent: Any) -> _Runner:
        return _Runner(holder["svc"], sid, next(it, None))

    svc = OrchestratorService(
        settings=_settings(ai_ask_dealer_enabled=enabled),
        chat_port=InMemoryChatAdapter(),
        ticketing_port=InMemoryTicketingAdapter(),
        knowledge_port=InMemoryKnowledgeAdapter(),
        tts_port=MockVoiceAdapter(),
        runner_factory=factory,
        crm_chatwoot=cw,
    )
    holder["svc"] = svc
    return svc


async def test_crm_handoff_writes_suggested_dealer_from_state() -> None:
    cw = _Chatwoot()
    svc = _svc(cw, "crm-42", [{"dealer_slug": "bangsar", "dealer_name": "Bangsar"}])
    r = await svc.handle_turn(session_id="crm-42", text="service booking please")
    assert r.handoff is not None
    assert cw.writes == [("42", {SUGGESTED_DEALER_ATTR: "bangsar"})]


async def test_crm_handoff_without_a_dealer_writes_nothing() -> None:
    cw = _Chatwoot()
    svc = _svc(cw, "crm-43", [{}])
    await svc.handle_turn(session_id="crm-43", text="human please")
    assert cw.writes == []
    assert cw.reads == 0


async def test_crm_handoff_never_overwrites_an_existing_suggestion() -> None:
    cw = _Chatwoot({SUGGESTED_DEALER_ATTR: "kepong"})
    svc = _svc(cw, "crm-44", [{"dealer_slug": "bangsar", "dealer_name": "Bangsar"}])
    await svc.handle_turn(session_id="crm-44", text="service booking please")
    assert cw.writes == []
    assert cw.attrs[SUGGESTED_DEALER_ATTR] == "kepong"


async def test_later_turns_do_not_reread_the_conversation() -> None:
    cw = _Chatwoot()
    svc = _svc(cw, "crm-45", [{"dealer_slug": "bangsar", "dealer_name": "Bangsar"}, None, None])
    await svc.handle_turn(session_id="crm-45", text="service booking please")
    await svc.handle_turn(session_id="crm-45", text="hello?")
    await svc.handle_turn(session_id="crm-45", text="anyone?")
    assert cw.reads == 1
    assert len(cw.writes) == 1


async def test_flag_off_crm_handoff_writes_nothing() -> None:
    cw = _Chatwoot()
    svc = _svc(cw, "crm-46", [{"dealer_slug": "bangsar"}], enabled=False)
    await svc.handle_turn(session_id="crm-46", text="service booking please")
    assert cw.writes == [] and cw.reads == 0


# --- the handoff note line ---------------------------------------------------------------


class _NoteChatwoot:
    def __init__(self) -> None:
        self.notes: list[tuple[str, str]] = []

    async def get_conversation(self, ticket_id: str) -> dict[str, Any]:
        return {"id": 42, "labels": [], "custom_attributes": {}, "meta": {}}

    async def add_private_note(self, ticket_id: str, text: str) -> None:
        self.notes.append((ticket_id, text))

    async def set_conversation_priority(self, ticket_id: str, priority: str) -> None:
        return None

    async def set_conversation_attributes(self, ticket_id: str, attributes: dict[str, Any]) -> None:
        return None


async def _note_text(enabled: bool, state: dict[str, Any]) -> str:
    cw = _NoteChatwoot()
    svc = HandoffNoteService(cw, Settings(_env_file=None, ai_ask_dealer_enabled=enabled))
    await svc.post_for_chat("42", state)
    return cw.notes[0][1]


async def test_note_shows_the_dealer_the_customer_said() -> None:
    text = await _note_text(True, {"dealer_slug": "bangsar", "dealer_name": "Bangsar"})
    assert "Dealer (customer said): Bangsar" in text.splitlines()
    assert "Dealer: not given" not in text


async def test_note_without_flag_or_dealer_is_unchanged() -> None:
    state = {"dealer_slug": "bangsar", "dealer_name": "Bangsar"}
    off = await _note_text(False, state)
    assert "customer said" not in off
    assert "Dealer: not given" in off
    assert await _note_text(True, {}) == await _note_text(False, {})
