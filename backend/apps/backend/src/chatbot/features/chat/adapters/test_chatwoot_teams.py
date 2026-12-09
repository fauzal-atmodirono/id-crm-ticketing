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
async def test_list_teams_returns_none_on_500_is_falsy() -> None:
    respx.get(f"{BASE}/teams").respond(500)
    assert not await _adapter().list_teams()


@pytest.mark.asyncio
@respx.mock
async def test_list_teams_returns_none_on_500() -> None:
    respx.get(f"{BASE}/teams").respond(500)
    assert await _adapter().list_teams() is None


@pytest.mark.asyncio
@respx.mock
async def test_list_team_member_ids_returns_none_on_500() -> None:
    respx.get(f"{BASE}/teams/4/team_members").respond(500)
    assert await _adapter().list_team_member_ids(4) is None


@pytest.mark.asyncio
@respx.mock
async def test_assign_conversation_assignee_only_single_post() -> None:
    route = respx.post(f"{BASE}/conversations/55/assignments").mock(
        return_value=httpx.Response(200, json={})
    )
    assert await _adapter().assign_conversation("55", assignee_id=21, team_id=None) is True
    assert [json.loads(c.request.content) for c in route.calls] == [{"assignee_id": 21}]


@pytest.mark.asyncio
@respx.mock
async def test_assign_conversation_person_first_then_team() -> None:
    """Minor 2: with a person, the person is assigned first and the team
    second. Team first would let Chatwoot's team auto-assign notify a random
    member before the real assignee lands."""
    route = respx.post(f"{BASE}/conversations/55/assignments").mock(
        return_value=httpx.Response(200, json={})
    )
    assert await _adapter().assign_conversation("55", assignee_id=21, team_id=4) is True
    assert [json.loads(c.request.content) for c in route.calls] == [
        {"assignee_id": 21},
        {"team_id": 4},
    ]


@pytest.mark.asyncio
@respx.mock
async def test_assign_conversation_team_post_still_made_when_person_post_fails() -> None:
    route = respx.post(f"{BASE}/conversations/55/assignments").mock(
        side_effect=[httpx.Response(500), httpx.Response(200, json={})]
    )
    assert await _adapter().assign_conversation("55", assignee_id=21, team_id=4) is False
    assert [json.loads(c.request.content) for c in route.calls] == [
        {"assignee_id": 21},
        {"team_id": 4},
    ]


@pytest.mark.asyncio
@respx.mock
async def test_assign_conversation_false_when_first_post_fails() -> None:
    respx.post(f"{BASE}/conversations/55/assignments").respond(500)
    assert await _adapter().assign_conversation("55", assignee_id=21, team_id=4) is False


@pytest.mark.asyncio
async def test_add_labels_never_raises() -> None:
    a = _adapter()

    async def boom(*_a, **_k):
        raise RuntimeError("x")

    a._post_labels_union = boom  # type: ignore[method-assign]
    await a.add_labels("55", ["l2_callback"])


@pytest.mark.asyncio
@respx.mock
async def test_add_labels_skips_the_write_when_labels_cannot_be_read() -> None:
    """Final review I3: Chatwoot's labels POST replaces the whole set, so a
    write after a failed read would wipe every other label."""
    respx.get(f"{BASE}/conversations/55/labels").respond(500)
    post = respx.post(f"{BASE}/conversations/55/labels").respond(200, json={})
    await _adapter().add_labels("55", ["l2_callback"])
    assert post.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_add_labels_unions_with_the_current_set() -> None:
    respx.get(f"{BASE}/conversations/55/labels").respond(200, json={"payload": ["vip"]})
    post = respx.post(f"{BASE}/conversations/55/labels").respond(200, json={})
    await _adapter().add_labels("55", ["l2_callback"])
    assert [json.loads(c.request.content) for c in post.calls] == [
        {"labels": ["vip", "l2_callback"]}
    ]


@pytest.mark.asyncio
@respx.mock
async def test_assign_conversation_null_body_is_success() -> None:
    """Minor 1: Chatwoot answers `{"assignee_id": null}` with a JSON `null`
    body. A 2xx is a success whatever its body."""
    route = respx.post(f"{BASE}/conversations/55/assignments").mock(
        return_value=httpx.Response(
            200, content=b"null", headers={"content-type": "application/json"}
        )
    )
    assert await _adapter().assign_conversation("55", assignee_id=None, team_id=4) is True
    assert route.call_count == 2
