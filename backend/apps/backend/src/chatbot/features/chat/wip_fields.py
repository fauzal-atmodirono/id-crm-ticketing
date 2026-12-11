"""Task 26b -- ensure the three WIP conversation-attribute definitions exist.

Weekly/Monthly WIP complaint lists read `delay_reason`, `wip_action_taken` and
`wip_next_action` from the Chatwoot conversation custom attributes. Chatwoot
renders an editable sidebar field for an attribute only when a DEFINITION
exists, so without these three an agent has nowhere to type them.

WHAT THIS DOES. At boot, one GET of the account's conversation-attribute
definitions, then one POST for each of the three keys that is missing. Nothing
else.

WHAT THIS NEVER DOES. It never PATCHes, PUTs or DELETEs, and never touches any
other key. That is deliberate: it is NOT the taxonomy sync
(`taxonomy/chatwoot_sync.py`, TAXONOMY_CHATWOOT_SYNC_ENABLED, which stays off
on proton because it once broke the agent sidebar cascade). A definition that
already exists is left exactly as an operator made it.

IDEMPOTENCY. List-then-create by `attribute_key`, restricted to the
conversation_attribute model (a contact attribute sharing a key does not count
as present). A second boot finds all three and writes nothing.

TYPES. `delay_reason` is free text, not a list: `case_fields.py` accepts any
text for it (no closed value list exists) and `chatwoot-config/
provision_case_record_fields.py` provisions it as text. A list definition would
reject values the PATCH /cases/{id}/fields path accepts.

FAIL-OPEN. Every error is logged and swallowed; the boot wrapper is bounded by
a timeout and never raises.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import httpx
import structlog

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# attribute_key -> display name agents see. All free text (see module docstring).
WIP_ATTRIBUTES: dict[str, str] = {
    "delay_reason": "Delay reason",
    "wip_action_taken": "Action taken",
    "wip_next_action": "Next action",
    # Task 29: free-text reason the fork's "Temp close" action writes.
    "temp_close_reason": "Temp close reason",
}

STARTUP_TIMEOUT_SECONDS = 20.0


async def ensure_wip_definitions(settings: Settings) -> list[str]:
    """Create the missing WIP definitions. Returns the keys created. Never raises."""
    if not getattr(settings, "wip_fields_definitions_enabled", False):
        return []

    base = (
        f"{settings.chatwoot_api_url.rstrip('/')}/api/v1/accounts/"
        f"{settings.chatwoot_account_id}/custom_attribute_definitions"
    )
    token = settings.chatwoot_api_token
    headers: dict[str, Any] = {
        "Content-Type": "application/json",
        "api_access_token": token,
        "Api-Access-Token": token,
    }
    created: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.get(
                base, params={"attribute_model": "conversation_attribute"}, headers=headers
            )
            res.raise_for_status()
            data = res.json()
            rows = data if isinstance(data, list) else []
            present = {
                r.get("attribute_key")
                for r in rows
                if r.get("attribute_model", "conversation_attribute") == "conversation_attribute"
            }
            for key, name in WIP_ATTRIBUTES.items():
                if key in present:
                    continue
                body = {
                    "custom_attribute_definition": {
                        "attribute_display_name": name,
                        "attribute_key": key,
                        "attribute_display_type": "text",
                        "attribute_model": "conversation_attribute",
                    }
                }
                post = await client.post(base, json=body, headers=headers)
                post.raise_for_status()
                created.append(key)
                _log.info("wip_field_definition_created", attribute_key=key)
    except Exception as exc:
        _log.warning("wip_field_definitions_failed", error=str(exc), created=created)
    return created


async def run_at_startup(settings: Settings) -> None:
    """Bounded, fail-open boot hook."""
    try:
        await asyncio.wait_for(ensure_wip_definitions(settings), STARTUP_TIMEOUT_SECONDS)
    except Exception as exc:  # includes TimeoutError
        _log.warning("wip_field_definitions_boot_failed", error=repr(exc))
