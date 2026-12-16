"""Regression tests: historical imported cases must never be auto-warned,
auto-closed, surveyed, or mutated by agent webhooks or the lifecycle scanner.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.routers.chatwoot import _is_imported_conversation_payload
from app.services import lifecycle_scanner


def test_webhook_detects_imported_case_by_attribute_or_source_id():
    assert _is_imported_conversation_payload(
        {"event": "conversation_created", "custom_attributes": {"imported_case_id": "030626-PROEV-31724"}}
    )
    assert _is_imported_conversation_payload(
        {"event": "conversation_created", "contact_inbox": {"source_id": "import-030626-PROEV-31724"}}
    )
    assert _is_imported_conversation_payload(
        {
            "event": "message_created",
            "conversation": {"custom_attributes": {"imported_case_id": "030626-PROEV-31723"}},
        }
    )
    assert not _is_imported_conversation_payload(
        {"event": "conversation_created", "custom_attributes": {"case_ref": "151226-PROEV-00001"}}
    )


async def test_lifecycle_scanner_skips_imported_historical_conversations():
    class ExplodingChatwoot:
        async def get_inbox(self, inbox_id):
            raise AssertionError("scanner should skip imported conversations before fetching inbox")

    conv = {
        "id": 412,
        "inbox_id": 1,
        "status": "open",
        "last_activity_at": 1780000000,
        "custom_attributes": {"imported_case_id": "030626-PROEV-31724", "import_complete": True},
    }
    await lifecycle_scanner._process_one(
        conv, settings=object(), chatwoot=ExplodingChatwoot(), now=datetime.now(timezone.utc), inbox_cache={}
    )
