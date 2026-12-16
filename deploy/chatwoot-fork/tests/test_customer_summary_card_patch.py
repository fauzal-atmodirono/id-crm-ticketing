"""Fork patch 0117 (roadmap M2, MOM 10 Dec #7, #8): Customer summary card at the
top of ContactPanel.vue.
"""

from __future__ import annotations

from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
P0117 = FORK / "patches" / "0117-customer-summary-sidebar-card.patch"
CARD = "app/javascript/dashboard/components/proton/ProtonCustomerSummaryCard.vue"
PANEL = "app/javascript/dashboard/routes/dashboard/conversation/ContactPanel.vue"


def _lines(path: str, sign: str) -> list[str]:
    out, cur = [], None
    for line in P0117.read_text().splitlines():
        if line.startswith("diff --git "):
            cur = line.split(" b/", 1)[1]
        elif cur == path and line.startswith(sign) and not line.startswith(sign * 3):
            out.append(line[1:].strip())
    return out


def test_touches_card_contact_panel_and_customer360():
    files = sorted(
        l.split(" b/", 1)[1] for l in P0117.read_text().splitlines()
        if l.startswith("diff --git ")
    )
    assert files == sorted(
        [
            CARD,
            PANEL,
            "app/javascript/dashboard/api/protonAdmin.js",
            "app/javascript/dashboard/views/ProtonCustomer360Page.vue",
        ]
    )


def test_contact_panel_is_purely_additive():
    assert _lines(PANEL, "-") == []
    added = _lines(PANEL, "+")
    assert '<ProtonCustomerSummaryCard :conversation-id="conversationId" />' in added


def test_card_loads_after_render_skips_when_collapsed_and_has_no_v_html():
    card = "\n".join(_lines(CARD, "+"))
    assert "/assist/contact-summary?conversation_id=" in card
    assert "if (!expanded.value || hidden.value || !props.conversationId) return;" in card
    assert "nextTick(() => loadSummary());" in card
    assert "Customer summary" in card
    assert "Latest cases" in card
    assert "v-html" not in card
