"""Async SQLAlchemy + pgvector layer for the knowledge base.

Patterned on ``agent/app/db/session.py``: ``_to_async_url`` upgrades bare
``postgresql://`` / ``sqlite://`` URLs to their async driver form. The engine
is built lazily (only when ``knowledge_pg_enabled``) so the backend boots
without a DB when the feature is off. ``init_kb_db`` ensures the ``vector``
extension, tables, and the HNSW index exist (no Alembic, matching the repo).
"""

from __future__ import annotations

from datetime import datetime

import structlog
from pgvector.sqlalchemy import Vector
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, Text, func, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

_log = structlog.get_logger(__name__)

EMBEDDING_DIM = 768  # text-embedding-004


class Base(DeclarativeBase):
    pass


class KbDocument(Base):
    __tablename__ = "kb_documents"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source_type: Mapped[str] = mapped_column(Text, nullable=False)
    original_filename: Mapped[str | None] = mapped_column(Text)
    mime_type: Mapped[str | None] = mapped_column(Text)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    error: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    doc_type: Mapped[str] = mapped_column(
        Text, nullable=False, default="document", server_default=text("'document'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    chunks: Mapped[list["KbChunk"]] = relationship(
        "KbChunk", cascade="all, delete-orphan", passive_deletes=True
    )


class KbChunk(Base):
    __tablename__ = "kb_chunks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(
        Text, ForeignKey("kb_documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIM), nullable=False)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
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


async def init_kb_db(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS kb_chunks_embedding_idx "
                "ON kb_chunks USING hnsw (embedding vector_cosine_ops)"
            )
        )
    await _upgrade_kb_documents(engine)


# Same three columns, types and defaults as scripts/ops/kb_alter_2026-12.sql.
# create_all never alters an existing table, and every ORM read of
# kb_documents names these columns, so a tenant whose table predates Phase 4
# would lose its operator KB until the SQL ran. The manual script stays the
# controlled path; this makes deploy order irrelevant.
_KB_DOCUMENT_UPGRADES = (
    "ALTER TABLE kb_documents "
    "ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT true, "
    "ADD COLUMN IF NOT EXISTS valid_until TIMESTAMPTZ NULL, "
    "ADD COLUMN IF NOT EXISTS doc_type TEXT NOT NULL DEFAULT 'document'"
)


async def _upgrade_kb_documents(engine: AsyncEngine) -> None:
    """Own transaction with a 5 s lock_timeout: the ALTER needs a brief ACCESS
    EXCLUSIVE lock and must not queue behind a long query and block KB reads.
    Fail open -- a failure leaves the KB degraded (logged), never aborts boot."""
    if engine.dialect.name != "postgresql":
        return
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            await conn.execute(text(_KB_DOCUMENT_UPGRADES))
    except Exception as exc:
        _log.error("kb_schema_upgrade_failed", error_type=type(exc).__name__, error=str(exc))
