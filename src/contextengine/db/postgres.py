"""PostgreSQL 16 connection pool management (separate RW and strictly read-only RO roles)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from psycopg_pool import ConnectionPool

from contextengine.config import Settings

MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "migrations"


class PostgresDatabase:
    """Manages separate RW (ingestion/CLI) and strictly RO (agent query) psycopg pools."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self._pool_lock = threading.Lock()
        self._closed = False
        self._rw_pool: ConnectionPool[Any] | None = None
        self._ro_pool: ConnectionPool[Any] | None = None

    def _ensure_rw_pool(self) -> ConnectionPool[Any]:
        with self._pool_lock:
            if self._closed:
                raise RuntimeError("PostgresDatabase has been closed")
            if self._rw_pool is None:
                if self.settings.pg_rw_dsn is None:
                    raise RuntimeError("PG_RW_DSN is required for read-write database operations")
                self._rw_pool = ConnectionPool(
                    conninfo=self.settings.pg_rw_dsn.get_secret_value(),
                    min_size=1,
                    max_size=10,
                    timeout=5.0,
                    max_idle=300.0,
                    max_lifetime=3600.0,
                    check=ConnectionPool.check_connection,
                    kwargs={
                        "options": (
                            f"-c statement_timeout={self.settings.query_statement_timeout_ms} "
                            "-c lock_timeout=5000"
                        )
                    },
                    open=True,
                )
            return self._rw_pool

    def _ensure_ro_pool(self) -> ConnectionPool[Any]:
        with self._pool_lock:
            if self._closed:
                raise RuntimeError("PostgresDatabase has been closed")
            if self._ro_pool is None:
                if self.settings.pg_ro_dsn is None:
                    raise RuntimeError("PG_RO_DSN is required for read-only query operations")
                self._ro_pool = ConnectionPool(
                    conninfo=self.settings.pg_ro_dsn.get_secret_value(),
                    min_size=1,
                    max_size=10,
                    timeout=5.0,
                    max_idle=300.0,
                    max_lifetime=3600.0,
                    check=ConnectionPool.check_connection,
                    kwargs={
                        "options": (
                            "-c default_transaction_read_only=on "
                            f"-c statement_timeout={self.settings.query_statement_timeout_ms} "
                            "-c lock_timeout=5000"
                        )
                    },
                    open=True,
                )
            return self._ro_pool

    @contextmanager
    def rw_connection(self) -> Iterator[Any]:
        pool = self._ensure_rw_pool()
        with pool.connection() as conn:
            try:
                yield conn
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise

    @contextmanager
    def ro_connection(self, *, principals: Iterable[str] | None = None) -> Iterator[Any]:
        """Yield a strictly read-only connection, optionally binding transaction-local RLS principals."""
        pool = self._ensure_ro_pool()
        with pool.connection() as conn:
            try:
                if principals is not None:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT set_config('contextengine.principals_json', %s, true)",
                            (json.dumps(sorted(set(principals))),),
                        )
                yield conn
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise

    def run_migrations(self, migrations_dir: Path | None = None) -> list[str]:
        """Apply ordered SQL migrations idempotently under a PostgreSQL advisory lock."""
        target_dir = migrations_dir or MIGRATIONS_DIR
        applied: list[str] = []
        with self.rw_connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '60s'")
                    cur.execute("SELECT pg_advisory_xact_lock(728391041)")
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS public.contextengine_schema_migrations (
                            filename TEXT PRIMARY KEY,
                            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )
                        """
                    )
                    cur.execute("SELECT filename FROM public.contextengine_schema_migrations")
                    already = {row[0] for row in cur.fetchall()}

                    for sql_file in sorted(target_dir.glob("*.sql")):
                        if sql_file.name in already:
                            continue
                        sql = sql_file.read_text(encoding="utf-8")
                        if "-- no-transaction" in sql.splitlines()[:3]:
                            continue
                        cur.execute(sql)
                        cur.execute(
                            "INSERT INTO public.contextengine_schema_migrations (filename) VALUES (%s)",
                            (sql_file.name,),
                        )
                        applied.append(sql_file.name)
        return applied

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            rw_pool = self._rw_pool
            ro_pool = self._ro_pool
            self._rw_pool = None
            self._ro_pool = None
        if rw_pool is not None:
            rw_pool.close()
        if ro_pool is not None:
            ro_pool.close()
