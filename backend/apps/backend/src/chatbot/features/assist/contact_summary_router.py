"""AI customer summary and latest cases for the conversation sidebar (M2, MOM #7, #8, #28).

GET /assist/contact-summary?conversation_id=<id>
- Gated on `contact_summary_enabled` (default off -> 404 so the sidebar card hides).
- Permission `cases.view`, plus data scope (narrowing contact conversations before
  reading or summarising them) and PII masking.
- Summarises the contact's last 3 earlier conversations, reusing stored
  `resolved_case_summaries` rows where present and calling Gemini (`assist_gemini_model`,
  gemini-4-hydrogen) only for the rest.
- Cached per (contact_id, scope_key, newest_message_id) so re-opening the same
  conversation makes no second model call.
- Returns "No earlier cases" with zero model calls for a new customer.
- Also returns up to 5 latest earlier cases (id, status, category, date, link).
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query

from chatbot.features.authz.data_scope import (
    Scope,
    apply_scope,
    build_scope_dependency,
    conversation_dimensions,
)
from chatbot.features.authz.deps import require_permission
from chatbot.features.chat.whatsapp_templates import crm_case_link
from chatbot.features.privacy.access import PiiPolicy, build_pii_dependency

_log = structlog.get_logger(__name__)

_CACHE_MAX_ENTRIES = 512
_MAX_SUMMARY_CASES = 3
_MAX_LATEST_CASES = 5

_SUMMARY_PROMPT = (
    "You are summarising a customer's recent support history for a Proton customer "
    "care agent. Write a concise, factual 2-4 sentence summary of the earlier cases "
    "below (what the customer contacted about and how/whether it was resolved). "
    "Do not invent details and do not include raw phone numbers or IC numbers."
)


def _activity_ts(conv: dict[str, Any]) -> float:
    for key in ("last_activity_at", "timestamp", "created_at"):
        val = conv.get(key)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return 0.0


def _iso_date(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (int, float)) and raw > 0:
        return datetime.fromtimestamp(float(raw), tz=UTC).strftime("%Y-%m-%d")
    return str(raw)[:10]


def _newest_message_marker(convs: list[dict[str, Any]]) -> str:
    """Stable cache key component: newest message id (or activity timestamp)
    across the summarised conversations."""
    parts: list[str] = []
    for c in convs:
        cid = str(c.get("id") or "")
        last_msg = c.get("last_non_activity_message") or {}
        msg_id = last_msg.get("id") if isinstance(last_msg, dict) else None
        if msg_id is None:
            msgs = c.get("messages") or []
            if isinstance(msgs, list) and msgs and isinstance(msgs[-1], dict):
                msg_id = msgs[-1].get("id")
        marker = str(msg_id) if msg_id is not None else str(int(_activity_ts(c)))
        parts.append(f"{cid}:{marker}")
    return "|".join(parts)


def _scope_key(scope: Scope) -> str:
    if scope.deny_all:
        return "deny"
    return (
        f"i={sorted(scope.inbox_ids)};t={sorted(scope.team_ids)};"
        f"d={sorted(scope.dealer_slugs)};dept={sorted(scope.departments)}"
    )


def _extract_contact_id(conv: dict[str, Any] | None) -> int | None:
    if not isinstance(conv, dict):
        return None
    sender = (conv.get("meta") or {}).get("sender") or {}
    raw = sender.get("id")
    if raw is None:
        raw = (conv.get("contact_inbox") or {}).get("contact_id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _case_row(conv: dict[str, Any], settings: Any) -> dict[str, Any]:
    cid = str(conv.get("id") or "")
    attrs = conv.get("custom_attributes") or {}
    link = crm_case_link(settings, cid)
    return {
        "id": conv.get("id"),
        "status": str(conv.get("status") or ""),
        "category": str(attrs.get("case_category") or ""),
        "date": _iso_date(conv.get("created_at")),
        "link": None if link == "-" else link,
    }


def build_contact_summary_router(
    *,
    chatwoot: Any,
    settings: Any,
    genai_client: Any = None,
    resolved_case_repo: Any = None,
    transcript_port: Any = None,
    authz_repo: Any = None,
    validator: Any = None,
) -> APIRouter:
    router = APIRouter(prefix="/assist", tags=["assist"])
    view_cases = require_permission(
        "cases.view", repo=authz_repo, validator=validator, settings=settings
    )
    data_scope = build_scope_dependency(settings, repo=authz_repo, validator=validator)
    pii_policy = build_pii_dependency(settings, repo=authz_repo, validator=validator)
    cache: OrderedDict[tuple[int, str, str], dict[str, Any]] = OrderedDict()

    def _check_enabled() -> None:
        if not getattr(settings, "contact_summary_enabled", False):
            raise HTTPException(status_code=404, detail="Contact summary is not enabled.")

    async def _summarize_with_model(case_blocks: list[str]) -> str:
        if genai_client is None or not case_blocks:
            return ""
        prompt = "\n\n".join(case_blocks)
        try:
            res = await genai_client.aio.models.generate_content(
                model=settings.assist_gemini_model,
                contents=prompt,
                config={"system_instruction": _SUMMARY_PROMPT},
            )
            return (getattr(res, "text", None) or "").strip()
        except Exception as exc:
            _log.warning("contact_summary_model_failed", error_type=type(exc).__name__)
            return ""

    @router.get("/contact-summary", dependencies=[Depends(_check_enabled), Depends(view_cases)])
    async def contact_summary(
        conversation_id: str = Query(min_length=1),
        scope: Scope = Depends(data_scope),
        pii: PiiPolicy = Depends(pii_policy),
    ) -> dict[str, Any]:
        if scope.deny_all:
            return {"summary": "No earlier cases", "latest_cases": [], "cached": False}

        conv = await chatwoot.get_conversation(conversation_id)
        contact_id = _extract_contact_id(conv)
        if contact_id is None:
            return {"summary": "No earlier cases", "latest_cases": [], "cached": False}

        all_convs = await chatwoot.list_contact_conversations(contact_id)
        scoped = apply_scope(all_convs or [], scope, conversation_dimensions)
        earlier = [c for c in scoped if str(c.get("id")) != str(conversation_id)]
        earlier.sort(key=_activity_ts, reverse=True)

        if not earlier:
            return pii.apply({"summary": "No earlier cases", "latest_cases": [], "cached": False})

        last_three = earlier[:_MAX_SUMMARY_CASES]
        latest_cases = [_case_row(c, settings) for c in earlier[:_MAX_LATEST_CASES]]
        key = (contact_id, _scope_key(scope), _newest_message_marker(last_three))

        cached = cache.get(key)
        if cached is not None:
            cache.move_to_end(key)
            return pii.apply({**cached, "latest_cases": latest_cases, "cached": True})

        stored: dict[str, str] = {}
        if resolved_case_repo is not None and hasattr(resolved_case_repo, "get_summaries_by_ids"):
            try:
                stored = await resolved_case_repo.get_summaries_by_ids(
                    [str(c["id"]) for c in last_three]
                )
            except Exception as exc:
                _log.warning("contact_summary_stored_lookup_failed", error_type=type(exc).__name__)

        missing_blocks: list[str] = []
        stored_lines: list[str] = []
        for c in last_three:
            cid = str(c["id"])
            if cid in stored:
                stored_lines.append(f"Case #{cid}: {stored[cid]}")
                continue
            lines: list[str] = []
            if transcript_port is not None:
                try:
                    lines = await transcript_port.fetch_transcript(cid)
                except Exception:
                    lines = []
            if lines:
                missing_blocks.append(f"Case #{cid} ({c.get('status') or 'open'}):\n" + "\n".join(lines[-10:]))
            else:
                cat = (c.get("custom_attributes") or {}).get("case_category") or "general"
                missing_blocks.append(f"Case #{cid} ({c.get('status') or 'open'}, {cat})")

        summary_parts: list[str] = []
        if stored_lines:
            summary_parts.extend(stored_lines)
        if missing_blocks:
            ai_text = await _summarize_with_model(missing_blocks)
            if ai_text:
                summary_parts.append(ai_text)
            elif not summary_parts:
                summary_parts.append(" · ".join(missing_blocks))

        summary_text = "\n".join(summary_parts) if summary_parts else "No earlier cases"
        entry = {"summary": summary_text}
        cache[key] = entry
        if len(cache) > _CACHE_MAX_ENTRIES:
            cache.popitem(last=False)

        return pii.apply({"summary": summary_text, "latest_cases": latest_cases, "cached": False})

    return router
