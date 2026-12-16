"""Verify patch 0179 (AI/Agent ownership safeguards):
1. Clear ownership pill in ConversationHeader.vue (Pending · AI handling vs
   Open · Agent handling (AI paused)).
2. Reopen confirmation modal in ResolveAction.vue warning that reopening pauses
   AI auto-reply.
3. Auto-assign to current agent when opening/reopening an unassigned case.
4. One-click 'Hand back to AI' action (Pending + unassign) in ResolveAction dropdown.
"""

from pathlib import Path

PATCH_PATH = (
    Path(__file__).resolve().parent.parent
    / "patches"
    / "0179-ai-ownership-status-pill-reopen-guard-handback.patch"
)


def test_patch_0179_targets_header_and_resolve_action():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert "app/javascript/dashboard/components/widgets/conversation/ConversationHeader.vue" in text
    assert "app/javascript/dashboard/components/buttons/ResolveAction.vue" in text


def test_header_shows_ai_vs_agent_ownership_pill():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert "Open · Agent handling (AI paused)" in text
    assert "Pending · AI handling" in text
    assert 'data-test="proton-ownership-pill"' in text


def test_resolve_action_reopen_confirm_auto_assign_and_handback():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert 'data-test="proton-reopen-confirm-modal"' in text
    assert "Reopen case in Human Agent mode?" in text
    assert "pauses AI auto-reply" in text
    assert "store.dispatch('assignAgent', { conversationId: convId, agentId })" in text
    assert 'label="Hand back to AI"' in text
    assert 'data-test="hand-back-to-ai"' in text
    assert "store.dispatch('assignAgent', { conversationId: convId, agentId: 0 })" in text
