"""Thread-safe PostgreSQL connection pools (read-write & read-only) and advisory-locked migration runner."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from contextengine.config import Settings

MIGRATION_ADVISORY_LOCK_ID = 728391041


class PostgresDatabase:
    """Manages thread-safe psycopg read-write and read-only pools and ordered SQL migrations."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._rw_pool: Any = None
        self._ro_pool: Any = None
        self._pool_lock = threading.Lock()
        self._closed = False

    def _ensure_rw_pool(self) -> Any:
        if self._rw_pool is None:
            with self._pool_lock:
                if self._closed:
                    raise RuntimeError("PostgresDatabase is closed")
                if self._rw_pool is None:
                    from psycopg_pool import ConnectionPool

                    dsn = self.settings.pg_rw_dsn.get_secret_value() if self.settings.pg_rw_dsn else ""
                    if not dsn:
                        raise RuntimeError("PG_RW_DSN is required for read-write PostgreSQL access")
                    self._rw_pool = ConnectionPool(
                        conninfo=dsn,
                        min_size=1,
                        max_size=10,
                        timeout=5.0,
                        max_idle=300.0,
                        max_lifetime=3600.0,
                        check=ConnectionPool.check_connection,
                        kwargs={"options": "-c lock_timeout=5000ms"},
                        open=True,
                    )
        return self._rw_pool

    def _ensure_ro_pool(self) -> Any:
        if self._ro_pool is None:
            with self._pool_lock:
                if self._closed:
                    raise RuntimeError("PostgresDatabase is closed")
                if self._ro_pool is None:
                    from psycopg_pool import ConnectionPool

                    dsn = self.settings.pg_ro_dsn.get_secret_value() if self.settings.pg_ro_dsn else ""
                    if not dsn:
                        raise RuntimeError("PG_RO_DSN is required for read-only PostgreSQL access")
                    timeout_ms = int(self.settings.query_statement_timeout_ms)
                    self._ro_pool = ConnectionPool(
                        conninfo=dsn,
                        min_size=1,
                        max_size=10,
                        timeout=5.0,
                        max_idle=300.0,
                        max_lifetime=3600.0,
                        check=ConnectionPool.check_connection,
                        kwargs={
                            "options": (
                                f"-c default_transaction_read_only=on "
                                f"-c statement_timeout={timeout_ms} "
                                f"-c lock_timeout=2000ms"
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
            except Exception:
                conn.rollback()
                raise

    @contextmanager
    def ro_connection(self) -> Iterator[Any]:
        pool = self._ensure_ro_pool()
        with pool.connection() as conn:
            try:
                yield conn
            except Exception:
                conn.rollback()
                raise

    def run_migrations(self, migrations_dir: Path | None = None) -> list[str]:
        """Apply ordered *.sql files idempotently under a transaction-scoped advisory lock."""
        if migrations_dir is None:
            migrations_dir = Path(__file__).resolve().parents[3] / "migrations"
        applied: list[str] = []
        sql_files = sorted(migrations_dir.glob("*.sql"))
        with self.rw_connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_ADVISORY_LOCK_ID,))
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS public.schema_migrations (
                            filename TEXT PRIMARY KEY,
                            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )
                        """
                    )
                    cur.execute("SELECT filename FROM public.schema_migrations")
                    existing = {row[0] for row in cur.fetchall()}
                    for path in sql_files:
                        if path.name in existing:
                            continue
                        cur.execute(path.read_text(encoding="utf-8"))
                        cur.execute(
                            "INSERT INTO public.schema_migrations (filename) VALUES (%s)",
                            (path.name,),
                        )
                        applied.append(path.name)
        return applied

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            if self._rw_pool is not None:
                self._rw_pool.close()
                self._rw_pool = None
            if self._ro_pool is not None:
                self._ro_pool.close()
                self._ro_pool = None

    def __enter__(self) -> PostgresDatabase:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
