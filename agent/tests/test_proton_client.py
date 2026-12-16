"""Tests for ProtonConfigClient: caching, mode resolution, debounce settings,
and graceful None returns on failure.

All HTTP is intercepted by respx — the real proton backend is never hit.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from app.clients.proton import ProtonConfigClient

PROTON_BASE = "http://proton-backend:8080"

INBOXES_RESPONSE = {
    "inboxes": [
        {"inbox_id": 10, "name": "Support", "mode": "suggest", "source": "manual", "assistant_id": "asst-abc"},
        {"inbox_id": 20, "name": "Sales", "mode": "auto", "source": "manual", "assistant_id": "asst-xyz"},
        {"inbox_id": 30, "name": "Spam", "mode": "off", "source": "manual"},
    ]
}

ASSISTANT_ABC_RESPONSE = {
    "id": "asst-abc",
    "config": {
        "welcome_message": "Welcome!",
        "handoff_message": "Connecting you to a human.",
        "resolution_message": "Your issue is resolved.",
    },
}

ASSISTANT_XYZ_RESPONSE = {
    "id": "asst-xyz",
    "config": {
        "welcome_message": "",
        "handoff_message": "",
        "resolution_message": "",
    },
}

SETTINGS_RESPONSE = {
    "settings": {
        "debounce_seconds": {"value": 5.0, "source": "default"},
        "other_setting": {"value": True, "source": "manual"},
    }
}


def _make_client(**kwargs) -> ProtonConfigClient:
    """Build a ProtonConfigClient whose httpx.AsyncClient is backed by respx."""
    inner = httpx.AsyncClient(base_url=PROTON_BASE, headers={"x-api-key": "testkey"})
    return ProtonConfigClient(base_url=PROTON_BASE, api_key="testkey", client=inner, **kwargs)


# ---------------------------------------------------------------------------
# effective_inbox_mode
# ---------------------------------------------------------------------------


@respx.mock
async def test_effective_inbox_mode_returns_mode_for_known_inbox():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    client = _make_client()
    assert await client.effective_inbox_mode(10) == "suggest"
    assert await client.effective_inbox_mode(20) == "auto"
    assert await client.effective_inbox_mode(30) == "off"
    await client.aclose()


@respx.mock
async def test_effective_inbox_mode_returns_none_for_unknown_inbox():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    client = _make_client()
    result = await client.effective_inbox_mode(999)
    assert result is None
    await client.aclose()


@respx.mock
async def test_effective_inbox_mode_returns_none_on_non_2xx():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(503, json={"error": "unavailable"})
    )
    client = _make_client()
    result = await client.effective_inbox_mode(10)
    assert result is None
    await client.aclose()


@respx.mock
async def test_effective_inbox_mode_returns_none_on_connection_error():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(side_effect=httpx.ConnectError("boom"))
    client = _make_client()
    result = await client.effective_inbox_mode(10)
    assert result is None
    await client.aclose()


@respx.mock
async def test_effective_inbox_mode_returns_none_on_bad_shape():
    # Top-level key is wrong
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json={"not_inboxes": []})
    )
    client = _make_client()
    result = await client.effective_inbox_mode(10)
    assert result is None
    await client.aclose()


# ---------------------------------------------------------------------------
# effective_debounce_seconds
# ---------------------------------------------------------------------------


@respx.mock
async def test_effective_debounce_seconds_parses_value():
    respx.get(f"{PROTON_BASE}/kb/settings").mock(
        return_value=httpx.Response(200, json=SETTINGS_RESPONSE)
    )
    client = _make_client()
    result = await client.effective_debounce_seconds()
    assert result == 5.0
    await client.aclose()


@respx.mock
async def test_effective_debounce_seconds_returns_none_on_non_2xx():
    respx.get(f"{PROTON_BASE}/kb/settings").mock(
        return_value=httpx.Response(500, json={"error": "boom"})
    )
    client = _make_client()
    result = await client.effective_debounce_seconds()
    assert result is None
    await client.aclose()


@respx.mock
async def test_effective_debounce_seconds_returns_none_on_missing_key():
    respx.get(f"{PROTON_BASE}/kb/settings").mock(
        return_value=httpx.Response(200, json={"settings": {"other": {"value": 1}}})
    )
    client = _make_client()
    result = await client.effective_debounce_seconds()
    assert result is None
    await client.aclose()


@respx.mock
async def test_effective_debounce_seconds_returns_none_on_connection_error():
    respx.get(f"{PROTON_BASE}/kb/settings").mock(side_effect=httpx.ConnectError("boom"))
    client = _make_client()
    result = await client.effective_debounce_seconds()
    assert result is None
    await client.aclose()


# ---------------------------------------------------------------------------
# Caching: second call within TTL must NOT refetch
# ---------------------------------------------------------------------------


@respx.mock
async def test_effective_inbox_mode_caches_within_ttl():
    route = respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    client = _make_client(ttl=60.0)
    # Two calls in quick succession — both within TTL
    r1 = await client.effective_inbox_mode(10)
    r2 = await client.effective_inbox_mode(20)
    assert r1 == "suggest"
    assert r2 == "auto"
    # Backend must have been called exactly once (the second call hit the cache)
    assert route.call_count == 1
    await client.aclose()


@respx.mock
async def test_effective_debounce_seconds_caches_within_ttl():
    route = respx.get(f"{PROTON_BASE}/kb/settings").mock(
        return_value=httpx.Response(200, json=SETTINGS_RESPONSE)
    )
    client = _make_client(ttl=60.0)
    r1 = await client.effective_debounce_seconds()
    r2 = await client.effective_debounce_seconds()
    assert r1 == 5.0
    assert r2 == 5.0
    assert route.call_count == 1
    await client.aclose()


@respx.mock
async def test_cache_expires_after_ttl(monkeypatch):
    """With ttl=0, every call is stale and refetches."""
    route = respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    client = _make_client(ttl=0.0)
    await client.effective_inbox_mode(10)
    await client.effective_inbox_mode(10)
    # TTL=0 means both calls trigger a fetch
    assert route.call_count == 2
    await client.aclose()


# ---------------------------------------------------------------------------
# get_assistant_messages
# ---------------------------------------------------------------------------


@respx.mock
async def test_get_assistant_messages_returns_all_three_fields():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    respx.get(f"{PROTON_BASE}/kb/assistants/asst-abc").mock(
        return_value=httpx.Response(200, json=ASSISTANT_ABC_RESPONSE)
    )
    client = _make_client()
    result = await client.get_assistant_messages(10)
    assert result is not None
    assert result["welcome"] == "Welcome!"
    assert result["handoff"] == "Connecting you to a human."
    assert result["resolution"] == "Your issue is resolved."
    await client.aclose()


@respx.mock
async def test_get_assistant_messages_returns_none_for_unknown_inbox():
    """Inbox 999 has no row in the inboxes response; should return None."""
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    client = _make_client()
    result = await client.get_assistant_messages(999)
    assert result is None
    await client.aclose()


@respx.mock
async def test_get_assistant_messages_returns_none_for_inbox_without_assistant_id():
    """Inbox 30 has no assistant_id in the fixture; should return None."""
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    client = _make_client()
    result = await client.get_assistant_messages(30)
    assert result is None
    await client.aclose()


@respx.mock
async def test_get_assistant_messages_returns_none_on_non_2xx_assistant_fetch():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    respx.get(f"{PROTON_BASE}/kb/assistants/asst-abc").mock(
        return_value=httpx.Response(404, json={"error": "not found"})
    )
    client = _make_client()
    result = await client.get_assistant_messages(10)
    assert result is None
    await client.aclose()


@respx.mock
async def test_get_assistant_messages_returns_none_on_connection_error():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        side_effect=httpx.ConnectError("boom")
    )
    client = _make_client()
    result = await client.get_assistant_messages(10)
    assert result is None
    await client.aclose()


@respx.mock
async def test_get_assistant_messages_caches_assistant_fetch():
    """Two get_assistant_messages calls for the same inbox should only hit
    /kb/assistants/{id} once (result is cached by the _fetch_cached path)."""
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    assistant_route = respx.get(f"{PROTON_BASE}/kb/assistants/asst-abc").mock(
        return_value=httpx.Response(200, json=ASSISTANT_ABC_RESPONSE)
    )
    client = _make_client(ttl=60.0)
    r1 = await client.get_assistant_messages(10)
    r2 = await client.get_assistant_messages(10)
    assert r1 is not None
    assert r2 is not None
    assert r1["handoff"] == r2["handoff"]
    # The assistant endpoint should be called exactly once (cache hit on second call)
    assert assistant_route.call_count == 1
    await client.aclose()


@respx.mock
async def test_get_assistant_messages_empty_strings_when_fields_absent():
    """When the assistant config omits message fields, they default to empty string."""
    empty_config = {"id": "asst-abc", "config": {}}
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=INBOXES_RESPONSE)
    )
    respx.get(f"{PROTON_BASE}/kb/assistants/asst-abc").mock(
        return_value=httpx.Response(200, json=empty_config)
    )
    client = _make_client()
    result = await client.get_assistant_messages(10)
    assert result is not None
    assert result["welcome"] == ""
    assert result["handoff"] == ""
    assert result["resolution"] == ""
    await client.aclose()


# ---------------------------------------------------------------------------
# effective_debounce_seconds — bounds clamping
# ---------------------------------------------------------------------------


@respx.mock
async def test_effective_debounce_seconds_returns_none_for_negative_value():
    """A negative debounce value would make asyncio.sleep return immediately,
    breaking coalescing — must return None so the caller uses the fallback."""
    respx.get(f"{PROTON_BASE}/kb/settings").mock(
        return_value=httpx.Response(
            200,
            json={"settings": {"debounce_seconds": {"value": -1.0, "source": "manual"}}},
        )
    )
    client = _make_client()
    result = await client.effective_debounce_seconds()
    assert result is None
    await client.aclose()


@respx.mock
async def test_effective_debounce_seconds_returns_none_for_value_exceeding_max():
    """A huge debounce value would stall the bot — must return None."""
    respx.get(f"{PROTON_BASE}/kb/settings").mock(
        return_value=httpx.Response(
            200,
            json={"settings": {"debounce_seconds": {"value": 9999.0, "source": "manual"}}},
        )
    )
    client = _make_client()
    result = await client.effective_debounce_seconds()
    assert result is None
    await client.aclose()


@respx.mock
async def test_effective_debounce_seconds_returns_zero_for_zero():
    """0.0 is a valid debounce value (disable coalescing) — must be returned, not treated as falsy."""
    respx.get(f"{PROTON_BASE}/kb/settings").mock(
        return_value=httpx.Response(
            200,
            json={"settings": {"debounce_seconds": {"value": 0.0, "source": "manual"}}},
        )
    )
    client = _make_client()
    result = await client.effective_debounce_seconds()
    assert result == 0.0
    await client.aclose()


@respx.mock
async def test_effective_debounce_seconds_returns_max_boundary():
    """300.0 is the maximum valid value — must be returned."""
    from app.clients.proton import MAX_DEBOUNCE_SECONDS

    respx.get(f"{PROTON_BASE}/kb/settings").mock(
        return_value=httpx.Response(
            200,
            json={"settings": {"debounce_seconds": {"value": MAX_DEBOUNCE_SECONDS, "source": "manual"}}},
        )
    )
    client = _make_client()
    result = await client.effective_debounce_seconds()
    assert result == MAX_DEBOUNCE_SECONDS
    await client.aclose()


# ---------------------------------------------------------------------------
# effective_inbox_mode — normalization of loose backend values
# ---------------------------------------------------------------------------


@respx.mock
async def test_effective_inbox_mode_normalizes_uppercase():
    """Backend returns 'Auto' — must be normalized to 'auto'."""
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(
            200,
            json={"inboxes": [{"inbox_id": 10, "name": "Support", "mode": "Auto", "source": "manual"}]},
        )
    )
    client = _make_client()
    result = await client.effective_inbox_mode(10)
    assert result == "auto"
    await client.aclose()


@respx.mock
async def test_effective_inbox_mode_normalizes_whitespace():
    """Backend returns ' auto ' (with spaces) — must be stripped and lowercased."""
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(
            200,
            json={"inboxes": [{"inbox_id": 10, "name": "Support", "mode": " auto ", "source": "manual"}]},
        )
    )
    client = _make_client()
    result = await client.effective_inbox_mode(10)
    assert result == "auto"
    await client.aclose()


@respx.mock
async def test_copilot_answer_returns_answer_string():
    route = respx.post(f"{PROTON_BASE}/assist/copilot").mock(
        return_value=httpx.Response(200, json={"answer": "The Proton X50 is an SUV.", "sources": []})
    )
    inner = httpx.AsyncClient(base_url=PROTON_BASE, headers={"x-api-key": "testkey"})
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="testkey", client=inner, ttl=0.0)
    thread = [{"role": "user", "content": "tanya pasal proton x50"}]
    answer = await client.copilot_answer("chatwoot-conv-42", thread, 7)
    assert answer == "The Proton X50 is an SUV."
    assert route.called
    sent = route.calls.last.request
    import json as _json
    body = _json.loads(sent.content)
    assert body == {"conversation_id": "chatwoot-conv-42", "thread": thread, "inbox_id": 7, "assistant_id": None}
    await client.aclose()


@respx.mock
async def test_copilot_answer_empty_answer_returns_none():
    respx.post(f"{PROTON_BASE}/assist/copilot").mock(
        return_value=httpx.Response(200, json={"answer": "   ", "sources": []})
    )
    inner = httpx.AsyncClient(base_url=PROTON_BASE, headers={"x-api-key": "testkey"})
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="testkey", client=inner, ttl=0.0)
    answer = await client.copilot_answer("chatwoot-conv-42", [{"role": "user", "content": "hi"}], 7)
    assert answer is None
    await client.aclose()


@respx.mock
async def test_copilot_answer_error_returns_none():
    respx.post(f"{PROTON_BASE}/assist/copilot").mock(return_value=httpx.Response(500))
    inner = httpx.AsyncClient(base_url=PROTON_BASE, headers={"x-api-key": "testkey"})
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="testkey", client=inner, ttl=0.0)
    answer = await client.copilot_answer("chatwoot-conv-42", [{"role": "user", "content": "hi"}], 7)
    assert answer is None
    await client.aclose()


# ---------------------------------------------------------------------------
# get_assistant_lifecycle_timing
# ---------------------------------------------------------------------------

_TIMING_INBOXES = {
    "inboxes": [
        {"inbox_id": 10, "assistant_id": "asst-abc",
         "idle_warn_minutes": 12, "idle_close_grace_minutes": 3,
         "idle_close_out_of_hours_grace_minutes": 0, "confirm_grace_minutes": 8,
         "assigned_idle_resolve_minutes": 45},
        {"inbox_id": 20, "assistant_id": "asst-xyz"},  # no timing keys
        {"inbox_id": 30, "idle_warn_minutes": "bad"},  # non-int -> None
    ]
}


@respx.mock
async def test_lifecycle_timing_full_row():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=_TIMING_INBOXES)
    )
    client = _make_client()
    assert await client.get_assistant_lifecycle_timing(10) == {
        "idle_warn_minutes": 12,
        "idle_close_grace_minutes": 3,
        "idle_close_out_of_hours_grace_minutes": 0,
        "confirm_grace_minutes": 8,
        "assigned_idle_resolve_minutes": 45,
        "idle_warning_message": None,
        "idle_close_message": None,
        "resolution_prompt_message": None,
        "assign_agent_message": None,
        "survey_ai_message": None,
        "survey_agent_message": None,
        "thanks_message": None,
        "inactivity_enabled": None,
    }


@respx.mock
async def test_lifecycle_timing_row_without_keys_is_all_none():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=_TIMING_INBOXES)
    )
    client = _make_client()
    assert await client.get_assistant_lifecycle_timing(20) == {
        "idle_warn_minutes": None,
        "idle_close_grace_minutes": None,
        "idle_close_out_of_hours_grace_minutes": None,
        "confirm_grace_minutes": None,
        "assigned_idle_resolve_minutes": None,
        "idle_warning_message": None,
        "idle_close_message": None,
        "resolution_prompt_message": None,
        "assign_agent_message": None,
        "survey_ai_message": None,
        "survey_agent_message": None,
        "thanks_message": None,
        "inactivity_enabled": None,
    }


@respx.mock
async def test_lifecycle_timing_coerces_non_int_to_none():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=_TIMING_INBOXES)
    )
    client = _make_client()
    assert (await client.get_assistant_lifecycle_timing(30))["idle_warn_minutes"] is None


@respx.mock
async def test_lifecycle_timing_unknown_inbox_returns_none():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=_TIMING_INBOXES)
    )
    client = _make_client()
    assert await client.get_assistant_lifecycle_timing(404) is None


@respx.mock
async def test_lifecycle_timing_http_error_returns_none():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(500, json={})
    )
    client = _make_client()
    assert await client.get_assistant_lifecycle_timing(10) is None


_TIMING_MSG_INBOXES = {
    "inboxes": [
        {"inbox_id": 40, "idle_warn_minutes": 3,
         "idle_warning_message": "Bye in {{minutes}}", "inactivity_enabled": False},
        {"inbox_id": 41, "inactivity_enabled": True},
    ]
}


@respx.mock
async def test_lifecycle_timing_includes_message_and_enabled():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=_TIMING_MSG_INBOXES)
    )
    client = _make_client()
    t = await client.get_assistant_lifecycle_timing(40)
    assert t["idle_warning_message"] == "Bye in {{minutes}}"
    assert t["inactivity_enabled"] is False


@respx.mock
async def test_lifecycle_timing_message_absent_is_none():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(
        return_value=httpx.Response(200, json=_TIMING_MSG_INBOXES)
    )
    client = _make_client()
    t = await client.get_assistant_lifecycle_timing(41)
    assert t["idle_warning_message"] is None
    assert t["inactivity_enabled"] is True


_MSG_ROW = {"inboxes": [{"inbox_id": 50,
    "idle_close_message": "Closed.", "thanks_message": "Ta", "survey_ai_message": ""}]}


@respx.mock
async def test_lifecycle_timing_all_message_keys():
    respx.get(f"{PROTON_BASE}/kb/inboxes").mock(return_value=httpx.Response(200, json=_MSG_ROW))
    client = _make_client()
    t = await client.get_assistant_lifecycle_timing(50)
    assert t["idle_close_message"] == "Closed."
    assert t["thanks_message"] == "Ta"
    assert t["survey_ai_message"] == ""          # empty string preserved (resolver treats as unset)
    assert t["assign_agent_message"] is None     # absent -> None
    assert t["resolution_prompt_message"] is None


# ---------------------------------------------------------------------------
# assign_agent
# ---------------------------------------------------------------------------


@respx.mock
async def test_assign_agent_posts_conversation_id():
    route = respx.post(f"{PROTON_BASE}/routing/assign").mock(
        return_value=httpx.Response(200, json={"assigned_agent_id": 9})
    )
    client = _make_client()
    await client.assign_agent(70)
    assert route.called
    assert route.calls.last.request.content == b'{"conversation_id":70}'


@respx.mock
async def test_assign_agent_failopen_on_error():
    respx.post(f"{PROTON_BASE}/routing/assign").mock(return_value=httpx.Response(500, json={}))
    client = _make_client()
    await client.assign_agent(70)  # must not raise


# ---------------------------------------------------------------------------
# has_pending_kb_documents
# ---------------------------------------------------------------------------


@respx.mock
async def test_has_pending_kb_documents_true_when_any_pending():
    respx.get(f"{PROTON_BASE}/kb/knowledge").mock(
        return_value=httpx.Response(200, json={"documents": [
            {"id": "1", "title": "A", "status": "indexed"},
            {"id": "2", "title": "B", "status": "pending"},
        ]})
    )
    client = _make_client()
    assert await client.has_pending_kb_documents() is True
    await client.aclose()


@respx.mock
async def test_has_pending_kb_documents_false_when_all_indexed():
    respx.get(f"{PROTON_BASE}/kb/knowledge").mock(
        return_value=httpx.Response(200, json={"documents": [
            {"id": "1", "title": "A", "status": "indexed"},
        ]})
    )
    client = _make_client()
    assert await client.has_pending_kb_documents() is False
    await client.aclose()


@respx.mock
async def test_has_pending_kb_documents_false_on_non_2xx():
    respx.get(f"{PROTON_BASE}/kb/knowledge").mock(return_value=httpx.Response(503))
    client = _make_client()
    assert await client.has_pending_kb_documents() is False
    await client.aclose()


@respx.mock
async def test_has_pending_kb_documents_false_on_connection_error():
    respx.get(f"{PROTON_BASE}/kb/knowledge").mock(side_effect=httpx.ConnectError("boom"))
    client = _make_client()
    assert await client.has_pending_kb_documents() is False
    await client.aclose()


@respx.mock
async def test_has_pending_kb_documents_false_on_bad_shape():
    respx.get(f"{PROTON_BASE}/kb/knowledge").mock(return_value=httpx.Response(200, json={"oops": []}))
    client = _make_client()
    assert await client.has_pending_kb_documents() is False
    await client.aclose()


# ---------------------------------------------------------------------------
# notify_email_escalation
# ---------------------------------------------------------------------------


@respx.mock
async def test_notify_email_escalation_posts_payload():
    route = respx.post(f"{PROTON_BASE}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="k")
    await client.notify_email_escalation(
        conversation_id=9, title="Late delivery", body="details",
        department="dept_apps", dealer="kl_pj",
    )
    assert route.called
    sent = route.calls[0].request
    import json as _json
    assert _json.loads(sent.content) == {
        "conversation_id": "9",
        "title": "Late delivery",
        "body": "details",
        "department": "dept_apps",
        "dealer": "kl_pj",
        # P2: sent so the backend can resolve the customer-ack transport.
        # None here means "caller did not say", which the backend reads as
        # Email -- the only channel that reached this endpoint before P2.
        "channel_type": None,
        # None means "caller did not say", which the backend reads as the
        # pre-2026-08-19 `Update on your case: {title}` subject.
        "customer_subject": None,
        # None means the acknowledgement is not threaded onto the customer's
        # own mail -- what every non-email inbox produces.
        "customer_in_reply_to": None,
    }


@respx.mock
async def test_notify_email_escalation_swallows_errors():
    respx.post(f"{PROTON_BASE}/escalation/notify").mock(
        return_value=httpx.Response(500)
    )
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="k")
    # Must not raise.
    await client.notify_email_escalation(
        conversation_id=9, title="t", body="b", department=None, dealer=None,
    )


@respx.mock
async def test_notify_email_escalation_sends_actor_and_sla_status_when_known():
    route = respx.post(f"{PROTON_BASE}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="k")
    await client.notify_email_escalation(
        conversation_id=9, title="t", body="b", department=None, dealer=None,
        actor_name="Siti Agent", actor_user_id=7, sla_status="SLA_BREACH_NO_RESPONSE",
    )
    import json as _json
    body = _json.loads(route.calls[0].request.content)
    assert body["actor_name"] == "Siti Agent"
    assert body["actor_user_id"] == 7
    assert body["sla_status"] == "SLA_BREACH_NO_RESPONSE"


@respx.mock
async def test_notify_email_escalation_sends_label_lists_when_given():
    """Task 8: every department and dealer label, so the backend can email
    only the ones not notified yet. Absent (see the exact-body test above)
    when the caller passes none, so that request is unchanged."""
    route = respx.post(f"{PROTON_BASE}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="k")
    await client.notify_email_escalation(
        conversation_id=9, title="t", body="b", department="apps", dealer="kl_pj",
        departments=["apps"], dealers=["kl_pj", "shah_alam"],
    )
    import json as _json
    body = _json.loads(route.calls[0].request.content)
    assert body["departments"] == ["apps"]
    assert body["dealers"] == ["kl_pj", "shah_alam"]


@respx.mock
async def test_notify_email_escalation_reports_a_round_the_backend_recorded():
    """R30: the backend's label path says when it recorded the round itself
    (targets and stamp), so the caller can skip its own stamp write."""
    respx.post(f"{PROTON_BASE}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok", "recorded": True})
    )
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="k")
    result = await client.notify_email_escalation(
        conversation_id=9, title="t", body="b", department=None, dealer=None,
    )
    assert result.accepted is True
    assert result.recorded is True


@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"status": "ok"}),  # today's body, or the flag off
        httpx.Response(200, json={"status": "ok", "recorded": "yes"}),  # only a real true
        httpx.Response(200, text="not json"),
    ],
)
async def test_notify_email_escalation_accepted_but_not_recorded(response):
    respx.post(f"{PROTON_BASE}/escalation/notify").mock(return_value=response)
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="k")
    result = await client.notify_email_escalation(
        conversation_id=9, title="t", body="b", department=None, dealer=None,
    )
    assert result.accepted is True and bool(result) is True
    assert result.recorded is False


@respx.mock
async def test_notify_email_escalation_failure_is_neither_accepted_nor_recorded():
    respx.post(f"{PROTON_BASE}/escalation/notify").mock(return_value=httpx.Response(503))
    client = ProtonConfigClient(base_url=PROTON_BASE, api_key="k")
    result = await client.notify_email_escalation(
        conversation_id=9, title="t", body="b", department=None, dealer=None,
    )
    assert result.accepted is False and bool(result) is False
    assert result.recorded is False


# ---------------------------------------------------------------------------
# Timeouts come from settings (Task 32 / FIX-57): 10.5 s /assist/suggest under
# load was dropped by the old hardcoded 10 s, and /escalation/contacts too.
# ---------------------------------------------------------------------------


def test_backend_timeout_from_settings():
    from app.config import get_settings

    s = get_settings()
    assert s.proton_backend_timeout_seconds == 10.0
    assert s.proton_backend_slow_timeout_seconds == 60.0
    assert s.proton_assist_timeout_seconds == 30.0

    client = ProtonConfigClient(
        base_url=PROTON_BASE, api_key="k", timeout=17.0, slow_timeout=77.0, assist_timeout=31.0
    )
    assert client._client.timeout.read == 17.0
    assert client._slow_timeout == 77.0
    assert client._assist_timeout == 31.0
    # defaults preserve today's behaviour
    default = ProtonConfigClient(base_url=PROTON_BASE, api_key="k")
    assert default._client.timeout.read == 10.0
    assert default._slow_timeout == 60.0


@respx.mock
async def test_slow_timeout_applies_to_chat_turn():
    route = respx.post(f"{PROTON_BASE}/chat/turn").mock(
        return_value=httpx.Response(200, json={"reply": "x"})
    )
    client = _make_client(slow_timeout=44.0)
    await client.chat_turn("s", "hi")
    assert route.calls.last.request.extensions["timeout"]["read"] == 44.0


@respx.mock
async def test_assist_timeout_override():
    route = respx.post(f"{PROTON_BASE}/assist/suggest").mock(
        return_value=httpx.Response(200, json={"draft": "hello"})
    )
    client = _make_client(timeout=10.0, assist_timeout=33.0)
    assert await client.suggest_reply("1", ["m"]) == "hello"
    assert route.calls.last.request.extensions["timeout"]["read"] == 33.0


def test_deps_wires_timeouts_from_settings(monkeypatch):
    from app.clients.deps import get_proton_config_client
    from app.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "proton_backend_url", PROTON_BASE)
    monkeypatch.setattr(s, "proton_backend_key", "k")
    monkeypatch.setattr(s, "proton_backend_timeout_seconds", 12.0)
    monkeypatch.setattr(s, "proton_backend_slow_timeout_seconds", 70.0)
    monkeypatch.setattr(s, "proton_assist_timeout_seconds", 35.0)
    get_proton_config_client.cache_clear()
    try:
        c = get_proton_config_client()
        assert c._client.timeout.read == 12.0
        assert c._slow_timeout == 70.0
        assert c._assist_timeout == 35.0
    finally:
        get_proton_config_client.cache_clear()
