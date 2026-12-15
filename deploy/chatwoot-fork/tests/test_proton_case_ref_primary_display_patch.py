"""Verify patch 0176 makes Proton case_ref the primary Case ID in Cases table
and ConversationHeader without collapsing on narrow viewports."""

from pathlib import Path

PATCH_PATH = (
    Path(__file__).resolve().parent.parent
    / "patches"
    / "0176-proton-case-ref-primary-display.patch"
)


def test_patch_0176_exists_and_targets_both_components():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert "app/javascript/dashboard/components/widgets/ProtonCasesTable.vue" in text
    assert (
        "app/javascript/dashboard/components/widgets/conversation/ConversationHeader.vue"
        in text
    )


def test_patch_0176_cases_table_shows_case_ref_as_primary_link():
    text = PATCH_PATH.read_text(encoding="utf-8")
    # Both default and Weekly Report table views render caseRef first with #id fallback
    assert text.count("+                {{ row.caseRef || `#${row.id}` }}") == 2
    assert text.count("+                :data-test=\"row.caseRef ? 'case-ref' : undefined\"") == 2
    assert "+                <template v-if=\"row.caseRef\">#{{ row.id }} · </template" in text


def test_patch_0176_conversation_header_prevents_collapse_and_copies_case_ref():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert "+    await copyTextToClipboard(caseRef.value || String(props.chat.id));" in text
    assert "+            {{ caseRef || `Case #${chat.id}` }}" in text
    assert 'class="shrink-0 font-medium text-label-small text-n-slate-12 hover:text-n-brand !p-0 cursor-pointer"' in text
    assert 'data-test="case-internal-id"' in text
    assert 'class="shrink-0 text-label-small text-n-slate-10"' in text
