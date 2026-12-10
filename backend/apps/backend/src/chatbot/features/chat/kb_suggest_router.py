"""GET /kb/suggest — real-time FAQ suggestions for agents.

Merges two sources into a single `suggestions` list (shape unchanged so the
existing Chatwoot agent-assist panel renders them as-is):

1. CRM-authored **live FAQ** entries, matched by MEANING — the query is embedded
   once and cosine-ranked against the active live-FAQ set (`source_type:
   "live_faq"`). These rank FIRST so a freshly-edited answer surfaces on top.
2. The existing batch-indexed Vertex AI Search KB (`KnowledgePort`).

If the live store or its embedding is unavailable the endpoint falls back to
Vertex-only and never errors.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog
from fastapi import APIRouter

if TYPE_CHECKING:
    from chatbot.features.chat.adapters.live_faq import Embedder
    from chatbot.features.chat.ports import KnowledgePort, LiveFaqPort

_log = structlog.get_logger(__name__)

_SNIPPET = 280


def build_kb_suggest_router(
    knowledge_port: KnowledgePort,
    live_faq_store: LiveFaqPort | None = None,
    embedder: Embedder | None = None,
) -> APIRouter:
    router = APIRouter(tags=["kb"])
    # Agent drafts ride in ?q= -- keep them out of the uvicorn access log, with
    # the same filter Customer 360 uses (imported lazily: that module is heavy).
    from chatbot.features.chat.customer360_router import install_customer360_access_log_redaction

    install_customer360_access_log_redaction()

    async def _live_faq_suggestions(query: str, limit: int) -> list[dict[str, Any]]:
        """Semantic live-FAQ hits, or [] if the store/embedder is unavailable."""
        if live_faq_store is None or embedder is None:
            return []
        try:
            query_embedding = await embedder.embed(query)
            if not query_embedding:
                return []
            # `query` is passed raw for the authored-keywords signal that
            # `faq_keyword_weight` blends in; without it the tunable is inert.
            # This path is not normalised at all (see the register's note on the
            # second retrieval path), so raw is all there is here.
            hits = await live_faq_store.search(query_embedding, limit, query_text=query)
        except Exception as e:
            _log.error("live_faq_suggest_failed", query_length=len(query), error=str(e))
            return []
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
        ]

    @router.get("/kb/suggest")
    async def suggest(q: str = "", limit: int = 3) -> dict[str, Any]:
        query = q.strip()
        if not query:
            return {"query": "", "suggestions": []}

        # Live FAQ (semantic) first, then Vertex Search. Live hits rank ahead so
        # CRM edits win; Vertex fills the remaining slots.
        live_suggestions = await _live_faq_suggestions(query, limit)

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

        return {"query": query, "suggestions": merged[:limit]}

    return router
