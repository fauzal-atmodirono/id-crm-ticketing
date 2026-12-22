"""Structural guardrails for Patch 0180 (Carfix RSA UI, operator access, contact card)."""

from pathlib import Path

PATCH = (
    Path(__file__).resolve().parent.parent
    / "patches"
    / "0180-carfix-rsa-table-operator-access-contact-card.patch"
)


def test_patch_0180_contains_all_five_files():
    text = PATCH.read_text(encoding="utf-8")
    for rel in [
        "app/javascript/dashboard/api/protonRsa.js",
        "app/javascript/dashboard/components-next/sidebar/Sidebar.vue",
        "app/javascript/dashboard/components/proton/ProtonRsaContactCard.vue",
        "app/javascript/dashboard/routes/dashboard/conversation/ContactPanel.vue",
        "app/javascript/dashboard/views/ProtonRsaPage.vue",
    ]:
        assert f"b/{rel}" in text, f"Missing {rel} in Patch 0180"


def test_patch_0180_grants_rsa_view_in_sidebar_and_contact_card():
    text = PATCH.read_text(encoding="utf-8")
    assert "protonHasPermission('rsa.view') || protonHasPermission('sla.manage')" in text
    assert "hasPermission('rsa.view') || hasPermission('sla.manage')" in text
    assert "<ProtonRsaContactCard" in text
    assert "listRsaIncidents({ phone: contactPhone.value })" in text


def test_patch_0180_renders_all_eleven_pronet_carfix_columns_and_readonly_guard():
    text = PATCH.read_text(encoding="utf-8")
    for header in [
        "Created Date",
        "Case ID",
        "Status",
        "Assigned To",
        "Nature of Call",
        "Service Needed",
        "Caller Name",
        "Caller Phone Number",
        "Car Model",
        "Car Plate No",
        "Workshop",
    ]:
        assert header in text, f"Missing column header: {header}"
    assert "WORK IN PROGRESS" in text
    assert "Carfix · Read-only" in text
    assert "data-proton-rsa-detail-drawer" in text
