"""C1: init_kb_db upgrades an existing kb_documents table by itself, so the
backend can deploy before scripts/ops/kb_alter_2026-12.sql has been run."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

from chatbot.features.chat.kb_db import init_kb_db


class _FakeConn:
    def __init__(self, log: list[str], fail_on: str | None) -> None:
        self._log = log
        self._fail_on = fail_on

    async def execute(self, stmt):
        sql = str(stmt)
        self._log.append(sql)
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError("lock timeout")

    async def run_sync(self, fn):
        self._log.append("create_all")


class _FakeEngine:
    def __init__(self, dialect: str = "postgresql", fail_on: str | None = None) -> None:
        self.dialect = SimpleNamespace(name=dialect)
        self.log: list[str] = []
        self._fail_on = fail_on

    @contextlib.asynccontextmanager
    async def begin(self):
        self.log.append("BEGIN")
        yield _FakeConn(self.log, self._fail_on)


@pytest.mark.asyncio
async def test_init_kb_db_adds_the_phase4_columns_with_a_lock_timeout() -> None:
    engine = _FakeEngine()
    await init_kb_db(engine)  # type: ignore[arg-type]
    sql = " ".join(engine.log)
    assert "SET LOCAL lock_timeout = '5s'" in sql
    for col in (
        "ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT true",
        "ADD COLUMN IF NOT EXISTS valid_until TIMESTAMPTZ NULL",
        "ADD COLUMN IF NOT EXISTS doc_type TEXT NOT NULL DEFAULT 'document'",
    ):
        assert col in sql
    assert sql.index("lock_timeout") < sql.index("ALTER TABLE kb_documents")
    # the upgrade runs in its own transaction, after create_all's
    assert engine.log.count("BEGIN") == 2
    assert engine.log.index("create_all") < engine.log.index("BEGIN", 2)


@pytest.mark.asyncio
async def test_failing_alter_does_not_abort_startup() -> None:
    engine = _FakeEngine(fail_on="ALTER TABLE")
    await init_kb_db(engine)  # type: ignore[arg-type]  # must not raise


@pytest.mark.asyncio
async def test_alter_is_postgres_only() -> None:
    engine = _FakeEngine(dialect="sqlite")
    await init_kb_db(engine)  # type: ignore[arg-type]
    assert "ALTER TABLE" not in " ".join(engine.log)
