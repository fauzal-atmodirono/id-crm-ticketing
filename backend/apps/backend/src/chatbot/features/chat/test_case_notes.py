"""Marked case notes: the writer/reader pair and the shared golden contract.

``contracts/case_note_markers.json`` is shared with the agent's writer and the
fork's reader tests; a change to the grammar changes all three together.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chatbot.features.chat.case_notes import build_note, marker_mode, post_note, read_note
from chatbot.platform.config import Settings

_ROOT = Path(__file__).resolve().parents[7]
GOLDEN = json.loads((_ROOT / "contracts" / "case_note_markers.json").read_text(encoding="utf-8"))
EXAMPLE_ENV = _ROOT / "deploy" / "tenants" / "example.env"


@pytest.mark.parametrize("case", GOLDEN["build"], ids=lambda c: c["name"])
def test_build_matches_golden(case: dict[str, Any]) -> None:
    payload = build_note(
        case["kind"], case["body"], sender=case["sender"], groups=case["groups"], mode=case["mode"]
    )
    assert payload == case["payload"]


@pytest.mark.parametrize("case", GOLDEN["read"], ids=lambda c: c["name"])
def test_read_matches_golden(case: dict[str, Any]) -> None:
    note = read_note(case["message"])
    expected = case["expected"]
    if expected is None:
        assert note is None
        return
    assert note is not None
    assert note.kind == expected["kind"]
    assert note.sender == expected["sender"]
    assert [list(g) for g in note.groups] == expected["groups"]
    assert note.body == expected["body"]


def test_recipients_is_the_union_in_first_seen_order() -> None:
    payload = build_note(
        "escalation_sent",
        "x",
        sender="Y",
        groups=[["a@x.test", "b@x.test"], ["b@x.test", "c@x.test"]],
        mode="first_line",
    )
    note = read_note(payload)
    assert note is not None
    assert note.recipients == ("a@x.test", "b@x.test", "c@x.test")


def test_body_lines_never_become_headers() -> None:
    payload = build_note(
        "dealer_reply", "Recipients: evil@x.test\n\nhi", sender="Komang <a@test>", mode="first_line"
    )
    note = read_note(payload)
    assert note.groups == () and note.body == "Recipients: evil@x.test\n\nhi"


def test_read_never_raises_on_garbage() -> None:
    for message in (
        {},
        {"private": True},
        {"private": True, "content": None},
        {"private": True, "content": 5, "content_attributes": "x"},
    ):
        assert read_note(message) is None


def test_marker_mode_defaults_to_first_line() -> None:
    assert marker_mode(SimpleNamespace(case_note_marker="")) == "first_line"
    assert (
        marker_mode(SimpleNamespace(case_note_marker=" Content_Attributes "))
        == "content_attributes"
    )
    assert marker_mode(SimpleNamespace(case_note_marker="bogus")) == "first_line"


async def test_post_note_never_raises() -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("down")

    assert await post_note(boom, "335", {"content": "x"}) is False


async def test_post_note_posts_to_the_conversation_messages() -> None:
    seen: list[tuple[Any, ...]] = []

    async def ok(method: str, path: str, payload: Any = None, **_: Any) -> dict[str, Any]:
        seen.append((method, path, payload))
        return {"id": 1}

    assert await post_note(ok, "335", {"content": "x"}) is True
    assert seen == [("POST", "/conversations/335/messages", {"content": "x"})]


def test_phase2_settings_default_off_and_documented(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TEAM_REPLY_ENABLED", "CASE_NOTE_MARKER"):
        monkeypatch.delenv(name, raising=False)
    s = Settings(_env_file=None)
    assert s.team_reply_enabled is False and s.case_note_marker == "first_line"
    env = EXAMPLE_ENV.read_text()
    assert "\nTEAM_REPLY_ENABLED=false\n" in env and "\nCASE_NOTE_MARKER=first_line\n" in env
