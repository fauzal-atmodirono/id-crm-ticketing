"""Verify patch 0178 (Jinny 16 Dec UAT fixes):
1. Clickable attachments inside purple ProtonMarkedNoteBubble notes.
2. Bullet-point rendering in ProtonCustomerSummaryCard.
3. Native side-by-side Contact | FAQ Assist right-sidebar panel with 1-click
   Insert (Official FAQs only) and Copy-only for Past Case References.
"""

from pathlib import Path

PATCH_PATH = (
    Path(__file__).resolve().parent.parent
    / "patches"
    / "0178-jinny-uat-bubble-attachments-summary-bullets-faq-sidebar.patch"
)


def test_patch_0178_touches_expected_files():
    text = PATCH_PATH.read_text(encoding="utf-8")
    for rel in (
        "app/javascript/dashboard/components/proton/ProtonMarkedNoteBubble.vue",
        "app/javascript/dashboard/components/proton/ProtonCustomerSummaryCard.vue",
        "app/javascript/dashboard/components/proton/ProtonFaqAssistPanel.vue",
        "app/javascript/dashboard/routes/dashboard/conversation/ContactPanel.vue",
        "app/javascript/dashboard/components/widgets/conversation/ReplyBox.vue",
    ):
        assert rel in text


def test_marked_note_bubble_renders_clickable_attachments():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert "const { content, contentAttributes, attachments } = useMessageContext();" in text
    assert "data-proton-marked-note-attachments" in text
    assert 'target="_blank"' in text
    assert 'rel="noopener noreferrer"' in text


def test_customer_summary_card_renders_bullet_list():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert "const summaryBullets = computed(" in text
    assert "data-proton-summary-bullets" in text
    assert "list-disc" in text


def test_faq_assist_right_sidebar_panel_and_reply_insert_wireup():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert "data-proton-sidebar-tabs" in text
    assert "data-proton-faq-assist-panel" in text
    assert "Past Case · Not Official Policy" in text
    assert 'v-if="!isResolvedCase(item)"' in text
    assert "data-proton-faq-insert" in text
    assert "emitter.emit('proton:insert-reply'" in text
    assert "emitter.on('proton:insert-reply', this.onProtonAssistResult);" in text
    assert "emitter.off('proton:insert-reply', this.onProtonAssistResult);" in text
