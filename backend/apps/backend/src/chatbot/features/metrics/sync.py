"""Chatwoot -> BigQuery sync: fetch conversations, map, load the conversations table.

PROTON migrated its CRM from Zendesk to Chatwoot. The batch (Lane B) sync
that populates the BigQuery ``conversations`` table now pages the Chatwoot
conversations API instead of the Zendesk incremental-tickets export. The AI
classification (division/category/subcategory/department/sla) is read back off the
Chatwoot conversation LABELS that ``ChatwootAdapter`` writes at escalation time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import fields, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from google.cloud import bigquery

from chatbot.features.chat.master_child import is_child_case
from chatbot.features.metrics.bigquery_schema import (
    CONVERSATIONS_SCHEMA,
    ai_cost_view_ddls,
    view_ddls_for_settings,
)
from chatbot.features.metrics.faq_schema import FAQ_FEEDBACK_SCHEMA
from chatbot.features.metrics.kb_search_log import ensure_kb_search_log
from chatbot.features.metrics.mapping import (
    ConversationRow,
    apply_working_hours,
    map_chatwoot_conversation_to_row,
)
from chatbot.features.metrics.qa_schema import QA_LABELS_SCHEMA, qa_view_ddls

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)


def _conversations_from_page(page: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract the conversation list from one Chatwoot list-response page.

    The account conversations endpoint wraps results as
    ``{"data": {"payload": [...], "meta": {...}}}``; tolerate a couple of shapes.
    """
    data = page.get("data")
    if isinstance(data, dict):
        payload = data.get("payload")
        if isinstance(payload, list):
            return [c for c in payload if isinstance(c, dict)]
    payload = page.get("payload")
    if isinstance(payload, list):
        return [c for c in payload if isinstance(c, dict)]
    return []


def _inbox_scope(settings: Settings) -> list[int | None]:
    """Inbox ids the SLA scan should cover, from ``settings.sla_inbox_ids``.

    Empty (the default, and what a ``Settings``/stub without the attribute
    at all also resolves to via ``getattr``) preserves pre-existing
    behaviour exactly: scan only ``chatwoot_inbox_id``. ``"*"`` means "no
    inbox filter" (``[None]``) -- needed because the Email inbox a tenant
    needs the escalation timers to watch is normally NOT
    ``chatwoot_inbox_id``. A comma-separated list scans each id in turn.
    Garbage entries are dropped rather than raised on; if that empties the
    list entirely, fall back to the single-inbox default so a malformed
    value degrades safely instead of turning into an unbounded account-wide
    scan. Note ``str.isdigit()`` is true for non-ASCII digit characters
    (e.g. superscript "²") that ``int()`` cannot parse -- use
    ``.isdecimal()``, which only accepts characters ``int()`` accepts, so a
    stray Unicode character degrades instead of raising out of a background
    scan job. Duplicate ids (e.g. a copy-paste config mistake) are deduped,
    preserving order, so a repeated id doesn't get double-fetched -- this
    list also feeds ``/tasks/mine`` directly, where a duplicate would show
    up as visibly duplicated rows.
    """
    raw = (getattr(settings, "sla_inbox_ids", "") or "").strip()
    if not raw:
        return [settings.chatwoot_inbox_id]
    if raw == "*":
        return [None]
    ids: list[int | None] = [int(part) for part in raw.split(",") if part.strip().isdecimal()]
    ids = list(dict.fromkeys(ids))
    return ids or [settings.chatwoot_inbox_id]


def _fetch_conversations_for_inbox(
    base: str, inbox_id: int | None, get_page: Callable[[str], dict[str, Any]]
) -> list[dict[str, Any]]:
    """Page one inbox scope entry until an empty page. ``inbox_id=None``
    omits the query filter entirely (account-wide scan)."""
    conversations: list[dict[str, Any]] = []
    page_num = 1
    while True:
        filter_part = "" if inbox_id is None else f"&inbox_id={inbox_id}"
        url = f"{base}?status=all{filter_part}&page={page_num}"
        page = get_page(url)
        batch = _conversations_from_page(page)
        if not batch:
            break
        # Defensive inbox filter: the API filter should already scope this, but a
        # shared instance may ignore an unknown param, so keep only our inbox.
        conversations.extend(
            c for c in batch if inbox_id in (0, None) or c.get("inbox_id") in (inbox_id, None)
        )
        page_num += 1
    return conversations


def fetch_conversations(
    settings: Settings, *, get_page: Callable[[str], dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Page the Chatwoot account conversations API across the configured
    inbox scope (see ``_inbox_scope`` / ``sla_inbox_ids``).

    Auth MUST use the dashed ``Api-Access-Token`` header (some reverse proxies
    strip underscore headers, mirroring the adapter). Each scope entry pages
    1..N until a page returns fewer conversations than the previous
    non-empty one / an empty page; results accumulate across scope entries.
    """
    if get_page is None:
        token = settings.chatwoot_api_token
        headers = {
            "Api-Access-Token": token,
            "api_access_token": token,
        }

        def get_page(url: str) -> dict[str, Any]:
            with httpx.Client(timeout=30.0) as client:
                res = client.get(url, headers=headers)
                res.raise_for_status()
                return dict(res.json())

    base = (
        f"{settings.chatwoot_api_url.rstrip('/')}"
        f"/api/v1/accounts/{settings.chatwoot_account_id}/conversations"
    )
    conversations: list[dict[str, Any]] = []
    for inbox_id in _inbox_scope(settings):
        conversations.extend(_fetch_conversations_for_inbox(base, inbox_id, get_page))
    return conversations


def _default_get_json(settings: Settings, timeout: float) -> Callable[[str], Any]:
    token = settings.chatwoot_api_token
    headers = {"Api-Access-Token": token, "api_access_token": token}

    def get_json(url: str) -> Any:
        with httpx.Client(timeout=timeout) as client:
            res = client.get(url, headers=headers)
            res.raise_for_status()
            return res.json()

    return get_json


def fetch_metrics_conversations(
    settings: Settings, *, get_page: Callable[[str], dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Page EVERY conversation in the account, for the BigQuery sync.

    Deliberately not ``fetch_conversations``: that one is the SLA engine's
    scan and honours ``sla_inbox_ids``, which a tenant narrows to the inboxes
    whose timers it wants (proton: ``3,5``). The warehouse reports on the
    whole account -- reusing the SLA scope silently dropped proton's API inbox,
    57 of its 116 conversations, from every report.
    """
    base = (
        f"{settings.chatwoot_api_url.rstrip('/')}"
        f"/api/v1/accounts/{settings.chatwoot_account_id}/conversations"
    )
    return _fetch_conversations_for_inbox(base, None, get_page or _default_get_json(settings, 30.0))


_CSAT_MIN, _CSAT_MAX = 1, 5
# Hard stop on paging, so a misbehaving endpoint that never returns an empty
# page cannot spin the sync forever (25/page -> 25k responses).
_CSAT_MAX_PAGES = 1000


def fetch_csat_ratings(
    settings: Settings, *, get_page: Callable[[str], Any] | None = None
) -> dict[int, int]:
    """Chatwoot-native CSAT ratings, as ``{conversation_id: rating}``.

    The backend's own survey writes a ``csat_<n>`` label, but a Chatwoot
    inbox (proton's Twilio-WhatsApp inbox) collects CSAT through Chatwoot's
    built-in survey, which lands only in ``csat_survey_responses``. Only the
    id and the 1-5 rating are kept: the response also carries the contact and
    free-text feedback, which have no business in the warehouse. Pages until
    an empty page. Fails open to ``{}`` -- a CSAT outage must not stop the
    conversations load.
    """
    get = get_page or _default_get_json(settings, 30.0)
    base = (
        f"{settings.chatwoot_api_url.rstrip('/')}"
        f"/api/v1/accounts/{settings.chatwoot_account_id}/csat_survey_responses"
    )
    ratings: dict[int, int] = {}
    page_num = 1
    try:
        while page_num <= _CSAT_MAX_PAGES:
            batch = get(f"{base}?page={page_num}")
            if not isinstance(batch, list) or not batch:
                break
            for item in batch:
                if not isinstance(item, dict):
                    continue
                cid, rating = item.get("conversation_id"), item.get("rating")
                if (
                    isinstance(cid, int)
                    and isinstance(rating, int)
                    and _CSAT_MIN <= rating <= _CSAT_MAX
                ):
                    ratings[cid] = rating
            page_num += 1
    except Exception as e:
        _log.warning("fetch_csat_ratings_failed", error=str(e))
        return {}
    return ratings


def fetch_inbox_hours(
    settings: Settings, inbox_id: int, *, get_page: Callable[[str], dict[str, Any]] | None = None
) -> dict[str, Any] | None:
    """GET one inbox's business-hours config. Returns None on any failure
    (network error, 4xx/5xx, malformed response) — the caller then falls
    back to calendar-time for every row in that inbox, never raises."""
    if get_page is None:
        token = settings.chatwoot_api_token
        headers = {"Api-Access-Token": token, "api_access_token": token}

        def get_page(url: str) -> dict[str, Any]:
            with httpx.Client(timeout=15.0) as client:
                res = client.get(url, headers=headers)
                res.raise_for_status()
                return dict(res.json())

    url = (
        f"{settings.chatwoot_api_url.rstrip('/')}"
        f"/api/v1/accounts/{settings.chatwoot_account_id}/inboxes/{inbox_id}"
    )
    try:
        return get_page(url)
    except Exception as e:
        _log.warning("fetch_inbox_hours_failed", inbox_id=inbox_id, error=str(e))
        return None


def _is_demo_seed(conv: dict[str, Any]) -> bool:
    """True when this conversation carries the demo-seed marker written by
    ``deploy/scripts/seed_demo_data/`` onto every contact/conversation it
    creates (``custom_attributes.demo_seed = <batch_id>``). Chatwoot's
    conversations list already returns ``custom_attributes`` on each item —
    ``map_chatwoot_conversation_to_row`` already reads production fields
    (``case_category``, ``dealer_escalated_at``, ``case_type``,
    ``vehicle_model``) off it, so the field is confirmed present here."""
    custom_attrs = conv.get("custom_attributes")
    return isinstance(custom_attrs, dict) and bool(custom_attrs.get("demo_seed"))


def load_conversations(settings: Settings, rows: list[ConversationRow]) -> None:
    """WRITE_TRUNCATE-load the conversation rows into BigQuery (live)."""
    client = bigquery.Client(project=settings.bigquery_project_id)
    client.create_dataset(
        f"{settings.bigquery_project_id}.{settings.bigquery_dataset}", exists_ok=True
    )
    table_id = (
        f"{settings.bigquery_project_id}.{settings.bigquery_dataset}."
        f"{settings.bigquery_conversations_table}"
    )
    now = datetime.now(UTC).isoformat()
    # Derived field-by-field from the dataclass rather than hand-listed.
    #
    # It WAS hand-listed, and P1 and P3 both added columns to the schema and to
    # ConversationRow while this dict silently kept dropping them -- twelve
    # columns that would have loaded as NULL forever, with the schema, the
    # mapper and the views all looking correct. Nothing failed; the data just
    # was not there. `test_every_conversation_row_field_is_loaded` is the guard
    # that makes the next omission impossible.
    #
    # `synced_at` is the one field with no row counterpart: it records when
    # THIS sync ran, not anything about the conversation.
    json_rows = [
        {**{f.name: getattr(r, f.name) for f in fields(r)}, "synced_at": now} for r in rows
    ]
    job_config = bigquery.LoadJobConfig(
        schema=CONVERSATIONS_SCHEMA, write_disposition="WRITE_TRUNCATE"
    )
    client.load_table_from_json(json_rows, table_id, job_config=job_config).result()


def ensure_views(settings: Settings) -> None:
    """Create/replace the Looker views (live).

    P8 task 6: `csat_by_agent_enabled` and `csat_ranking_min_samples` are
    threaded through here because a flag that never reaches `view_ddls` is a
    flag with no effect -- the per-agent CSAT view would simply never be
    created, with a passing unit test on the DDL builder either way. Off (the
    default) omits the view entirely, so a tenant who has not opted in gets
    the exact same warehouse it had before P8.

    P9 task 4 forwards the hourly-anomaly trio for the same reason, and the two
    tunables for one more: `v_channel_anomaly_hourly` prints `min_baseline` and
    `zscore_k` on every row, so a view built from hardcoded constants would show
    an operator a configuration they do not have.
    """
    client = bigquery.Client(project=settings.bigquery_project_id)
    failed_views: list[str] = []
    for name, ddl in view_ddls_for_settings(settings).items():
        # One invalid view must not stop every view after it: on proton a bad
        # v_ai_vs_human DDL once left the later AI views uncreated, and they
        # read as empty blocks on the Bot report. Log, keep going, and report
        # the failures at the end so the scheduler still sees the run failed.
        try:
            client.query(ddl).result()
        except Exception as e:
            _log.error("ensure_view_failed", view=name, error=str(e))
            failed_views.append(name)

    # The three AI-cost views behind `/metrics/ai-cost`. `ai_cost_view_ddls`
    # existed but nothing called it, so on proton `v_ai_token_usage` was never
    # created and the endpoint 404'd while `token_usage` held rows. Created
    # only when the tenant reports AI cost, and after the conversation views:
    # `token_usage` is created lazily by the first metered call, so on a
    # tenant with no metered traffic yet the view cannot be built -- that is
    # logged and retried next sync, never allowed to fail the sync job.
    if getattr(settings, "ai_cost_reporting_enabled", False):
        try:
            for ddl in ai_cost_view_ddls(
                settings.bigquery_project_id,
                settings.bigquery_dataset,
                reporting_timezone=settings.reporting_timezone,
            ).values():
                client.query(ddl).result()
        except Exception as e:
            _log.warning("ai_cost_views_failed", error=str(e))
    _ensure_quality_and_feedback(client, settings)
    # Task 33: the agent KB search log and its gap view (KB_SEARCH_LOG_ENABLED
    # only; best-effort, never fails the sync job).
    ensure_kb_search_log(client, settings)
    if failed_views:
        raise RuntimeError(
            f"ensure_views: {len(failed_views)} view(s) failed: {', '.join(failed_views)}"
        )


def _ensure_quality_and_feedback(client: Any, settings: Settings) -> None:
    """FIX-82: the tables behind manual QA labels and FAQ ratings, and the two
    QA views the Reports Quality block reads.

    Until 10 Dec nothing on a QA_PROVIDER=noop tenant created them: the QA
    adapter only builds `qa_labels`/`v_quality`/`v_call_qa` when it is the
    active provider, and no code path created `faq_feedback` at all. On proton
    that meant a 404 on `v_quality` on every Reports load and every FAQ rating
    dropped at insert time. Creating them here, empty, is harmless when the
    provider stays off: the Quality block reads an empty view instead of an
    error.

    Best-effort like the AI-cost views: a failure is logged and never fails the
    sync job, and each view is only attempted after its table exists.
    """
    project, dataset = settings.bigquery_project_id, settings.bigquery_dataset
    qa_table = getattr(settings, "bigquery_qa_labels_table", "qa_labels")
    faq_table = getattr(settings, "bigquery_faq_feedback_table", "faq_feedback")
    for table, schema in ((qa_table, QA_LABELS_SCHEMA), (faq_table, FAQ_FEEDBACK_SCHEMA)):
        try:
            client.create_table(
                bigquery.Table(f"{project}.{dataset}.{table}", schema=schema), exists_ok=True
            )
        except Exception as e:
            _log.warning("ensure_table_failed", table=table, error=str(e))
            if table == qa_table:
                qa_table = ""
    if not qa_table:
        return
    for name, ddl in qa_view_ddls(
        project, dataset, qa_table, settings.bigquery_conversations_table
    ).items():
        try:
            client.query(ddl).result()
        except Exception as e:
            _log.warning("ensure_view_failed", view=name, error=str(e))


def run_sync(
    settings: Settings,
    *,
    fetch: Callable[[Settings], list[dict[str, Any]]] | None = None,
    fetch_inbox: Callable[[Settings, int], dict[str, Any] | None] | None = None,
    load: Callable[[Settings, list[ConversationRow]], None] | None = None,
    fetch_csat: Callable[[Settings], dict[int, int]] | None = None,
) -> dict[str, int]:
    """Fetch conversations, map to rows, augment with business-hours timing,
    load. Returns counts. Injectable for tests.

    With ``settings.master_child_cases_enabled`` on, a child case (one that
    carries ``master_case_id``) is dropped the same way: reports count the
    master only.

    When ``settings.metrics_exclude_demo_seed`` is True, conversations
    carrying the ``demo_seed`` custom-attribute marker (stamped by
    ``deploy/scripts/seed_demo_data/``) are dropped before mapping, so they
    never reach BigQuery and never count in the returned totals. Default
    False keeps today's behavior byte-identical.

    Each unique inbox_id's business-hours config is fetched at most once per
    sync run (cached in ``inbox_cache``). A per-inbox fetch failure — whether
    ``fetch_inbox_fn`` returns None (the documented contract) or raises
    (defensive: a caller-supplied ``fetch_inbox`` isn't guaranteed to honor
    that contract) — degrades only that inbox's rows to calendar-time via
    ``apply_working_hours(row, None)``; it never aborts the whole sync.

    The fetch is account-wide (``fetch_metrics_conversations``), not the SLA
    scan's inbox scope. The inbox payload also feeds the channel (Twilio's
    ``medium``), and Chatwoot-native CSAT ratings fill ``csat_score`` where no
    ``csat_<n>`` label exists -- the label wins when both do, since it is the
    backend's own survey answer.
    """
    conversations = (fetch or fetch_metrics_conversations)(settings)
    if settings.metrics_exclude_demo_seed:
        conversations = [c for c in conversations if not _is_demo_seed(c)]
    # Master and child cases (proposal default 1): one issue counts once, so a
    # child case never reaches the warehouse and every view (volume, SLA,
    # resolution, CSAT/NPS) counts the master only. Dropped here rather than
    # in each view: the views are derived from one DDL (`windowed_aggregate_
    # sql` parses it), and a row that is not loaded cannot be miscounted by a
    # view someone adds later. Flag off: never a child, nothing dropped.
    conversations = [c for c in conversations if not is_child_case(c, settings)]
    fetch_inbox_fn = fetch_inbox or fetch_inbox_hours
    inbox_cache: dict[int, dict[str, Any] | None] = {}

    try:
        csat_ratings = (fetch_csat or fetch_csat_ratings)(settings) or {}
    except Exception as e:
        _log.warning("fetch_csat_failed_in_sync", error=str(e))
        csat_ratings = {}

    rows: list[ConversationRow] = []
    for conv in conversations:
        inbox_id = conv.get("inbox_id")
        inbox: dict[str, Any] | None = None
        if isinstance(inbox_id, int):
            if inbox_id not in inbox_cache:
                try:
                    inbox_cache[inbox_id] = fetch_inbox_fn(settings, inbox_id)
                except Exception as e:
                    _log.warning("fetch_inbox_failed_in_sync", inbox_id=inbox_id, error=str(e))
                    inbox_cache[inbox_id] = None
            inbox = inbox_cache[inbox_id]
        row = map_chatwoot_conversation_to_row(conv, inbox)
        if row is None:
            continue
        native = csat_ratings.get(conv["id"]) if isinstance(conv.get("id"), int) else None
        if row.csat_score is None and native is not None:
            row = replace(row, csat_score=native)
        rows.append(
            apply_working_hours(
                row,
                inbox,
                reply_tracking=bool(
                    getattr(settings, "escalation_reply_linking_enabled", False)
                ),
            )
        )

    (load or load_conversations)(settings, rows)
    if load is None:
        try:
            from chatbot.features.metrics.operational_sync import (
                sync_operational_tables_to_bigquery,
            )

            sync_operational_tables_to_bigquery(settings)
        except Exception as exc:
            _log.warning("operational_bq_sync_failed", error=str(exc))
    _log.info("metrics_sync_done", conversations=len(conversations), rows=len(rows))
    return {"conversations": len(conversations), "rows": len(rows)}
