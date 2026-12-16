"""PHONE_CALLER_ID_DENIAL_ENABLED: the caller says "this is not Ahmad".

A caller-ID match used to be impossible to clear mid-call (only told numbers
were un-confirmed, via `_unconfirm_spoken`). `deny_caller_identity` clears it:
the prefix/identity stop, the phone-number link stays, and the case records
that the caller said they are not that contact. Flag off = tool not offered,
text unchanged.
"""

from __future__ import annotations

import asyncio
from typing import Any

from chatbot.features.chat.phone.bridge import PhoneBridge
from chatbot.features.chat.phone.caller_context import CallerContext, build_caller_instruction
from chatbot.features.chat.phone.live_events import ToolCall
from chatbot.features.chat.phone.test_bridge import _FakeLive
from chatbot.features.chat.phone.test_bridge_caller_context import (
    AHMAD,
    PHONE,
    _bridge,
    _Log,
    _lookup,
    _RecordingKnowledge,
    _Service,
    _settings,
    _start,
)
from chatbot.platform.config import Settings


def _deny(i: int = 1) -> ToolCall:
    return ToolCall(id=f"d{i}", name="deny_caller_identity", args={})


async def _denied_call(
    *calls: ToolCall, **flags: Any
) -> tuple[PhoneBridge, _FakeLive, _Service, _Log]:
    ctx = CallerContext.from_candidates(PHONE, "caller_id", [AHMAD])
    svc = _Service(ctx)
    bridge, live, log = _bridge(
        list(calls),
        service=svc,
        ctx=ctx,
        settings=_settings(phone_caller_id_denial_enabled=True, **flags),
    )
    await bridge.handle_twilio(_start())
    await bridge.pump()
    return bridge, live, svc, log


async def test_denial_clears_the_caller_id_identity_but_keeps_the_number() -> None:
    bridge, live, svc, _ = await _denied_call(_deny())
    _, name, resp = live.tool_responses[0]
    assert name == "deny_caller_identity"
    assert resp["status"] == "cleared"
    assert "Ahmad" not in repr(resp) and "X50" not in repr(resp)
    assert bridge._caller_confirmed is False
    assert bridge._single_candidate() is None
    assert bridge._caller_phone == PHONE  # the phone-number link stays
    await bridge.finalize()
    last = svc.saves[-1]
    assert last["phone"] == PHONE
    assert last["contact_writes"] is False
    assert last["identity_denied_name"] == "Ahmad"


async def test_denial_stops_the_kb_model_prefix() -> None:
    ctx = CallerContext.from_candidates(PHONE, "caller_id", [AHMAD])
    kb = _RecordingKnowledge()
    live = _FakeLive([_deny(), ToolCall(id="k1", name="kb_search", args={"query": "warranty"})])

    async def send(_: dict[str, object]) -> None:
        return None

    bridge = PhoneBridge(
        live,
        kb,
        _Log(),
        send,
        _settings(phone_caller_id_denial_enabled=True, phone_kb_single_car_model_enabled=True),
        caller_service=_Service(ctx),  # type: ignore[arg-type]
        caller_context=ctx,
    )
    await bridge.handle_twilio(_start())
    await bridge.pump()
    assert kb.queries == ["warranty"]


async def test_denial_is_recorded_on_the_handoff_note_and_name_is_not_ahmads() -> None:
    bridge, _, _, _ = await _denied_call(_deny())
    bridge.handoff = {"reason": "wants a human", "summary": "asks about warranty"}
    note = bridge._handoff_note("T-1")
    assert note.name == ""
    assert "not Ahmad" in note.summary and "bin Ali" not in note.summary
    assert note.mobile_unverified is True
    assert note.vehicle_model == ""


async def test_denial_then_told_name_is_what_the_case_carries() -> None:
    bridge, _, svc, _ = await _denied_call(
        _deny(), ToolCall(id="s1", name="save_caller_details", args={"name": "Siti"})
    )
    await bridge.finalize()
    last = svc.saves[-1]
    assert last["details"].name == "Siti"
    assert last["contact_writes"] is False


async def test_denial_flag_off_is_an_unknown_tool_and_changes_nothing() -> None:
    ctx = CallerContext.from_candidates(PHONE, "caller_id", [AHMAD])
    svc = _Service(ctx)
    bridge, _, _ = _bridge([_deny()], service=svc, ctx=ctx)
    await bridge.handle_twilio(_start())
    await bridge.pump()
    assert bridge._caller_confirmed is True
    assert bridge._single_candidate() is not None
    await bridge.finalize()
    assert all("identity_denied_name" not in s for s in svc.saves)


async def test_denial_on_a_call_with_nobody_recognised_is_a_harmless_noop() -> None:
    bridge, live, _ = _bridge(
        [_deny()],
        service=_Service(),
        ctx=None,
        settings=_settings(phone_caller_id_denial_enabled=True),
    )
    await bridge.handle_twilio(_start())
    await bridge.pump()
    assert live.tool_responses[0][2]["status"] == "nothing_to_clear"


async def test_denial_clears_a_confirmed_told_number_too() -> None:
    known = CallerContext.from_candidates(PHONE, "spoken", [AHMAD])
    bridge, live, _ = _bridge(
        [_lookup(1, "000 000 0101", "ahmad"), _deny()],
        service=_Service(known),
        ctx=None,
        settings=_settings(phone_caller_id_denial_enabled=True),
    )
    await bridge.pump()
    assert live.tool_responses[1][2]["status"] == "cleared"
    assert bridge._caller_confirmed is False


def test_instruction_names_the_denial_tool_only_when_offered() -> None:
    ctx = CallerContext.from_candidates(PHONE, "caller_id", [AHMAD])
    base = build_caller_instruction(ctx, lookup_tool=False)
    assert "deny_caller_identity" not in base
    assert build_caller_instruction(ctx, lookup_tool=False, denial_tool=False) == base
    on = build_caller_instruction(ctx, lookup_tool=False, denial_tool=True)
    assert on.startswith(base)
    assert "deny_caller_identity" in on and "ask" in on.lower()
    # nobody recognised -> nothing to deny, text unchanged
    assert build_caller_instruction(None, lookup_tool=False, denial_tool=True) == (
        build_caller_instruction(None, lookup_tool=False)
    )
    # lookup possible -> a told match can be denied too, so the text is present
    told = build_caller_instruction(None, lookup_tool=True, denial_tool=True)
    assert "deny_caller_identity" in told
    assert "deny_caller_identity" not in build_caller_instruction(None, lookup_tool=True)
    # deny FIRST, before saving what the new person said
    assert "FIRST" in on


def test_denial_setting_defaults_off() -> None:
    assert Settings().phone_caller_id_denial_enabled is False


async def test_save_then_deny_never_writes_to_the_matched_contact() -> None:
    """The model saves the new person's details, then denies: the in-flight
    write must not reach Ahmad's contact."""
    from chatbot.features.chat.phone.test_caller_context import _FakeChatwoot, _service

    cw = _FakeChatwoot(
        contacts=[{"id": 11, "name": "Ahmad bin Ali", "phone_number": PHONE}], delay=0.05
    )
    svc = _service(cw)
    ctx = CallerContext.from_candidates(PHONE, "caller_id", [AHMAD])
    bridge, live, _ = _bridge(
        [
            ToolCall(
                id="s1",
                name="save_caller_details",
                args={"name": "Siti", "vehicle_registration": "B 123", "vehicle_model": "Saga"},
            ),
            _deny(),
        ],
        service=svc,  # type: ignore[arg-type]
        ctx=ctx,
        settings=_settings(phone_caller_id_denial_enabled=True),
    )
    real_send = live.send_tool_response

    async def slow_send(call_id: str, name: str, response: dict[str, object]) -> None:
        await real_send(call_id, name, response)
        await asyncio.sleep(0.01)  # the detached write starts (and waits on the search)

    live.send_tool_response = slow_send  # type: ignore[method-assign]
    await bridge.handle_twilio(_start())
    await bridge.pump()
    assert live.tool_responses[1][2]["status"] == "cleared"
    await bridge.finalize()
    assert cw.contact_updates == []
    assert any("caller_identity_denied" in a for _, a in cw.conv_attrs)


async def test_a_name_saved_before_the_denial_that_is_the_contacts_is_dropped() -> None:
    bridge, _, _, _ = await _denied_call(
        ToolCall(id="s1", name="save_caller_details", args={"name": "Ahmad"}), _deny()
    )
    assert bridge.caller_details.name == ""
