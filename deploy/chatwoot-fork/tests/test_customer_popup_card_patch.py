"""Fork patch 0104 (RFP 3.3.2 / 4.45): a customer pop-up card on a new inbound
contact and when a softphone call is accepted. It reads the existing Customer 360
search (no new route, so data scope, PII masking and customer360.view apply
unchanged), shows one card at a time, never searches on an empty or partial key,
shows nothing on a 403 / failure / timeout, and ignores stale answers. Cannot
prove the vite build; only Cloud Build does.
"""
import re
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
P0104 = FORK / "patches" / "0104-customer-popup-card.patch"
CARD = "app/javascript/dashboard/components/proton/ProtonCustomerPopCard.vue"
HELPER = "app/javascript/dashboard/helper/protonCustomerPopCard.js"
ALERTS = "app/javascript/dashboard/composables/useProtonInboundAlerts.js"
PHONE = "app/javascript/dashboard/composables/useProtonSoftphone.js"


def _added(path: str) -> str:
    out, cur = [], None
    for line in P0104.read_text().splitlines():
        if line.startswith("diff --git "):
            cur = line.split(" b/", 1)[1]
        elif cur == path and line.startswith("+") and not line.startswith("+++"):
            out.append(line[1:])
    return "\n".join(out)


@pytest.fixture(scope="module")
def card() -> str:
    return _added(CARD)


@pytest.fixture(scope="module")
def helper() -> str:
    return _added(HELPER)


def test_card_uses_customer360_search_route_only(card, helper):
    assert "import { searchCustomer360 } from 'dashboard/api/protonAdmin';" in helper
    assert "searchCustomer360(" in helper
    added = "\n".join(_added(p) for p in (CARD, HELPER, ALERTS, PHONE))
    assert "/admin/" not in added
    assert "adminRequest" not in added
    files = [ln.split(" b/", 1)[1] for ln in P0104.read_text().splitlines() if ln.startswith("diff --git ")]
    assert sorted(files) == sorted([CARD, HELPER, ALERTS, PHONE])


def test_triggers_on_inbound_alert_and_softphone_accept():
    alerts, phone = _added(ALERTS), _added(PHONE)
    assert "showCustomerPopCard" in alerts
    assert "import { showCustomerPopCard } from 'dashboard/helper/protonCustomerPopCard';" in alerts
    assert "showCustomerPopCard" in phone
    assert "import { showCustomerPopCard } from 'dashboard/helper/protonCustomerPopCard';" in phone
    # Accept, not ring: the call is wired inside accept().
    body = P0104.read_text().split(f"b/{PHONE}", 1)[1]
    assert body.index("call?.accept();") < body.index("showCustomerPopCard({")
    # Assigned to the viewer, or unassigned in one of their inboxes.
    assert "assignee" in alerts and "inboxIds" in alerts


def test_card_copy_and_no_raw_html(card):
    assert "New customer — no earlier contact found" in card
    assert "Available once the dealer system is connected" in card
    for label in ("Open conversation", "Dismiss"):
        assert label in card
    assert "v-html" not in card
    assert "innerHTML" not in _added(HELPER)


def test_feature_gate_key(helper):
    assert "customer_popup_card" in helper
    assert "hasFeature('customer_popup_card')" in helper


def test_auto_hide_after_20_seconds(helper):
    assert re.search(r"AUTO_HIDE_MS\s*=\s*20000", helper)


def test_empty_or_partial_query_never_searched(helper):
    assert "export function usableLookupKey" in helper
    # The guard runs before any request is made.
    assert helper.index("usableLookupKey(key)") < helper.index("searchCustomer360(q)")
    assert re.search(r"MIN_DIGITS\s*=\s*7", helper)


def test_failure_and_forbidden_render_nothing(helper):
    # A rejected lookup (403, network, timeout) is swallowed: no toast, no card.
    assert "catch" in helper
    assert "useAlert" not in helper
    assert "console.error" not in helper
    assert "LOOKUP_TIMEOUT_MS" in helper


def test_stale_response_is_ignored_by_request_token(helper):
    assert "requestToken += 1" in helper
    assert helper.count("token !== requestToken") >= 1
    assert helper.index("token !== requestToken") > helper.index("await Promise.race")


def test_mobile_is_shown_exactly_as_returned(card):
    assert "{{ contact.phone_number }}" in card
    assert "unmask" not in card.lower()
