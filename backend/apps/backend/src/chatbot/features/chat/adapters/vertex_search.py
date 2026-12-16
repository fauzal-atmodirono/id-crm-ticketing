from __future__ import annotations

import html
import re
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

import structlog
from google.cloud import discoveryengine_v1beta as discoveryengine

from chatbot.features.chat.models import KbArticle
from chatbot.features.chat.ports import KnowledgePort

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SCRAPED_GCS_RE = re.compile(r"^gs://[^/]+/scraped_data/([^/]+)\.html$")
_MAX_EXTRACTED_CHARS = 1800


def _clean_text(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    cleaned = html.unescape(_HTML_TAG_RE.sub("", raw))
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _extract_field_texts(items: Any, field: str) -> list[str]:
    """Read text values from a protobuf RepeatedComposite/list of MapComposite/dicts."""
    if items is None or isinstance(items, str | bytes) or not isinstance(items, Iterable):
        return []
    out: list[str] = []
    for item in items:
        if isinstance(item, Mapping):
            val = _clean_text(item.get(field))
            if val:
                out.append(val)
    return out


def _normalise_link(link: str) -> str:
    """Convert raw scraped GCS URIs (gs://.../scraped_data/emas.proton.com_e-mas-5.html)
    into clickable https://emas.proton.com/e-mas-5 URLs."""
    m = _SCRAPED_GCS_RE.match(link.strip())
    if not m:
        return link
    slug = m.group(1)
    if "_" in slug:
        host, path = slug.split("_", 1)
        return f"https://{host}/{path.replace('_', '/')}"
    return f"https://{slug}"


class VertexAISearchAdapter(KnowledgePort):
    """Adapter for searching Vertex AI Search (Discovery Engine) unstructured website data store."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # The full resource name of the search engine branch
        self._serving_config_path = f"projects/{settings.vertex_search_project_id}/locations/{settings.vertex_search_location}/collections/default_collection/engines/{settings.vertex_search_engine_id}/servingConfigs/default_search"

    async def search_kb(self, query: str, limit: int = 2) -> list[KbArticle]:
        """Search the Vertex AI Search engine for pages matching the query.

        Args:
            query: The search term or question.
            limit: Maximum search results to return.
        """
        _log.info("searching_vertex_ai_search", query=query, limit=limit)

        try:
            import asyncio

            def run_search() -> list[KbArticle]:
                client = discoveryengine.SearchServiceClient()

                spec_request = discoveryengine.SearchRequest(
                    serving_config=self._serving_config_path,
                    query=query,
                    page_size=limit,
                    content_search_spec=discoveryengine.SearchRequest.ContentSearchSpec(
                        snippet_spec=discoveryengine.SearchRequest.ContentSearchSpec.SnippetSpec(
                            return_snippet=True
                        ),
                        extractive_content_spec=discoveryengine.SearchRequest.ContentSearchSpec.ExtractiveContentSpec(
                            max_extractive_answer_count=1,
                            max_extractive_segment_count=2,
                        ),
                    ),
                )

                try:
                    response = client.search(request=spec_request)
                except Exception as spec_err:
                    # Standard-tier engines reject extractive/snippet specs with
                    # InvalidArgument/FailedPrecondition; retry plain search.
                    err_text = str(spec_err).lower()
                    if any(k in err_text for k in ("enterprise", "extractive", "snippet", "invalid")):
                        _log.info("vertex_ai_search_retrying_without_content_spec", error=str(spec_err))
                        response = client.search(
                            request=discoveryengine.SearchRequest(
                                serving_config=self._serving_config_path,
                                query=query,
                                page_size=limit,
                            )
                        )
                    else:
                        raise

                articles = []

                for result in response.results:
                    doc = result.document
                    # We populated `struct_data` at ingest time with the real
                    # title + canonical URL. Vertex's `derived_struct_data`
                    # overrides `link` with the GCS URI, which is useless to
                    # the agent — prefer ours, fall back to Vertex's view.
                    struct_data = dict(doc.struct_data) if doc.struct_data else {}
                    derived_data = dict(doc.derived_struct_data) if doc.derived_struct_data else {}

                    title = (
                        struct_data.get("title")
                        or derived_data.get("title")
                        or doc.id
                        or "PROTON Page"
                    )
                    raw_link = struct_data.get("link") or derived_data.get("link") or ""
                    link = _normalise_link(str(raw_link)) if raw_link else ""

                    # Prefer ingest-time body_excerpt; otherwise read Enterprise
                    # extractive_segments / extractive_answers / snippets from
                    # derived_struct_data (which arrive as protobuf
                    # RepeatedComposite / MapComposite, NOT plain list/dict).
                    content = ""
                    excerpt = struct_data.get("body_excerpt")
                    if isinstance(excerpt, str) and excerpt.strip():
                        content = excerpt.strip()
                    if not content:
                        segments = _extract_field_texts(
                            derived_data.get("extractive_segments"), "content"
                        )
                        if segments:
                            content = "\n\n".join(segments)[:_MAX_EXTRACTED_CHARS]
                    if not content:
                        answers = _extract_field_texts(
                            derived_data.get("extractive_answers"), "content"
                        )
                        if answers:
                            content = "\n\n".join(answers)[:_MAX_EXTRACTED_CHARS]
                    if not content:
                        snippets = _extract_field_texts(
                            derived_data.get("snippets"), "snippet"
                        )
                        if snippets:
                            content = " ".join(snippets)[:_MAX_EXTRACTED_CHARS]
                    if not content:
                        content = _clean_text(derived_data.get("snippet"))
                    if not content:
                        content = f"See: {title}"

                    # Vertex returns repeated fields as a protobuf
                    # RepeatedComposite (not a list), so accept any non-string
                    # iterable rather than checking `isinstance(..., list)`.
                    raw_images = struct_data.get("image_urls")
                    image_urls: list[str] = []
                    if raw_images is not None and not isinstance(raw_images, str | bytes):
                        try:
                            image_urls = [str(u) for u in raw_images]
                        except TypeError:
                            image_urls = []
                    articles.append(
                        KbArticle(
                            title=title,
                            content=content,
                            url=link,
                            source_type=(
                                str(struct_data["source_type"])
                                if struct_data.get("source_type") is not None
                                else None
                            ),
                            price=(
                                str(struct_data["price"])
                                if struct_data.get("price") is not None
                                else None
                            ),
                            image_urls=image_urls,
                            brochure_url=(
                                str(struct_data["brochure_url"])
                                if struct_data.get("brochure_url") is not None
                                else None
                            ),
                        )
                    )
                return articles

            # Execute run_search in the default event loop executor to prevent blocking the async event loop
            return await asyncio.to_thread(run_search)

        except Exception as e:
            _log.error("vertex_ai_search_failed", query=query, error=str(e))
            return []
