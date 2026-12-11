"""GET /kb/suggest — real-time FAQ suggestions for agents.

Merges two sources into a single `suggestions` list (shape unchanged so the
existing Chatwoot agent-assist panel renders them as-is):

1. CRM-authored **live FAQ** entries, matched by MEANING — the query is embedded
   once and cosine-ranked against the active live-FAQ set (`source_type:
   "live_faq"`). These rank FIRST so a freshly-edited answer surfaces on top.
2. The existing batch-indexed Vertex AI Search KB (`KnowledgePort`).

If the live store or its embedding is unavailable the endpoint falls back to
Vertex-only and never errors.

Task 33 (RFP 4.56-8): with a `search_log` wired (KB_SEARCH_LOG_ENABLED), a
search made from an identified agent session is also logged, masked, for the
KB-gaps report -- after the response, never in its way. See
`features/metrics/kb_search_log.py`. Without one, nothing here changes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import APIRouter, BackgroundTasks, Header

if TYPE_CHECKING:
    from chatbot.features.chat.adapters.live_faq import Embedder
    from chatbot.features.chat.ports import KnowledgePort, LiveFaqPort
    from chatbot.features.metrics.kb_search_log import KbSearchLogPort

_log = structlog.get_logger(__name__)


def _is_agent_search(source: str | None) -> bool:
    """Task 33 fix 1: logging is opt-in. Only `source=search` is logged; an
    untagged call, a customer's message or a typing draft is dropped here,
    before the session is resolved or anything is written."""
    from chatbot.features.metrics.kb_search_log import is_agent_search  # noqa: PLC0415

    return is_agent_search(source)


_SNIPPET = 280


def build_kb_suggest_router(
    knowledge_port: KnowledgePort,
    live_faq_store: LiveFaqPort | None = None,
    embedder: Embedder | None = None,
    *,
    search_log: KbSearchLogPort | None = None,
    validator: Any | None = None,
    score_floor: float = 0.55,
) -> APIRouter:
    router = APIRouter(tags=["kb"])
    # Agent drafts ride in ?q= -- keep them out of the uvicorn access log, with
    # the same filter Customer 360 uses (imported lazily: that module is heavy).
    from chatbot.features.chat.customer360_router import install_customer360_access_log_redaction

    install_customer360_access_log_redaction()

    async def _live_faq_search(query: str, limit: int) -> tuple[list[dict[str, Any]], bool]:
        """Semantic live-FAQ hits ([] if the store/embedder is unavailable), and
        whether the answer is trustworthy: `ok` is False only when a configured
        store could not be asked, so the search log can tell "no FAQ answered"
        from "the FAQ store was down"."""
        if live_faq_store is None or embedder is None:
            return [], live_faq_store is None
        try:
            query_embedding = await embedder.embed(query)
            if not query_embedding:
                return [], False
            # `query` is passed raw for the authored-keywords signal that
            # `faq_keyword_weight` blends in; without it the tunable is inert.
            # This path is not normalised at all (see the register's note on the
            # second retrieval path), so raw is all there is here.
            hits = await live_faq_store.search(query_embedding, limit, query_text=query)
        except Exception as e:
            _log.error("live_faq_suggest_failed", query_length=len(query), error=str(e))
            return [], False
        return [
            {
                "id": entry.id,
                "title": entry.question,
                "snippet": entry.answer[:_SNIPPET],
                # The full answer, for the fork's 1-click Apply button. `snippet`
                # is a DISPLAY truncation -- pasting it into the composer sends a
                # customer a warranty clause cut off mid-word, which is worse
                # than no suggestion at all. Apply uses this field; the strip
                # still renders `snippet`. Only ever set on live_faq hits,
                # because they are the only source whose full text we hold.
                "answer": entry.answer,
                "url": None,
                "source_type": "live_faq",
                "score": round(score, 4),
            }
            for entry, score in hits
        ], True

    async def _log_search(
        query: str,
        source: str | None,
        live: list[dict[str, Any]],
        live_ok: bool,
        merged: list[dict[str, Any]],
        session: tuple[str, str, str],
    ) -> None:
        """Background task: resolve the agent, mask the query, write one row.
        Never raises -- a logging failure is the log's problem, not the
        agent's."""
        from chatbot.features.metrics.kb_search_log import (  # noqa: PLC0415
            KbSearchRecord,
            normalise_kb_query,
            normalise_source,
        )

        try:
            identity = await validator.resolve_identity(*session)  # type: ignore[union-attr]
            if identity is None:
                return
            normalised = normalise_kb_query(query)
            if not normalised:
                return
            top = merged[0] if merged else {}
            # A live FAQ hit is named by its id; a Vertex document has none, so
            # by its URL, else its title. Only live hits carry a score.
            top_id = top.get("id") or top.get("url") or top.get("title")
            await search_log.record(  # type: ignore[union-attr]
                KbSearchRecord(
                    searched_at=datetime.now(UTC),
                    agent_id=str(identity[0]),
                    query=normalised,
                    top_hit_id=str(top_id) if top_id else None,
                    top_hit_source=top.get("source_type") or None,
                    top_hit_score=top.get("score"),
                    faq_above_floor=(
                        any((h.get("score") or 0.0) >= score_floor for h in live)
                        if live_ok
                        else None
                    ),
                    score_floor=score_floor,
                    source=normalise_source(source),
                )
            )
        except Exception as e:
            _log.error("kb_search_log_failed", error=str(e))

    @router.get("/kb/suggest")
    async def suggest(
        background_tasks: BackgroundTasks,
        q: str = "",
        limit: int = 3,
        source: str | None = None,
        x_chatwoot_access_token: str | None = Header(default=None),
        x_chatwoot_client: str | None = Header(default=None),
        x_chatwoot_uid: str | None = Header(default=None),
    ) -> dict[str, Any]:
        query = q.strip()
        if not query:
            return {"query": "", "suggestions": []}

        # Live FAQ (semantic) first, then Vertex Search. Live hits rank ahead so
        # CRM edits win; Vertex fills the remaining slots.
        live_suggestions, live_ok = await _live_faq_search(query, limit)

        articles = await knowledge_port.search_kb(query, limit)
        vertex_suggestions = [
            {
                "title": a.title,
                "snippet": a.content[:_SNIPPET],
                "url": a.url,
                "source_type": a.source_type,
            }
            for a in articles
        ]

        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in [*live_suggestions, *vertex_suggestions]:
            key = (item.get("title") or "").strip().lower()
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            merged.append(item)

        if (
            search_log is not None
            and validator is not None
            and x_chatwoot_access_token
            and x_chatwoot_client
            and x_chatwoot_uid
            and _is_agent_search(source)
        ):
            background_tasks.add_task(
                _log_search,
                query,
                source,
                live_suggestions,
                live_ok,
                merged,
                (x_chatwoot_access_token, x_chatwoot_client, x_chatwoot_uid),
            )
        return {"query": query, "suggestions": merged[:limit]}

    return router
