"""Fork patch 0113 (roadmap Q2, MOM 10 Dec #9): the contact panel and its
"Previous conversations" section are open for an agent who has never chosen.

The four files are upstream-owned, so (as for 0109) this reads the patch's own
added/removed lines; the build-time `git apply` in the Dockerfile proves the
context. Built and checked against v4.15.1 plus 0004/0005/0074/0094/0099.
"""

from __future__ import annotations

from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
P0113 = FORK / "patches" / "0113-contact-panel-open-by-default.patch"
SIDEBAR = "app/javascript/dashboard/components/widgets/conversation/ConversationSidebar.vue"
SWITCH = "app/javascript/dashboard/components-next/Conversation/SidepanelSwitch.vue"
INBOX = "app/javascript/dashboard/routes/dashboard/inbox/InboxView.vue"
PANEL = "app/javascript/dashboard/routes/dashboard/conversation/ContactPanel.vue"


def _lines(path: str, sign: str) -> list[str]:
    out, cur = [], None
    for line in P0113.read_text().splitlines():
        if line.startswith("diff --git "):
            cur = line.split(" b/", 1)[1]
        elif cur == path and line.startswith(sign) and not line.startswith(sign * 3):
            out.append(line[1:].strip())
    return out


def test_touches_only_the_four_panel_files():
    files = sorted(
        l.split(" b/", 1)[1] for l in P0113.read_text().splitlines()
        if l.startswith("diff --git ")
    )
    assert files == sorted([SIDEBAR, SWITCH, INBOX, PANEL])


def test_sidebar_treats_unset_as_open_and_can_still_close_it():
    added = _lines(SIDEBAR, "+")
    assert "if (isContactSidebarOpen || isContactSidebarOpen === undefined) {" in added
    assert "if (isSmallScreen.value && activeTab.value === 0) {" in added
    assert "if (isContactSidebarOpen) {" in _lines(SIDEBAR, "-")


def test_switch_and_inbox_view_agree_on_the_default():
    assert "() => uiSettings.value.is_contact_sidebar_open ?? true" in _lines(SWITCH, "+")
    assert "return isContactSidebarOpen ?? true;" in _lines(INBOX, "+")


def test_previous_conversations_open_unless_explicitly_closed():
    added = _lines(PANEL, "+")
    # Saved once for an agent who has never chosen; upstream's toggle then
    # flips a real value, so a later close is remembered.
    assert "if (uiSettings.value.is_previous_conv_open === undefined) {" in added
    assert "updateUISettings({ is_previous_conv_open: true });" in added
    assert "uiSettings," in added


def test_contact_panel_change_is_additive():
    # 0094 owns ContactPanel.vue's earlier lines; later patches may only add.
    assert _lines(PANEL, "-") == []


def test_other_sections_keep_their_saved_state():
    added = _lines(PANEL, "+")
    assert not any("is_conv_actions_open" in l or "is_contact_attributes_open" in l for l in added)
