"""Agent KB search log (Task 33, RFP 4.56-8 "KB improvement").

"Many agents searched X and no FAQ answered it" is the most direct signal of a
missing FAQ, and nothing recorded agent searches: `v_ai_kb_improvement` could
only guess from the bot's own Unresolved Query classifications.

**Which path is logged, and why only that one.** `GET /kb/suggest` is the
agent's FAQ search. It is the only retrieval path that scores live FAQ entries
against a floor, so it is the only place "did an FAQ answer this?" exists to
record. The customer-facing bot does not call it: the WhatsApp `/chat/turn`
agent, `/assist/suggest` and the copilot ground on `KnowledgePort.search_kb`
(Vertex + merged live FAQ), which carries no score and no agent identity.
Those are not logged.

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
gap rule.

**Only explicit agent searches: logging is opt-in.** `source` (optional query
param) says which surface asked. Only a call with `source=search` is logged.
Everything else is dropped before anything is written -- not even the session
is resolved: no source at all, the composer's automatic lookup of a
customer's message (`customer_message`), its lookup of the agent's half-typed
reply (`draft`), and any other source. Those lookups carry names, addresses
and vehicle details in free text that no masker can be trusted to catch, and
they are not searches an agent chose to make. The fork's composer calls send
no source today, so opt-in is what keeps them out if the fork starts sending
the session headers before it tags them; a surface that wants its searches
counted must send `source=search`.

**PII.** The query is masked before it is stored, in three layers (fix
round 1, after a review found plates, glued phones and spaced ICs leaking):

1. Separators. `: ; / = #` become spaces, and so do `.`, `-` and `_`
   anywhere outside an e-mail, so `hp:0123456789`, `no.0123456789`,
   `012/345/6789`, `wxy-1234`, `no.WXY1234` and `vba_1234` reach the maskers
   as plain tokens.
2. The repo's display masker (`privacy.pii.mask_pii_text`: phone, e-mail,
   MyKad IC, card, VIN, passport) and a vehicle-plate rule it does not have:
   one to three letters and one to four digits, glued (`wxy1234`, `W1234X`) or
   spaced (`wxy 1234`, `w 1234 x`, `WA 1234A`), in any case. A masked token is replaced
   whole by `<masked>` -- the masker keeps the last digits for display, and a
   log needs none of them -- and a plate by `<plate>`.
3. A backstop: any token with six or more digits in a row, and any run of
   number tokens holding six or more digits between them (`900101 14 5678`,
   `012 345 6789`), becomes `<masked>`.

Over-masking is accepted (`abs2`, `rm 500` and a full date are masked);
leaking is not. Two exceptions keep the report readable: Proton model names
(`_MODEL_NAMES`: X50, X70, X90, S70, e.MAS 5/7, with or without a space or a
dot; `e.mas` is split to `e mas` and still recognised) are never plates, and a
common short word before a one- or two-digit number (`at 10`, `no 2`) is not a
plate. Then the text is lower-cased,
punctuation dropped and whitespace collapsed, so the same search typed twice
groups as one query, and cut to 200 characters on a word boundary so a
placeholder is never cut in half.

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
# The one `source` that is logged: an explicit agent search. Opt-in.
AGENT_SEARCH_SOURCE = "search"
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

# Layer 1: separators that glue PII to a label or to itself.
_HARD_SEPARATORS = re.compile(r"[:;/=#]")
# Outside an e-mail, `.`, `-` and `_` only ever join words, numbers or a
# label to a value: every one is a separator ("no.WXY1234", "vba_1234").
_SOFT_SEPARATORS = re.compile(r"[._-]")

# Layer 2: Malaysian plates the display masker does not cover. Model names
# are compared with spaces and dots removed; the longer names cannot take a
# plate's shape and are listed so the allowlist reads as the whole range.
_MODEL_NAMES = frozenset(
    {"x50", "x70", "x90", "s70", "emas5", "emas7"}
    | {"saga", "persona", "iriz", "exora", "preve", "ertiga"}
)
_GLUED_PLATE = re.compile(r"[a-z]{1,3}\d{1,4}[a-z]{0,3}")
_PLATE_LETTERS = re.compile(r"[a-z]{1,3}")
# The number of a spaced plate, with its suffix letter glued on or not
# ("wa 1234", "WA 1234A").
_PLATE_NUMBER = re.compile(r"\d{1,4}[a-z]?")
_PLATE_SUFFIX = re.compile(r"[a-z]")
# A common short word before a 1-2 digit number ("at 10", "no 2", "rm 50") is
# not a plate. A longer number after it still is: plates win ties.
_SHORT_NUMBER = 2
_NOT_PLATE_WORDS = frozenset(
    {
        "a", "am", "an", "and", "are", "as", "at", "be", "by", "can", "day",
        "do", "for", "get", "go", "has", "hr", "if", "in", "is", "it", "km",
        "me", "my", "no", "now", "of", "on", "or", "per", "pm", "rm", "so",
        "the", "to", "up", "us", "via", "vs", "we", "yes",
        "ada", "apa", "dan", "di", "ke", "nak", "utk", "yg",
    }
)  # fmt: skip

# Layer 3: the digit backstop.
_LONG_DIGITS = re.compile(r"\d{6,}")
_BACKSTOP_DIGITS = 6

_MASKED = "<masked>"
_PLATE = "<plate>"
_MASKED_SHAPE = re.compile(rf"[{MASK}*]")
_NON_WORD = re.compile(r"[\W_]+")


def _separate(text: str) -> str:
    """Layer 1. An e-mail keeps its dots, dashes and underscores for the
    e-mail masker."""
    tokens = _HARD_SEPARATORS.sub(" ", text).split()
    return " ".join(t if "@" in t else _SOFT_SEPARATORS.sub(" ", t) for t in tokens)


def _is_model(*parts: str) -> bool:
    return "".join(parts) in _MODEL_NAMES


def _digits(word: str) -> int:
    return sum(c.isdigit() for c in word)


def _mask_plates(words: list[str]) -> list[str]:
    """Layer 2 over the cleaned words (placeholders pass through)."""
    out: list[str] = []
    i = 0
    while i < len(words):
        word = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else ""
        prev = words[i - 1] if i else ""
        if (
            _GLUED_PLATE.fullmatch(word)
            and not _is_model(word)
            and not (prev == "e" and _is_model(prev, word))  # "e.mas7"
        ):
            out.append(_PLATE)
            i += 1
            continue
        if (
            _PLATE_LETTERS.fullmatch(word)
            and _PLATE_NUMBER.fullmatch(nxt)
            and not _is_model(word, nxt)
            and not (prev == "e" and _is_model(prev, word, nxt))  # "e mas 7"
            and not (word in _NOT_PLATE_WORDS and _digits(nxt) <= _SHORT_NUMBER)
        ):
            out.append(_PLATE)
            i += 2
            if i < len(words) and _PLATE_SUFFIX.fullmatch(words[i]):
                i += 1  # "w 1234 x": the suffix letter is part of the plate
            continue
        out.append(word)
        i += 1
    return out


def _mask_digit_runs(words: list[str]) -> list[str]:
    """Layer 3: no six digits survive, together or split across tokens."""
    out: list[str] = []
    run: list[str] = []

    def flush() -> None:
        if sum(len(w) for w in run) >= _BACKSTOP_DIGITS:
            out.append(_MASKED)
        else:
            out.extend(run)
        run.clear()

    for word in words:
        if word.isdigit():
            run.append(word)
            continue
        flush()
        out.append(_MASKED if _LONG_DIGITS.search(word) else word)
    flush()
    return out


def _cap(words: list[str]) -> str:
    """<= 200 characters, cut between words so a placeholder stays whole."""
    kept: list[str] = []
    length = 0
    for word in words:
        add = len(word) + (1 if kept else 0)
        if length + add > _MAX_QUERY:
            if not kept:  # one word longer than the cap: never a placeholder
                kept.append(word[:_MAX_QUERY])
            break
        kept.append(word)
        length += add
    return " ".join(kept)


def normalise_kb_query(text: str) -> str:
    """Masked, lower-cased, punctuation-free, whitespace-collapsed, <= 200."""
    words: list[str] = []
    for token in mask_pii_text(_separate(text or "")).split():
        # Backstop: the e-mail masker could not parse this address ("ali!@x.com"),
        # and the strip below would glue the pieces back together and leak them.
        if "@" in token or _MASKED_SHAPE.search(token):
            words.append(_MASKED)
        else:
            word = _NON_WORD.sub("", token.lower())
            if word:
                words.append(word)
    return _cap(_mask_digit_runs(_mask_plates(words)))


def normalise_source(source: str | None) -> str | None:
    code = _NON_WORD.sub("_", (source or "").strip().lower()).strip("_")[:_MAX_SOURCE]
    return code or None


def is_agent_search(source: str | None) -> bool:
    """Only an explicit agent search (`source=search`) is ever logged. No
    source, `customer_message`, `draft` and anything else are dropped."""
    return normalise_source(source) == AGENT_SEARCH_SOURCE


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
    "the score floor (KB_SCORE_FLOOR). Only explicit searches (a surface "
    "that marks its calls as an agent search) from an identified agent session "
    "are logged: the automatic lookups of a customer message or of a reply "
    "being typed, and any untagged call, are never stored. A search made while "
    "the FAQ store was unavailable counts neither way. A gap is a prompt for a "
    "human check against the FAQ list, not a verdict."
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
        # Nothing else is written (is_agent_search); the view says so too.
        f"WHERE source = '{AGENT_SEARCH_SOURCE}' "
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
