"""Verify patch 0177 adds file attachment support (50 MB total) to Reply to dealer & team."""

from pathlib import Path

PATCH_PATH = (
    Path(__file__).resolve().parent.parent / "patches" / "0177-team-reply-attachments.patch"
)


def test_patch_0177_targets_team_reply_api_and_panel():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert "app/javascript/dashboard/api/protonTeamReply.js" in text
    assert "app/javascript/dashboard/components-next/teamReply/ProtonTeamReplyPanel.vue" in text


def test_patch_0177_uses_formdata_when_files_present_and_enforces_50mb():
    text = PATCH_PATH.read_text(encoding="utf-8")
    assert "const form = new FormData();" in text
    assert "files.forEach(file => form.append('files', file, file.name));" in text
    assert "return adminRequest(path, { method: 'POST', form });" in text
    assert "const MAX_TOTAL_BYTES = 50 * 1024 * 1024;" in text
    assert 'data-test="team-reply-attach-btn"' in text
    assert 'data-test="team-reply-file-input"' in text
    assert 'data-test="team-reply-attachments"' in text
