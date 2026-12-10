"""One builder for the public CRM link to a case.

Shared by the WhatsApp alert templates and the escalation email so the two can
never drift apart. Pure function of settings: no I/O, nothing to race.
"""

from __future__ import annotations

from typing import Any


def crm_case_link(settings: Any, conv_id: str) -> str | None:
    """Public CRM link to the case, or None when crm_public_url is unset.

    Never falls back to chatwoot_api_url: that is an internal address that does
    not open from a phone. Callers choose their own placeholder for None (the
    WhatsApp templates use "-").
    """
    base = (getattr(settings, "crm_public_url", "") or "").strip().rstrip("/")
    if not base:
        return None
    account = getattr(settings, "chatwoot_account_id", 1)
    return f"{base}/app/accounts/{account}/conversations/{conv_id}"
