"""Async SQLAlchemy layer for the RSA (roadside assistance) incident log.

Own Postgres table, NOT synced through BigQuery and NOT a Chatwoot
conversation — staff-entered operational data with no message thread,
structurally unlike everything else in this codebase's metrics pipeline.
Patterned on kb_db.py (same _to_async_url upgrade, same lazy-engine +
init-on-startup shape) minus the pgvector-specific bits — RSA has no
embeddings, it's a plain CRUD table.
"""

from __future__ import annotations

from datetime import datetime

import structlog
from sqlalchemy import DateTime, Integer, Text, func, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

_log = structlog.get_logger(__name__)


class Base(DeclarativeBase):
    pass


class RsaIncident(Base):
    __tablename__ = "rsa_incidents"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    incident_date: Mapped[str] = mapped_column(Text, nullable=False)
    vehicle_no: Mapped[str] = mapped_column(Text, nullable=False)
    vehicle_model: Mapped[str | None] = mapped_column(Text)
    # Optional customer phone so Customer 360 phone search can surface RSA
    # incidents (they have no Chatwoot contact). Added after launch: see
    # init_rsa_db for the idempotent ALTER on existing tables.
    customer_phone: Mapped[str | None] = mapped_column(Text)
    cause: Mapped[str] = mapped_column(Text, nullable=False)
    purchased_from: Mapped[str | None] = mapped_column(Text)
    breakdown_location: Mapped[str | None] = mapped_column(Text)
    arrived_location: Mapped[str | None] = mapped_column(Text)
    customer_called_in_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    towing_assigned_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    time_arrived_breakdown_area: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    time_arrived_outlet: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    total_km: Mapped[int | None] = mapped_column(Integer)
    late_reason: Mapped[str | None] = mapped_column(Text)
    remarks: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(Text)
    # Carfix CRM read-only sync columns (Phase 1, 21 Dec 2026). All nullable so
    # existing manual rows and legacy tests continue unchanged.
    external_case_id: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(Text)
    assigned_to: Mapped[str | None] = mapped_column(Text)
    nature_of_call: Mapped[str | None] = mapped_column(Text)
    service_needed: Mapped[str | None] = mapped_column(Text)
    caller_name: Mapped[str | None] = mapped_column(Text)
    workshop: Mapped[str | None] = mapped_column(Text)
    external_url: Mapped[str | None] = mapped_column(Text)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


def _to_async_url(url: str) -> str:
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("sqlite://") and "+aiosqlite" not in url:
        return url.replace("sqlite://", "sqlite+aiosqlite://", 1)
    return url


def build_engine(url: str) -> AsyncEngine:
    return create_async_engine(_to_async_url(url))


def build_session_maker(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


_ALTER_PG = "ALTER TABLE rsa_incidents ADD COLUMN IF NOT EXISTS customer_phone TEXT"
_ALTER_SQLITE = "ALTER TABLE rsa_incidents ADD COLUMN customer_phone TEXT"
_CARFIX_COLUMNS: tuple[tuple[str, str], ...] = (
    ("external_case_id", "TEXT"),
    ("source", "TEXT"),
    ("status", "TEXT"),
    ("assigned_to", "TEXT"),
    ("nature_of_call", "TEXT"),
    ("service_needed", "TEXT"),
    ("caller_name", "TEXT"),
    ("workshop", "TEXT"),
    ("external_url", "TEXT"),
    ("synced_at", "TIMESTAMPTZ"),
)
PHONE_COLUMN_INFO_KEY = "_rsa_phone_column"  # attribute set on the sync engine
CARFIX_COLUMNS_INFO_KEY = "_rsa_carfix_columns"  # attribute set on the sync engine
CARFIX_COLUMN_NAMES: tuple[str, ...] = tuple(name for name, _ in _CARFIX_COLUMNS)


def phone_column_available(bind) -> bool:
    """False only when init_rsa_db could not add/see ``customer_phone``; the
    repository then omits the column instead of erroring on every query."""
    engine = getattr(bind, "sync_engine", bind)
    return bool(getattr(engine, PHONE_COLUMN_INFO_KEY, True))


def carfix_columns_available(bind) -> bool:
    """False only when init_rsa_db could not add/see the Carfix sync columns."""
    engine = getattr(bind, "sync_engine", bind)
    return bool(getattr(engine, CARFIX_COLUMNS_INFO_KEY, True))


async def init_rsa_db(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # create_all never alters an existing table, so a tenant whose
    # rsa_incidents predates customer_phone needs the column added in place.
    # Idempotent and nullable. FAIL-OPEN: it runs in its own transaction (a
    # failed statement aborts a Postgres transaction) and any error is logged
    # and swallowed -- a migration hiccup (permissions, lock timeout) must not
    # crash backend startup; RSA then works without the phone column.
    setattr(engine.sync_engine, PHONE_COLUMN_INFO_KEY, True)
    setattr(engine.sync_engine, CARFIX_COLUMNS_INFO_KEY, True)
    try:
        async with engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                await conn.execute(text(_ALTER_PG))
                for col_name, col_type in _CARFIX_COLUMNS:
                    await conn.execute(
                        text(
                            f"ALTER TABLE rsa_incidents ADD COLUMN IF NOT EXISTS "
                            f"{col_name} {col_type}"
                        )
                    )
            else:
                cols = {
                    c[1]
                    for c in (
                        await conn.execute(text("PRAGMA table_info(rsa_incidents)"))
                    ).fetchall()
                }
                if "customer_phone" not in cols:
                    await conn.execute(text(_ALTER_SQLITE))
                for col_name, col_type in _CARFIX_COLUMNS:
                    if col_name not in cols:
                        sqlite_type = "TIMESTAMP" if col_type == "TIMESTAMPTZ" else col_type
                        await conn.execute(
                            text(f"ALTER TABLE rsa_incidents ADD COLUMN {col_name} {sqlite_type}")
                        )
    except Exception as exc:
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT customer_phone FROM rsa_incidents LIMIT 0"))
            present = True
        except Exception:
            present = False
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT external_case_id FROM rsa_incidents LIMIT 0"))
            carfix_present = True
        except Exception:
            carfix_present = False
        setattr(engine.sync_engine, PHONE_COLUMN_INFO_KEY, present)
        setattr(engine.sync_engine, CARFIX_COLUMNS_INFO_KEY, carfix_present)
        _log.warning(
            "rsa_customer_phone_migration_failed",
            table="rsa_incidents",
            column="customer_phone",
            column_present=present,
            error_type=type(exc).__name__,
        )
