"""The case history the dealer & team email carries: public thread plus marked notes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from chatbot.features.chat.case_history import build_history, history_entry
from chatbot.features.chat.case_notes import build_note

SETTINGS = SimpleNamespace(reporting_timezone="UTC")
T0 = 1765357320


def _msg(i: int, mtype: int, text: str | None, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": i,
        "message_type": mtype,
        "content": text,
        "private": False,
        "created_at": T0 + i * 60,
        "sender": {"type": "contact", "name": "Ahmad"}
        if mtype == 0
        else {"type": "user", "name": "Yuda"},
    }
    base.update(kw)
    return base


def _paged(pages: dict[str, list[dict[str, Any]]], calls: list[str] | None = None):
    async def request(method: str, path: str, _body: Any = None) -> Any:
        if calls is not None:
            calls.append(path)
        key = path.split("?", 1)[1] if "?" in path else ""
        return {"payload": pages.get(key, [])}

    return request


async def _history(messages: list[dict[str, Any]], **kw: Any):
    return await build_history(_paged({"": messages}), "335", settings=SETTINGS, **kw)


async def test_history_newest_first() -> None:
    h = await _history([_msg(2, 1, "second"), _msg(1, 0, "first"), _msg(3, 0, "third")])
    assert [e.text for e in h] == ["third", "second", "first"]


async def test_unmarked_private_notes_excluded() -> None:
    h = await _history([_msg(1, 1, "internal only", private=True), _msg(2, 0, "hi")])
    assert [e.text for e in h] == ["hi"]


async def test_dealer_reply_and_escalation_included() -> None:
    dealer = build_note(
        "dealer_reply", "Part arrives Monday.", sender="Komang <k@d.example>", mode="first_line"
    )
    sent = build_note(
        "escalation_sent",
        "Please check.",
        sender="Yuda",
        groups=[["pic@p.example"], ["pj@d.example"]],
        mode="content_attributes",
    )
    h = await _history(
        [
            _msg(1, 1, dealer["content"], private=True),
            _msg(
                2, 1, sent["content"], private=True, content_attributes=sent["content_attributes"]
            ),
        ]
    )
    by_kind = {e.kind: e for e in h}
    assert by_kind["dealer_reply"].who == "Komang"
    assert by_kind["dealer_reply"].to is None
    assert by_kind["dealer_reply"].text == "Part arrives Monday."
    assert by_kind["escalation_sent"].to == "pic@p.example, pj@d.example"
    assert by_kind["escalation_sent"].who == "Yuda"
    assert by_kind["escalation_sent"].text == "Please check."


async def test_quoted_trail_removed() -> None:
    h = await _history([_msg(1, 0, "Yes.\n\nOn Tue, Proton wrote:\n> old")])
    assert h[0].text == "Yes."


async def test_agent_reply_goes_to_customer_name() -> None:
    h = await _history([_msg(1, 1, "On it")], customer_name="Ahmad")
    assert (h[0].kind, h[0].to, h[0].who) == ("agent", "Ahmad", "Yuda")
    h = await _history([_msg(1, 1, "On it")])
    assert h[0].to == "Customer"


async def test_pages_past_twenty_messages() -> None:
    def page(lo: int, hi: int) -> list[dict[str, Any]]:
        return [_msg(i, 0, f"m{i}") for i in range(lo, hi + 1)]

    calls: list[str] = []
    request = _paged({"": page(41, 60), "before=41": page(21, 40), "before=21": page(1, 20)}, calls)
    h = await build_history(request, "335", settings=SETTINGS)
    assert len(h) == 50
    assert h[0].text == "m60"
    assert any(c.endswith("?before=41") for c in calls)
    assert any(c.endswith("?before=21") for c in calls)
    assert not any(c.endswith("?before=1") for c in calls)


async def test_attachment_only_message_named() -> None:
    one = _msg(1, 0, "", attachments=[{"file_type": "image", "file_name": "dashboard.jpg"}])
    doc = _msg(2, 0, None, attachments=[{"file_type": "file", "file_name": "invoice.pdf"}])
    many = _msg(
        3,
        0,
        "",
        attachments=[
            {"file_name": "a.jpg", "file_type": "image"},
            {"file_name": "b.pdf", "file_type": "file"},
            {"file_name": "c.png", "content_type": "image/png"},
        ],
    )
    h = await _history([one, doc, many])
    assert [e.text for e in h] == [
        "sent 3 files (a.jpg, b.pdf, c.png)",
        "sent a file (invoice.pdf)",
        "sent a photo (dashboard.jpg)",
    ]


async def test_empty_message_dropped() -> None:
    assert await _history([_msg(1, 0, "  ")]) == []


async def test_activity_rows_excluded() -> None:
    h = await _history([_msg(1, 2, "Yuda assigned"), _msg(2, 3, "template"), _msg(3, 0, "hi")])
    assert [e.text for e in h] == ["hi"]


async def test_long_text_capped() -> None:
    h = await _history([_msg(1, 0, "x" * 5000)])
    assert len(h[0].text) == 2001
    assert h[0].text.endswith("…")


async def test_chatwoot_failure_gives_empty_history() -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("down")

    assert await build_history(boom, "335", settings=SETTINGS) == []


def test_history_entry_default_sender_for_team_message() -> None:
    note = build_note(
        "team_message", "Hello", sender="", groups=[["a@x.example"]], mode="first_line"
    )
    entry = history_entry(
        _msg(1, 1, note["content"], private=True), tz=ZoneInfo("UTC"), customer_name=None
    )
    assert entry is not None
    assert (entry.who, entry.to, entry.kind) == ("Proton CRM", "a@x.example", "team_message")


async def test_proton_lifecycle_notices_excluded_from_case_history() -> None:
    h = await _history(
        [
            _msg(1, 0, "No 4G. What should I do now"),
            _msg(
                2,
                1,
                "Your chat will close shortly if we do not hear from you",
                content_attributes={"proton_lifecycle": True},
            ),
            _msg(
                3,
                1,
                "Closed due to inactivity",
                content_attributes={"proton_lifecycle": True},
            ),
            _msg(4, 1, "Hi Jinny, let me check your SIM provisioning."),
        ]
    )
    assert [e.text for e in h] == [
        "Hi Jinny, let me check your SIM provisioning.",
        "No 4G. What should I do now",
    ]
