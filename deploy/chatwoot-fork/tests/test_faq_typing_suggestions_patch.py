"""Fork patch 0118 (roadmap M3, MOM 10 Dec #38): debounced FAQ suggestions while
typing in ReplyTopPanel.vue.
"""

from __future__ import annotations

from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
P0118 = FORK / "patches" / "0118-faq-typing-suggestions.patch"
PANEL = "app/javascript/dashboard/components/widgets/WootWriter/ReplyTopPanel.vue"


def _added() -> str:
    return "\n".join(
        line[1:]
        for line in P0118.read_text().splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


def test_touches_reply_top_panel_and_reply_box():
    files = [
        l.split(" b/", 1)[1]
        for l in P0118.read_text().splitlines()
        if l.startswith("diff --git ")
    ]
    assert files == [
        PANEL,
        "app/javascript/dashboard/components/widgets/conversation/ReplyBox.vue",
    ]


def test_debounces_600ms_requires_12_chars_and_skips_private_notes():
    added = _added()
    assert "const FAQ_TYPING_DEBOUNCE_MS = 600;" in added
    assert "const FAQ_TYPING_MIN_CHARS = 12;" in added
    assert "mode === REPLY_EDITOR_MODES.NOTE" in added
    assert "draft.length < FAQ_TYPING_MIN_CHARS" in added
    assert "&limit=3" in added
    assert "item.score >= FAQ_SUGGESTION_CONFIDENCE_THRESHOLD" in added
    assert "clearTimeout(typingSuggestTimer);" in added
    assert "v-html" not in added
