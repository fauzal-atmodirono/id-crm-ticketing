"""The master/child case links API: what it shows, which links it refuses,
and what a link or an unlink writes (attribute, notes on both cases, audit).

The fake Chatwoot holds several conversations and really applies attribute
merges, so the conversation filter finds a child the moment it is linked,
exactly like Chatwoot's own filter on ``master_case_id``.
"""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.authz.data_scope import Scope
from chatbot.features.chat import master_child
from chatbot.features.chat.master_child_router import build_master_child_router
from chatbot.platform.config import Settings

_AUTH = {
    "x-chatwoot-access-token": "tok",
    "x-chatwoot-client": "cli",
    "x-chatwoot-uid": "agent@proton.local",
}


@pytest.fixture(autouse=True)
def _fresh_definition_memo() -> None:
    master_child.reset_definition_memo()


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"rbac_enabled": True, "master_child_cases_enabled": True}
    base.update(kw)
    return Settings(_env_file=None, **base)


def _conv(
    conv_id: int,
    *,
    status: str = "open",
    name: str = "Ahmad",
    channel: str = "Channel::Whatsapp",
    inbox_id: int = 4,
    attrs: dict[str, Any] | None = None,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": conv_id,
        "status": status,
        "inbox_id": inbox_id,
        "meta": {"channel": channel, "sender": {"id": conv_id + 1000, "name": name}},
        "custom_attributes": dict(attrs or {}),
        "labels": list(labels or []),
    }


class FakeChatwoot:
    def __init__(self, *convs: dict[str, Any], definition: bool = True) -> None:
        self.convs = {c["id"]: c for c in convs}
        self.definitions = [{"attribute_key": master_child.MASTER_ATTR}] if definition else []
        self.calls: list[tuple[Any, ...]] = []
        self.notes: list[tuple[str, str]] = []
        self.merge_lands = True
        self.filter_fails = False

    async def request(  # noqa: PLR0911 - one return per faked endpoint
        self, method: str, path: str, payload: Any = None, **_: Any
    ) -> Any:
        self.calls.append(("request", method, path, copy.deepcopy(payload)))
        if method == "GET" and path.startswith("/conversations/"):
            conv = self.convs.get(int(path.rsplit("/", 1)[1]))
            return copy.deepcopy(conv) if conv else None
        if method == "POST" and path.startswith("/conversations/filter"):
            if self.filter_fails or not self.definitions:
                return None
            row = payload["payload"][0]
            wanted = row["values"][0]
            page = int(path.split("page=")[1]) if "page=" in path else 1
            hits = [
                copy.deepcopy(c)
                for c in self.convs.values()
                if c["custom_attributes"].get(row["attribute_key"]) == wanted
            ]
            return {"payload": hits[(page - 1) * 25 : page * 25]}
        if path == "/agents":
            return [{"id": 17, "name": "Yuda"}]
        if path.startswith("/custom_attribute_definitions"):
            if method == "GET":
                return copy.deepcopy(self.definitions)
            self.definitions.append(payload["custom_attribute_definition"])
            return {"id": 9}
        return None

    async def merge(self, conv_id: str, attrs: dict[str, Any]) -> None:
        self.calls.append(("merge", conv_id, copy.deepcopy(attrs)))
        if self.merge_lands:
            self.convs[int(conv_id)]["custom_attributes"].update(copy.deepcopy(attrs))

    async def note(self, conv_id: str, text: str) -> None:
        self.calls.append(("note", conv_id, text))
        self.notes.append((conv_id, text))

    def merges(self) -> list[tuple[Any, ...]]:
        return [c for c in self.calls if c[0] == "merge"]


class FakeAudit:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    async def append(self, entry: Any) -> None:
        self.rows.append(entry)


def _client(
    cw: FakeChatwoot,
    settings: Settings | None = None,
    *,
    perms: frozenset[str] = frozenset({"cases.manage"}),
    scope: Scope | None = None,
    audit: FakeAudit | None = None,
) -> TestClient:
    validator = AsyncMock()
    validator.resolve_identity.return_value = (17, False)
    repo = AsyncMock()
    repo.permissions_for_user.return_value = set(perms)
    repo.effective_scope.return_value = scope or Scope()
    app = FastAPI()
    app.include_router(
        build_master_child_router(
            chatwoot_request=cw.request,
            settings=settings or _settings(),
            merge_attributes=cw.merge,
            post_private_note=cw.note,
            audit=audit,
            repo=repo,
            validator=validator,
        )
    )
    return TestClient(app)


def _link(client: TestClient, child: int, master: Any) -> Any:
    return client.post(f"/case-links/{child}/master", json={"master_id": master}, headers=_AUTH)


# --- GET ---------------------------------------------------------------------


def test_a_plain_case_can_be_linked_and_has_nothing_else() -> None:
    cw = FakeChatwoot(_conv(335))
    res = _client(cw).get("/case-links/335", headers=_AUTH)
    assert res.status_code == 200
    assert res.json() == {
        "case_no": 335,
        "status": "open",
        "master": None,
        "children": [],
        "hidden_children": 0,
        "suggestions": [],
        "can_link": True,
        "can_unlink": False,
    }
    assert all(c[1] in ("GET", "POST") for c in cw.calls if c[0] == "request")
    assert cw.merges() == [] and cw.notes == []


def test_a_master_lists_its_children_with_channel_customer_and_status() -> None:
    cw = FakeChatwoot(
        _conv(300, name="Ahmad"),
        _conv(336, name="Siti", channel="Channel::Email", attrs={"master_case_id": 300}),
        _conv(340, name="Raj", status="resolved", attrs={"master_case_id": 300}),
        _conv(341, attrs={"master_case_id": 999}),
    )
    body = _client(cw).get("/case-links/300", headers=_AUTH).json()
    assert body["children"] == [
        {"id": 336, "status": "open", "channel": "Email", "customer": "Siti"},
        {"id": 340, "status": "resolved", "channel": "WhatsApp", "customer": "Raj"},
    ]
    # A master cannot become a child.
    assert body["can_link"] is False
    assert body["can_unlink"] is False


def test_a_child_shows_its_master_and_may_be_unlinked() -> None:
    cw = FakeChatwoot(
        _conv(300, name="Ahmad"),
        _conv(336, attrs={"master_case_id": 300}),
    )
    body = _client(cw).get("/case-links/336", headers=_AUTH).json()
    assert body["master"] == {
        "id": 300,
        "status": "open",
        "channel": "WhatsApp",
        "customer": "Ahmad",
    }
    assert body["can_link"] is False
    assert body["can_unlink"] is True
    assert body["children"] == []


def test_a_resolved_child_can_no_longer_be_unlinked() -> None:
    cw = FakeChatwoot(_conv(300), _conv(336, status="resolved", attrs={"master_case_id": 300}))
    body = _client(cw).get("/case-links/336", headers=_AUTH).json()
    assert body["can_unlink"] is False


def test_possible_duplicate_suggests_the_older_open_case() -> None:
    cw = FakeChatwoot(
        _conv(300),
        _conv(301, status="resolved"),
        _conv(
            335,
            labels=["possible_duplicate"],
            attrs={"related_case_ids": "301,300"},
        ),
    )
    body = _client(cw).get("/case-links/335", headers=_AUTH).json()
    assert body["suggestions"] == [{"id": 300, "status": "open", "customer": "Ahmad"}]


def test_a_suggestion_that_is_itself_a_child_points_at_its_master() -> None:
    cw = FakeChatwoot(
        _conv(290),
        _conv(300, attrs={"master_case_id": 290}),
        _conv(335, labels=["possible_duplicate"], attrs={"related_case_ids": "300"}),
    )
    body = _client(cw).get("/case-links/335", headers=_AUTH).json()
    assert [s["id"] for s in body["suggestions"]] == [290]


def test_no_suggestion_without_the_duplicate_label() -> None:
    cw = FakeChatwoot(_conv(300), _conv(335, attrs={"related_case_ids": "300"}))
    assert _client(cw).get("/case-links/335", headers=_AUTH).json()["suggestions"] == []


def test_a_child_outside_the_callers_scope_is_counted_not_shown() -> None:
    cw = FakeChatwoot(
        _conv(300),
        _conv(336, attrs={"master_case_id": 300}),
        _conv(337, inbox_id=9, attrs={"master_case_id": 300}),
    )
    client = _client(
        cw,
        _settings(data_scoped_rbac_enabled=True),
        scope=Scope.build(inbox_ids=[4]),
    )
    body = client.get("/case-links/300", headers=_AUTH).json()
    assert [c["id"] for c in body["children"]] == [336]
    assert body["hidden_children"] == 1


def test_flag_off_is_404_before_auth() -> None:
    cw = FakeChatwoot(_conv(335))
    res = _client(cw, _settings(master_child_cases_enabled=False)).get("/case-links/335")
    assert res.status_code == 404
    assert cw.calls == []


def test_without_cases_manage_is_403() -> None:
    cw = FakeChatwoot(_conv(335))
    res = _client(cw, perms=frozenset()).get("/case-links/335", headers=_AUTH)
    assert res.status_code == 403


def test_conversation_outside_scope_is_404() -> None:
    cw = FakeChatwoot(_conv(335, inbox_id=9))
    client = _client(cw, _settings(data_scoped_rbac_enabled=True), scope=Scope.build(inbox_ids=[4]))
    assert client.get("/case-links/335", headers=_AUTH).status_code == 404


# --- POST: link --------------------------------------------------------------


def test_link_writes_the_attribute_then_notes_both_cases_and_audits() -> None:
    cw = FakeChatwoot(_conv(300), _conv(336))
    audit = FakeAudit()
    res = _link(_client(cw, audit=audit), 336, 300)

    assert res.status_code == 200
    body = res.json()
    assert body["master"]["id"] == 300 and body["can_unlink"] is True
    assert cw.convs[336]["custom_attributes"]["master_case_id"] == 300
    assert cw.merges() == [("merge", "336", {"master_case_id": 300})]
    notes = dict(cw.notes)
    assert notes["336"].startswith("Linked to master case #300 by Yuda.")
    assert notes["300"] == "Case #336 was linked to this case as a child case by Yuda."
    # The attribute is written before any note.
    kinds = [c[0] for c in cw.calls if c[0] in ("merge", "note")]
    assert kinds == ["merge", "note", "note"]
    assert len(audit.rows) == 1
    row = audit.rows[0]
    assert row.event_type == "case_link"
    assert row.target == "conversation:336"
    assert row.actor_user_id == 17
    assert row.after == {"master_case_id": 300}


def test_link_accepts_a_hash_prefixed_case_number() -> None:
    cw = FakeChatwoot(_conv(300), _conv(336))
    assert _link(_client(cw), 336, "#300").status_code == 200


def test_linking_again_to_the_same_master_writes_nothing() -> None:
    cw = FakeChatwoot(_conv(300), _conv(336, attrs={"master_case_id": 300}))
    res = _link(_client(cw), 336, 300)
    assert res.status_code == 200
    assert cw.merges() == [] and cw.notes == []


@pytest.mark.parametrize(
    ("convs", "child", "master", "status", "reason"),
    [
        ([_conv(336)], 336, 336, 422, "A case cannot be its own master."),
        (
            [_conv(290), _conv(300), _conv(336, attrs={"master_case_id": 290})],
            336,
            300,
            409,
            "Case #336 is already handled under master case #290. Unlink it first.",
        ),
        (
            [_conv(300), _conv(336, status="resolved")],
            336,
            300,
            409,
            "Case #336 is resolved, so it cannot be linked.",
        ),
        (
            [_conv(300), _conv(336), _conv(337, attrs={"master_case_id": 336})],
            336,
            300,
            409,
            "Case #336 is a master case with 1 child case, so it cannot become a child.",
        ),
        (
            [_conv(290), _conv(300, attrs={"master_case_id": 290}), _conv(336)],
            336,
            300,
            409,
            "Case #300 is itself handled under master case #290. Link to case #290 instead.",
        ),
        (
            [_conv(300, status="resolved"), _conv(336)],
            336,
            300,
            409,
            "Case #300 is resolved, so it cannot be a master case.",
        ),
        ([_conv(336)], 336, 300, 404, "Case #300 was not found."),
    ],
)
def test_link_rules(
    convs: list[dict[str, Any]], child: int, master: int, status: int, reason: str
) -> None:
    cw = FakeChatwoot(*convs)
    res = _link(_client(cw), child, master)
    assert res.status_code == status
    assert res.json()["detail"] == reason
    assert cw.merges() == [] and cw.notes == []


def test_link_refuses_a_bad_case_number() -> None:
    cw = FakeChatwoot(_conv(336))
    assert _link(_client(cw), 336, "abc").status_code == 422


def test_master_outside_the_callers_scope_is_404() -> None:
    cw = FakeChatwoot(_conv(300, inbox_id=9), _conv(336))
    client = _client(cw, _settings(data_scoped_rbac_enabled=True), scope=Scope.build(inbox_ids=[4]))
    res = _link(client, 336, 300)
    assert res.status_code == 404
    assert cw.merges() == []


def test_link_fails_closed_when_children_cannot_be_checked() -> None:
    """Unknown children could make a master a child (two levels): refuse."""
    cw = FakeChatwoot(_conv(300), _conv(336))
    cw.filter_fails = True
    res = _link(_client(cw), 336, 300)
    assert res.status_code == 502
    assert cw.merges() == []


def test_link_creates_the_attribute_definition_when_missing() -> None:
    cw = FakeChatwoot(_conv(300), _conv(336), definition=False)
    res = _link(_client(cw), 336, 300)
    assert res.status_code == 200
    posted = [c for c in cw.calls if c[1] == "POST" and c[2] == "/custom_attribute_definitions"]
    assert len(posted) == 1
    definition = posted[0][3]["custom_attribute_definition"]
    assert definition["attribute_key"] == "master_case_id"
    assert definition["attribute_display_type"] == "number"
    assert definition["attribute_model"] == "conversation_attribute"


def test_link_that_does_not_land_is_502_and_posts_no_note() -> None:
    cw = FakeChatwoot(_conv(300), _conv(336))
    cw.merge_lands = False
    res = _link(_client(cw), 336, 300)
    assert res.status_code == 502
    assert cw.notes == []


# --- DELETE: unlink ----------------------------------------------------------


def test_unlink_clears_the_attribute_and_notes_both_cases() -> None:
    cw = FakeChatwoot(_conv(300), _conv(336, attrs={"master_case_id": 300}))
    audit = FakeAudit()
    res = _client(cw, audit=audit).delete("/case-links/336/master", headers=_AUTH)
    assert res.status_code == 200
    assert res.json()["master"] is None and res.json()["can_link"] is True
    assert cw.convs[336]["custom_attributes"]["master_case_id"] is None
    notes = dict(cw.notes)
    assert notes["336"].startswith("Unlinked from master case #300 by Yuda.")
    assert notes["300"] == "Case #336 was unlinked from this case by Yuda."
    assert audit.rows[0].event_type == "case_unlink"
    assert audit.rows[0].before == {"master_case_id": 300}


def test_unlink_of_a_case_with_no_master_writes_nothing() -> None:
    cw = FakeChatwoot(_conv(336))
    res = _client(cw).delete("/case-links/336/master", headers=_AUTH)
    assert res.status_code == 200
    assert cw.merges() == [] and cw.notes == []


def test_unlink_of_a_resolved_child_is_refused() -> None:
    cw = FakeChatwoot(_conv(300), _conv(336, status="resolved", attrs={"master_case_id": 300}))
    res = _client(cw).delete("/case-links/336/master", headers=_AUTH)
    assert res.status_code == 409
    assert res.json()["detail"] == "Case #336 is resolved, so its master link is kept."
    assert cw.merges() == []


def test_post_and_delete_need_cases_manage() -> None:
    cw = FakeChatwoot(_conv(300), _conv(336, attrs={"master_case_id": 300}))
    client = _client(cw, perms=frozenset({"cases.view"}))
    assert _link(client, 336, 300).status_code == 403
    assert client.delete("/case-links/336/master", headers=_AUTH).status_code == 403
