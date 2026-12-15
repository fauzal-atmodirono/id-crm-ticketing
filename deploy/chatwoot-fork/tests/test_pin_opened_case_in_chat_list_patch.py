"""Fork patch 0173: pin opened-from-Cases (and outside-queue deep-linked)
conversations at the top of the left Conversations list so the active case is
highlighted and remains one click away if the agent misclicks another row.
"""

from __future__ import annotations

from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
P0173 = FORK / "patches" / "0173-pin-opened-case-in-chat-list.patch"
CHAT_LIST = "app/javascript/dashboard/components/ChatList.vue"


def test_0173_touches_only_chat_list():
    files = [
        line.split(" b/", 1)[1]
        for line in P0173.read_text().splitlines()
        if line.startswith("diff --git ")
    ]
    assert files == [CHAT_LIST]


def test_0173_pins_and_deduplicates_opened_case_in_conversation_list():
    text = P0173.read_text()
    assert "\r" not in text
    assert "const selectedChat = useMapGetter('getSelectedChat');" in text
    assert "const pinnedCaseChats = ref([]);" in text
    assert "route.query?.from === 'cases'" in text
    assert "const existingIds = new Set(localConversationList.map(c => c.id));" in text
    assert "localConversationList = [...pinnedToPrepend, ...localConversationList];" in text
