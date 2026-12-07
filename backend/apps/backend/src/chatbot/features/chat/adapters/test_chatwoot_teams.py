from __future__ import annotations

import json

import httpx
import pytest
import respx

from chatbot.features.chat.adapters.chatwoot import ChatwootAdapter
from chatbot.platform.config import Settings

BASE = "http://cw.test/api/v1/accounts/1"


def _adapter() -> ChatwootAdapter:
    return ChatwootAdapter(
        Settings(
            _env_file=None,
            chatwoot_api_url="http://cw.test",
            chatwoot_api_token="t",
            chatwoot_account_id=1,
            chatwoot_enabled=True,
        )
    )


@pytest.mark.asyncio
@respx.mock
async def test_list_teams_parses_id_and_name() -> None:
    respx.get(f"{BASE}/teams").respond(
        200, json=[{"id": 4, "name": "L2 Support", "description": "x"}]
    )
    assert await _adapter().list_teams() == [{"id": 4, "name": "L2 Support"}]


@pytest.mark.asyncio
@respx.mock
async def test_list_team_member_ids_returns_user_ids() -> None:
    respx.get(f"{BASE}/teams/4/team_members").respond(
        200, json=[{"id": 7, "name": "A"}, {"id": 9, "name": "B"}]
    )
    assert await _adapter().list_team_member_ids(4) == [7, 9]


@pytest.mark.asyncio
@respx.mock
async def test_assign_conversation_team_then_clear_assignee() -> None:
    route = respx.post(f"{BASE}/conversations/55/assignments").mock(
        return_value=httpx.Response(200, json={})
    )
    ok = await _adapter().assign_conversation("55", assignee_id=None, team_id=4)
    assert ok is True
    bodies = [json.loads(c.request.content) for c in route.calls]
    assert bodies == [{"team_id": 4}, {"assignee_id": None}]


@pytest.mark.asyncio
@respx.mock
async def test_list_teams_returns_empty_on_500() -> None:
    respx.get(f"{BASE}/teams").respond(500)
    assert await _adapter().list_teams() == []
