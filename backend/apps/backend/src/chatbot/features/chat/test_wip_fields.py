"""Task 26b -- the WIP attribute-definition ensure step."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import respx

from chatbot.features.chat import wip_fields

BASE = "http://cw.test/api/v1/accounts/7"
DEFS = f"{BASE}/custom_attribute_definitions"


def _settings(enabled: bool = True):
    return SimpleNamespace(
        wip_fields_definitions_enabled=enabled,
        chatwoot_api_url="http://cw.test",
        chatwoot_api_token="tok",
        chatwoot_account_id=7,
    )


def _row(key: str, model: str = "conversation_attribute") -> dict:
    return {"id": 1, "attribute_key": key, "attribute_model": model}


@respx.mock
async def test_missing_definitions_are_created_once():
    get = respx.get(DEFS).mock(return_value=httpx.Response(200, json=[]))
    post = respx.post(DEFS).mock(return_value=httpx.Response(200, json={}))

    created = await wip_fields.ensure_wip_definitions(_settings())

    assert sorted(created) == sorted(wip_fields.WIP_ATTRIBUTES)
    assert get.call_count == 1
    assert post.call_count == 4  # + temp_close_reason (Task 29)
    bodies = [json.loads(c.request.content)["custom_attribute_definition"] for c in post.calls]
    by_key = {b["attribute_key"]: b for b in bodies}
    assert by_key["delay_reason"]["attribute_display_name"] == "Delay reason"
    assert by_key["wip_action_taken"]["attribute_display_name"] == "Action taken"
    assert by_key["wip_next_action"]["attribute_display_name"] == "Next action"
    assert by_key["temp_close_reason"]["attribute_display_name"] == "Temp close reason"
    assert all(b["attribute_display_type"] == "text" for b in bodies)
    assert all(b["attribute_model"] == "conversation_attribute" for b in bodies)


@respx.mock
async def test_existing_definitions_are_left_alone():
    respx.get(DEFS).mock(
        return_value=httpx.Response(200, json=[_row(k) for k in wip_fields.WIP_ATTRIBUTES])
    )
    post = respx.post(DEFS).mock(return_value=httpx.Response(200, json={}))

    created = await wip_fields.ensure_wip_definitions(_settings())

    assert created == []
    assert post.call_count == 0


@respx.mock
async def test_flag_off_creates_nothing():
    get = respx.get(DEFS).mock(return_value=httpx.Response(200, json=[]))
    post = respx.post(DEFS).mock(return_value=httpx.Response(200, json={}))

    created = await wip_fields.ensure_wip_definitions(_settings(enabled=False))

    assert created == []
    assert get.call_count == 0
    assert post.call_count == 0


@respx.mock
async def test_a_failed_chatwoot_call_does_not_stop_boot():
    respx.get(DEFS).mock(return_value=httpx.Response(500))
    assert await wip_fields.ensure_wip_definitions(_settings()) == []

    respx.get(DEFS).mock(side_effect=httpx.ConnectError("down"))
    assert await wip_fields.ensure_wip_definitions(_settings()) == []

    # The boot wrapper never raises either.
    await wip_fields.run_at_startup(_settings())


@respx.mock
async def test_only_the_three_named_attributes_are_ever_written():
    # One of ours exists, an unrelated one exists, another model shares a key.
    respx.get(DEFS).mock(
        return_value=httpx.Response(
            200,
            json=[
                _row("delay_reason"),
                _row("case_category"),
                _row("wip_next_action", "contact_attribute"),
            ],
        )
    )
    route = respx.route(url__startswith=DEFS).mock(return_value=httpx.Response(200, json={}))

    await wip_fields.ensure_wip_definitions(_settings())

    writes = [c.request for c in route.calls if c.request.method != "GET"]
    assert {r.method for r in writes} == {"POST"}  # never PATCH/PUT/DELETE
    keys = {json.loads(r.content)["custom_attribute_definition"]["attribute_key"] for r in writes}
    assert keys == {"wip_action_taken", "wip_next_action", "temp_close_reason"}
    assert keys <= set(wip_fields.WIP_ATTRIBUTES)


def test_keys_match_what_case_fields_uses():
    from chatbot.features.chat.case_fields import CASE_FIELDS

    for key in wip_fields.WIP_ATTRIBUTES:
        assert key in CASE_FIELDS
        assert CASE_FIELDS[key].type == "string"
        assert not CASE_FIELDS[key].choices


def test_flag_defaults_off():
    from chatbot.platform.config import Settings

    assert Settings.model_fields["wip_fields_definitions_enabled"].default is False
