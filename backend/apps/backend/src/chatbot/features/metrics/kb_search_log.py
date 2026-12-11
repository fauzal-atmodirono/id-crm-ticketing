"""Agent KB search log (Task 33, RFP 4.56-8 "KB improvement").

"Many agents searched X and no FAQ answered it" is the most direct signal of a
missing FAQ, and nothing recorded agent searches: `v_ai_kb_improvement` could
only guess from the bot's own Unresolved Query classifications.

**Which path is logged, and why only that one.** `GET /kb/suggest` is the
agent's FAQ search -- the composer's suggestion strip (on the latest customer
message and on the agent's typing draft) and the agent-assist panel. It is the
only retrieval path that scores live FAQ entries against a floor, so it is the
only place "did an FAQ answer this?" exists to record. The customer-facing bot
does not call it: the WhatsApp `/chat/turn` agent, `/assist/suggest` and the
copilot ground on `KnowledgePort.search_kb` (Vertex + merged live FAQ), which
carries no score and no agent identity. Those are not logged.

**Where it goes, and why.** Straight to a BigQuery table (`kb_search_log`)
through `insert_rows_json`, the pattern `faq_feedback_adapter` already uses: no
new store, no new sync job, and the metrics sync's `ensure_views` creates the
table and the gap view next to the others. The write runs after the response
(a FastAPI background task, in a thread), so a slow or failed insert can never
delay or break the agent's search.

**Who searched.** Only a search from an identified agent session is logged: the
Chatwoot session triplet the fork already sends to the report endpoints
(`x-chatwoot-access-token` / `-client` / `-uid`), resolved with the shared
`TokenValidator` (a cache hit after the first call). An anonymous call is not
logged at all -- there is no one to count, and "distinct agents" is the whole
gap rule. `source` (optional query param) says which surface asked; the
automatic lookup of a CUSTOMER's message is recorded but not counted as an
agent search, or one message seen by three agents would read as a gap.

**PII.** The query is masked before it is stored, with the repo's display
masker (`privacy.pii.mask_pii_text`: phone, e-mail, MyKad IC, card, VIN,
passport) plus a vehicle-plate shape it does not cover. A masked token is
replaced whole by `<masked>` -- the masker keeps the last digits for display,
and a log needs none of them -- and a plate by `<plate>`. Then the text is
lower-cased, punctuation dropped and whitespace collapsed, so the same search
typed twice groups as one query.

Gated by KB_SEARCH_LOG_ENABLED (default off: no port, no identity lookup, no
table, no view) and needs METRICS_PROVIDER=bigquery.
"""

# ruff: noqa: S608  # DDL generation: project/dataset/table are internal config

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

import structlog
from google.cloud import bigquery

from chatbot.features.privacy.pii import MASK, mask_pii_text

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

KB_SEARCH_GAPS_VIEW = "v_kb_search_gaps"
# The fork's automatic lookup of the latest customer message (patch 0056). It
# is the customer's text, not an agent's search, so it never makes a gap.
CUSTOMER_MESSAGE_SOURCE = "customer_message"
_MAX_QUERY = 200
_MAX_SOURCE = 32

KB_SEARCH_LOG_SCHEMA: list[bigquery.SchemaField] = [
    bigquery.SchemaField("searched_at", "TIMESTAMP", mode="REQUIRED"),
    bigquery.SchemaField("agent_id", "STRING", mode="REQUIRED"),
    # Masked and normalised (normalise_kb_query); never the raw text.
    bigquery.SchemaField("query", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("top_hit_id", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("top_hit_source", "STRING", mode="NULLABLE"),
    # Live FAQ hits only: the Vertex search returns no score.
    bigquery.SchemaField("top_hit_score", "FLOAT64", mode="NULLABLE"),
    # Whether any live FAQ scored at or above `score_floor`. NULL = the FAQ
    # store could not be asked (outage): neither an answer nor a gap.
    bigquery.SchemaField("faq_above_floor", "BOOL", mode="NULLABLE"),
    bigquery.SchemaField("score_floor", "FLOAT64", mode="NULLABLE"),
    bigquery.SchemaField("source", "STRING", mode="NULLABLE"),
]


# --- normalisation -------------------------------------------------------------

# Malaysian plate shapes the display masker does not cover, kept narrow so a
# model name (X50, S70, e.MAS 7) or "at 10" is never taken for one: two or
# three capitals + up to four digits (+ a suffix letter), "W 1234 B", or a
# lower-case plate typed as one word ("vab1234").
_PLATE = re.compile(
    r"(?<![A-Za-z0-9.])"
    r"(?:[A-Z]{2,3}[ -]?\d{1,4}[A-Z]?|[A-Z] \d{1,4} [A-Z]{1,3}|[a-z]{2,3}\d{1,4}[a-z]?)"
    r"(?![A-Za-z0-9])"
)
_PLATE_SENTINEL = ""
_MASKED_SHAPE = re.compile(rf"[{MASK}*]")
_NON_WORD = re.compile(r"[^\w]+")


def normalise_kb_query(text: str) -> str:
    """Masked, lower-cased, punctuation-free, whitespace-collapsed, <= 200."""
    masked = _PLATE.sub(f" {_PLATE_SENTINEL} ", mask_pii_text(text or ""))
    words: list[str] = []
    for token in masked.split():
        if _PLATE_SENTINEL in token:
            words.append("<plate>")
        elif _MASKED_SHAPE.search(token):
            words.append("<masked>")
        else:
            word = _NON_WORD.sub("", token.lower())
            if word:
                words.append(word)
    return " ".join(words)[:_MAX_QUERY].strip()


def normalise_source(source: str | None) -> str | None:
    code = _NON_WORD.sub("_", (source or "").strip().lower()).strip("_")[:_MAX_SOURCE]
    return code or None


# --- the record and the port ----------------------------------------------------


@dataclass(frozen=True)
class KbSearchRecord:
    searched_at: datetime
    agent_id: str
    query: str
    top_hit_id: str | None
    top_hit_source: str | None
    top_hit_score: float | None
    faq_above_floor: bool | None
    score_floor: float | None
    source: str | None

    def as_row(self) -> dict[str, Any]:
        return {
            "searched_at": self.searched_at.isoformat(),
            "agent_id": self.agent_id,
            "query": self.query,
            "top_hit_id": self.top_hit_id,
            "top_hit_source": self.top_hit_source,
            "top_hit_score": self.top_hit_score,
            "faq_above_floor": self.faq_above_floor,
            "score_floor": self.score_floor,
            "source": self.source,
        }


class KbSearchLogPort(Protocol):
    async def record(self, rec: KbSearchRecord) -> None:
        """Best-effort: persist one search. Must never raise."""
        ...


class NoOpKbSearchLog:
    async def record(self, rec: KbSearchRecord) -> None:  # noqa: ARG002
        return None


class BigQueryKbSearchLog:
    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        self._table = (
            f"{settings.bigquery_project_id}.{settings.bigquery_dataset}."
            f"{getattr(settings, 'bigquery_kb_search_log_table', 'kb_search_log')}"
        )
        self._client = client or bigquery.Client(project=settings.bigquery_project_id)

    def _insert(self, rec: KbSearchRecord) -> None:
        try:
            errors = self._client.insert_rows_json(self._table, [rec.as_row()])
            if errors:
                _log.error("kb_search_log_insert_errors", errors=errors)
        except Exception as e:  # best-effort: logging must never break a search
            _log.error("kb_search_log_insert_failed", error=str(e))

    async def record(self, rec: KbSearchRecord) -> None:
        await asyncio.to_thread(self._insert, rec)


def build_kb_search_log_port(settings: Settings) -> KbSearchLogPort:
    """The BigQuery writer when the log is on and there is a warehouse, else a
    no-op. A client that will not initialise falls back to the no-op: the
    search itself must keep working."""
    if (
        getattr(settings, "kb_search_log_enabled", False)
        and settings.metrics_provider == "bigquery"
    ):
        try:
            return BigQueryKbSearchLog(settings)
        except Exception as e:
            _log.error("kb_search_log_init_failed_falling_back_to_noop", error=str(e))
    return NoOpKbSearchLog()


# --- the table and the gap view ---------------------------------------------------------

KB_SEARCH_GAPS_BASIS_TEMPLATE = (
    "A gap is an agent search, normalised (phone numbers, e-mails, IDs and plates "
    "masked; case and punctuation ignored), made by at least {min_agents} "
    "different agents in the period where no search found a live FAQ at or above "
    "the score floor (KB_SCORE_FLOOR). Only searches from an identified agent "
    "session are logged. The automatic lookup of a customer own message is not "
    "an agent search, and a search made while the FAQ store was unavailable "
    "counts neither way. Draft-typing searches are partial sentences, so a gap "
    "is a prompt for a human check against the FAQ list, not a verdict."
)


def kb_search_gaps_view_ddl(
    project: str, dataset: str, table: str = "kb_search_log", reporting_timezone: str = "UTC"
) -> str:
    """`v_kb_search_gaps`: one row per (day, query, agent) -- day grain, so the
    period read can roll it up and count DISTINCT agents over the window (a
    per-day distinct count cannot be summed). `faq_checked` separates "no FAQ
    above the floor" from "the FAQ store was down"."""
    from chatbot.features.metrics.bigquery_schema import _validate_timezone  # noqa: PLC0415

    zone = _validate_timezone(reporting_timezone)
    tz = "" if zone == "UTC" else f", '{zone}'"
    return (
        f"CREATE OR REPLACE VIEW `{project}.{dataset}.{KB_SEARCH_GAPS_VIEW}` AS "
        f"SELECT DATE(searched_at{tz}) AS day, query, agent_id, "
        f"COUNT(*) AS searches, "
        f"COUNTIF(faq_above_floor) AS faq_hits, "
        f"COUNTIF(faq_above_floor IS NOT NULL) AS faq_checked, "
        f"MAX(top_hit_score) AS best_score "
        f"FROM `{project}.{dataset}.{table}` "
        f"WHERE COALESCE(source, '') != '{CUSTOMER_MESSAGE_SOURCE}' "
        f"GROUP BY day, query, agent_id"
    )


def ensure_kb_search_log(client: Any, settings: Settings) -> None:
    """Create `kb_search_log` (if missing) and then `v_kb_search_gaps`, when the
    log is on. Best-effort like the quality/feedback tables: a failure is
    logged, never raised, and the view is only attempted after its table."""
    if not getattr(settings, "kb_search_log_enabled", False):
        return
    project, dataset = settings.bigquery_project_id, settings.bigquery_dataset
    table = getattr(settings, "bigquery_kb_search_log_table", "kb_search_log")
    try:
        client.create_table(
            bigquery.Table(f"{project}.{dataset}.{table}", schema=KB_SEARCH_LOG_SCHEMA),
            exists_ok=True,
        )
    except Exception as e:
        _log.warning("ensure_table_failed", table=table, error=str(e))
        return
    try:
        client.query(
            kb_search_gaps_view_ddl(project, dataset, table, settings.reporting_timezone)
        ).result()
    except Exception as e:
        _log.warning("ensure_view_failed", view=KB_SEARCH_GAPS_VIEW, error=str(e))
