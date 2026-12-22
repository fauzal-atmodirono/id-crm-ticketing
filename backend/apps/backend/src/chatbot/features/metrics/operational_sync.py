"""Sync Postgres operational tables into BigQuery so BQ is the single analytical
source of truth for Power BI and management reporting.

Mirrors three operational tables from ``DATABASE_URL`` into the tenant's
BigQuery dataset (``settings.bigquery_project_id`` / ``settings.bigquery_dataset``)
using idempotent ``WRITE_TRUNCATE`` load jobs, then ensures three Power BI-ready
views:

- ``rsa_incidents``       -> ``v_rsa_summary``
- ``call_queue_visits``   -> ``v_call_queue_daily``
- ``call_dial_outcomes``  -> ``v_call_dial_outcomes_daily``

Every table sync is fail-open: missing tables (e.g. a tenant with voice/RSA
off), missing ``DATABASE_URL``, or transient BQ errors log a warning and never
abort the main ``conversations`` sync.
"""

from __future__ import annotations

import os
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

import psycopg
import structlog
from google.cloud import bigquery

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

KL_TZ = "Asia/Kuala_Lumpur"

RSA_INCIDENTS_SCHEMA: list[bigquery.SchemaField] = [
    bigquery.SchemaField("id", "STRING"),
    bigquery.SchemaField("incident_date", "STRING"),
    bigquery.SchemaField("vehicle_no", "STRING"),
    bigquery.SchemaField("vehicle_model", "STRING"),
    bigquery.SchemaField("cause", "STRING"),
    bigquery.SchemaField("purchased_from", "STRING"),
    bigquery.SchemaField("breakdown_location", "STRING"),
    bigquery.SchemaField("arrived_location", "STRING"),
    bigquery.SchemaField("customer_called_in_time", "TIMESTAMP"),
    bigquery.SchemaField("towing_assigned_time", "TIMESTAMP"),
    bigquery.SchemaField("time_arrived_breakdown_area", "TIMESTAMP"),
    bigquery.SchemaField("time_arrived_outlet", "TIMESTAMP"),
    bigquery.SchemaField("total_km", "INT64"),
    bigquery.SchemaField("late_reason", "STRING"),
    bigquery.SchemaField("remarks", "STRING"),
    bigquery.SchemaField("created_by", "STRING"),
    bigquery.SchemaField("created_at", "TIMESTAMP"),
    bigquery.SchemaField("updated_at", "TIMESTAMP"),
    bigquery.SchemaField("customer_phone", "STRING"),
    bigquery.SchemaField("external_case_id", "STRING"),
    bigquery.SchemaField("source", "STRING"),
    bigquery.SchemaField("status", "STRING"),
    bigquery.SchemaField("assigned_to", "STRING"),
    bigquery.SchemaField("nature_of_call", "STRING"),
    bigquery.SchemaField("service_needed", "STRING"),
    bigquery.SchemaField("caller_name", "STRING"),
    bigquery.SchemaField("workshop", "STRING"),
    bigquery.SchemaField("external_url", "STRING"),
    bigquery.SchemaField("synced_at", "TIMESTAMP"),
]

CALL_QUEUE_VISITS_SCHEMA: list[bigquery.SchemaField] = [
    bigquery.SchemaField("call_sid", "STRING"),
    bigquery.SchemaField("entered_at", "TIMESTAMP"),
    bigquery.SchemaField("attempts", "INT64"),
    bigquery.SchemaField("last_attempt_at", "TIMESTAMP"),
    bigquery.SchemaField("urgent", "BOOL"),
    bigquery.SchemaField("outcome", "STRING"),
    bigquery.SchemaField("ended_at", "TIMESTAMP"),
    bigquery.SchemaField("answered_after_seconds", "FLOAT64"),
    bigquery.SchemaField("answered_at", "TIMESTAMP"),
    bigquery.SchemaField("hangup_at", "TIMESTAMP"),
    bigquery.SchemaField("talk_seconds", "INT64"),
    bigquery.SchemaField("agent_id", "INT64"),
    bigquery.SchemaField("in_working_hours", "BOOL"),
    bigquery.SchemaField("is_rsa", "BOOL"),
    bigquery.SchemaField("misdial", "BOOL"),
]

CALL_DIAL_OUTCOMES_SCHEMA: list[bigquery.SchemaField] = [
    bigquery.SchemaField("call_sid", "STRING"),
    bigquery.SchemaField("outcome", "STRING"),
    bigquery.SchemaField("dial_status", "STRING"),
    bigquery.SchemaField("day", "STRING"),
    bigquery.SchemaField("occurred_at", "TIMESTAMP"),
]

OPERATIONAL_TABLES: dict[str, list[bigquery.SchemaField]] = {
    "rsa_incidents": RSA_INCIDENTS_SCHEMA,
    "call_queue_visits": CALL_QUEUE_VISITS_SCHEMA,
    "call_dial_outcomes": CALL_DIAL_OUTCOMES_SCHEMA,
}


def operational_view_ddls(project: str, dataset: str) -> dict[str, str]:
    """Power BI-ready views over the synced operational tables."""
    prefix = f"`{project}.{dataset}"
    return {
        "v_rsa_summary": (
            f"CREATE OR REPLACE VIEW {prefix}.v_rsa_summary` AS "
            f"SELECT "
            f"  id, external_case_id, COALESCE(source, 'manual') AS source, "
            f"  status, assigned_to, COALESCE(nature_of_call, cause) AS nature_of_call, "
            f"  service_needed, caller_name, customer_phone, vehicle_model, vehicle_no, "
            f"  COALESCE(workshop, arrived_location, purchased_from) AS workshop, "
            f"  incident_date, customer_called_in_time, towing_assigned_time, "
            f"  time_arrived_breakdown_area, time_arrived_outlet, total_km, "
            f"  TIMESTAMP_DIFF(time_arrived_breakdown_area, customer_called_in_time, MINUTE) "
            f"    AS arrival_minutes, "
            f"  CASE "
            f"    WHEN time_arrived_breakdown_area IS NOT NULL "
            f"     AND customer_called_in_time IS NOT NULL "
            f"    THEN TIMESTAMP_DIFF(time_arrived_breakdown_area, customer_called_in_time, MINUTE) < 60 "
            f"    ELSE NULL "
            f"  END AS arrived_within_60min, "
            f"  synced_at "
            f"FROM {prefix}.rsa_incidents`"
        ),
        "v_call_queue_daily": (
            f"CREATE OR REPLACE VIEW {prefix}.v_call_queue_daily` AS "
            f"SELECT "
            f"  DATE(entered_at, '{KL_TZ}') AS day, "
            f"  COUNTIF(NOT COALESCE(is_rsa, FALSE) AND NOT COALESCE(misdial, FALSE) "
            f"    AND COALESCE(in_working_hours, TRUE)) AS careline_offered, "
            f"  COUNTIF(NOT COALESCE(is_rsa, FALSE) AND NOT COALESCE(misdial, FALSE) "
            f"    AND COALESCE(in_working_hours, TRUE) AND outcome = 'answered') AS careline_answered, "
            f"  COUNTIF(NOT COALESCE(is_rsa, FALSE) AND NOT COALESCE(misdial, FALSE) "
            f"    AND COALESCE(in_working_hours, TRUE) AND outcome = 'abandoned') AS careline_abandoned, "
            f"  AVG(IF(NOT COALESCE(is_rsa, FALSE) AND NOT COALESCE(misdial, FALSE) "
            f"    AND COALESCE(in_working_hours, TRUE) AND outcome = 'answered', "
            f"    answered_after_seconds, NULL)) AS careline_avg_queue_seconds, "
            f"  AVG(IF(NOT COALESCE(is_rsa, FALSE) AND NOT COALESCE(misdial, FALSE) "
            f"    AND COALESCE(in_working_hours, TRUE) AND talk_seconds IS NOT NULL, "
            f"    CAST(talk_seconds AS FLOAT64), NULL)) AS careline_aht_seconds, "
            f"  SAFE_DIVIDE("
            f"    100.0 * COUNTIF(NOT COALESCE(is_rsa, FALSE) AND NOT COALESCE(misdial, FALSE) "
            f"      AND COALESCE(in_working_hours, TRUE) AND outcome = 'abandoned'), "
            f"    COUNTIF(NOT COALESCE(is_rsa, FALSE) AND NOT COALESCE(misdial, FALSE) "
            f"      AND COALESCE(in_working_hours, TRUE))"
            f"  ) AS careline_abandon_pct, "
            f"  COUNTIF(COALESCE(is_rsa, FALSE) AND talk_seconds IS NOT NULL) AS rsa_aht_calls, "
            f"  COUNTIF(COALESCE(is_rsa, FALSE) AND talk_seconds IS NOT NULL "
            f"    AND talk_seconds < 600) AS rsa_within_10min, "
            f"  SAFE_DIVIDE("
            f"    100.0 * COUNTIF(COALESCE(is_rsa, FALSE) AND talk_seconds IS NOT NULL "
            f"      AND talk_seconds < 600), "
            f"    COUNTIF(COALESCE(is_rsa, FALSE) AND talk_seconds IS NOT NULL)"
            f"  ) AS rsa_within_10min_pct "
            f"FROM {prefix}.call_queue_visits` "
            f"WHERE entered_at IS NOT NULL "
            f"GROUP BY day"
        ),
        "v_call_dial_outcomes_daily": (
            f"CREATE OR REPLACE VIEW {prefix}.v_call_dial_outcomes_daily` AS "
            f"SELECT "
            f"  COALESCE(day, FORMAT_DATE('%Y-%m-%d', DATE(occurred_at, '{KL_TZ}'))) AS day, "
            f"  outcome, dial_status, COUNT(*) AS calls "
            f"FROM {prefix}.call_dial_outcomes` "
            f"GROUP BY day, outcome, dial_status"
        ),
    }


def _json_safe(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _fetch_pg_rows(db_url: str, table: str, columns: list[str]) -> list[dict[str, Any]] | None:
    """Return rows as JSON-safe dicts, or None if the table doesn't exist yet."""
    sync_url = db_url.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(sync_url) as conn:
        exists = conn.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = %s",
            (table,),
        ).fetchone()
        if not exists:
            return None
        existing_cols = {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s",
                (table,),
            ).fetchall()
        }
        select_cols = [c for c in columns if c in existing_cols]
        if not select_cols:
            return []
        col_sql = ", ".join(f'"{c}"' for c in select_cols)
        cur = conn.execute(f'SELECT {col_sql} FROM "{table}"')  # noqa: S608
        out: list[dict[str, Any]] = []
        for raw_row in cur.fetchall():
            item = {c: _json_safe(v) for c, v in zip(select_cols, raw_row, strict=True)}
            for c in columns:
                item.setdefault(c, None)
            out.append(item)
        return out


def sync_operational_tables_to_bigquery(
    settings: Settings,
    *,
    db_url: str | None = None,
    bq_client: Any | None = None,
    fetch_rows: Any | None = None,
) -> dict[str, int]:
    """Mirror Postgres operational tables to BigQuery and refresh Power BI views.

    Returns ``{table_name: row_count}`` for tables that were synced.
    """
    project = getattr(settings, "bigquery_project_id", "") or ""
    dataset = getattr(settings, "bigquery_dataset", "") or ""
    if not project or not dataset:
        return {}

    resolved_url = (
        db_url
        or getattr(settings, "database_url", None)
        or os.environ.get("DATABASE_URL")
        or os.environ.get("RSA_DATABASE_URL")
    )
    if not resolved_url and fetch_rows is None:
        return {}

    client = bq_client or bigquery.Client(project=project)
    fetcher = fetch_rows or _fetch_pg_rows
    counts: dict[str, int] = {}

    for table_name, schema in OPERATIONAL_TABLES.items():
        cols = [f.name for f in schema]
        try:
            rows = fetcher(resolved_url, table_name, cols)
            if rows is None:
                continue
            table_ref = f"{project}.{dataset}.{table_name}"
            if rows:
                job_config = bigquery.LoadJobConfig(
                    schema=schema,
                    write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
                )
                client.load_table_from_json(rows, table_ref, job_config=job_config).result()
            else:
                table = bigquery.Table(table_ref, schema=schema)
                client.create_table(table, exists_ok=True)
            counts[table_name] = len(rows)
        except Exception as exc:
            _log.warning("operational_bq_sync_table_failed", table=table_name, error=str(exc))

    for view_name, ddl in operational_view_ddls(project, dataset).items():
        try:
            client.query(ddl).result()
        except Exception as exc:
            _log.warning("operational_bq_view_failed", view=view_name, error=str(exc))

    if counts:
        _log.info("operational_bq_sync_done", **counts)
    return counts
