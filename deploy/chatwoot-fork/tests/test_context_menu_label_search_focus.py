"""Fork patch 0161: keep ContextMenu and submenu open when focusing Search labels."""

from __future__ import annotations

from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
P0161 = FORK / "patches" / "0161-context-menu-label-search-focus.patch"


def test_patch_0161_guards_focusout_and_keeps_submenu_open():
    text = P0161.read_text()
    assert "app/javascript/dashboard/components/ui/ContextMenu.vue" in text
    assert "app/javascript/dashboard/components/widgets/conversation/contextMenu/menuItemWithSubmenu.vue" in text
    assert '+      @focusout="handleFocusOut"' in text
    assert '-      @blur="handleClose"' in text
    assert "menuRef.value.contains(event.relatedTarget)" in text
    assert "+  &:focus-within {" in text
