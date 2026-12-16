"""Fork patch 0119 (roadmap M3, MOM 10 Dec #37): FAQ valid_until date field, and
KB uploads active toggle, valid_until, and SOP filter.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0119 = PATCHES / "0119-faq-kb-admin-expiry-and-sop.patch"
API = "app/javascript/dashboard/api/protonKnowledge.js"
FAQS = "app/javascript/dashboard/components/proton/KnowledgeFaqs.vue"
UPLOADS = "app/javascript/dashboard/components/proton/KnowledgeUploads.vue"


def _files_in(patch: Path) -> list[str]:
    return [
        l.split(" b/", 1)[1]
        for l in patch.read_text().splitlines()
        if l.startswith("diff --git ")
    ]


def _rebuild(tmp_path: Path, rel: str) -> str:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if rel in _files_in(patch):
            subprocess.run(
                ["git", "apply", "--whitespace=fix", f"--include={rel}", str(patch)],
                cwd=tmp_path,
                check=True,
            )
    return (tmp_path / rel).read_text()


def test_touches_only_knowledge_api_faqs_and_uploads():
    assert sorted(_files_in(P0119)) == sorted([API, FAQS, UPLOADS])


def test_api_exposes_update_knowledge_and_doc_type_filter(tmp_path):
    api = _rebuild(tmp_path, API)
    assert "export function updateKnowledge(" in api
    assert "method: 'PATCH'" in api
    assert "doc_type=" in api


def test_faq_form_has_valid_until_date_field(tmp_path):
    faqs = _rebuild(tmp_path, FAQS)
    assert 'v-model="form.valid_until"' in faqs
    assert 'type="date"' in faqs
    assert "Valid until" in faqs
    assert "v-html" not in faqs


def test_uploads_page_has_active_toggle_valid_until_and_sop_filter(tmp_path):
    uploads = _rebuild(tmp_path, UPLOADS)
    assert 'v-model="docTypeFilter"' in uploads
    assert '<option value="sop">SOPs</option>' in uploads
    assert "toggleActive(entry, $event)" in uploads
    assert "updateKnowledge(entry.id, { active: nextActive })" in uploads
    assert 'v-model="textForm.doc_type"' in uploads
    assert 'v-model="textForm.valid_until"' in uploads
    assert "v-html" not in uploads
