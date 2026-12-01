"""PostgreSQL connection pools (read-write and read-only) and SQL migration runner."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from contextengine.config import Settings


class PostgresDatabase:
    """Manages psycopg read-write and read-only connection pools and ordered SQL migrations."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._rw_pool: Any = None
        self._ro_pool: Any = None

    def _ensure_rw_pool(self) -> Any:
        if self._rw_pool is None:
            from psycopg_pool import ConnectionPool

            self._rw_pool = ConnectionPool(
                conninfo=self.settings.pg_rw_dsn,
                min_size=1,
                max_size=10,
                open=True,
            )
        return self._rw_pool

    def _ensure_ro_pool(self) -> Any:
        if self._ro_pool is None:
            from psycopg_pool import ConnectionPool

            timeout_ms = int(self.settings.query_statement_timeout_ms)
            self._ro_pool = ConnectionPool(
                conninfo=self.settings.pg_ro_dsn,
                min_size=1,
                max_size=10,
                kwargs={
                    "options": (
                        f"-c default_transaction_read_only=on "
                        f"-c statement_timeout={timeout_ms}"
                    )
                },
                open=True,
            )
        return self._ro_pool

    @contextmanager
    def rw_connection(self) -> Iterator[Any]:
        pool = self._ensure_rw_pool()
        with pool.connection() as conn:
            yield conn

    @contextmanager
    def ro_connection(self) -> Iterator[Any]:
        pool = self._ensure_ro_pool()
        with pool.connection() as conn:
            yield conn

    def run_migrations(self, migrations_dir: Path | None = None) -> list[str]:
        """Apply all ordered *.sql files in migrations_dir idempotently."""
        if migrations_dir is None:
            migrations_dir = Path(__file__).resolve().parents[3] / "migrations"
        applied: list[str] = []
        sql_files = sorted(migrations_dir.glob("*.sql"))
        with self.rw_connection() as conn:
            with conn.cursor() as cur:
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
            conn.commit()
        return applied

    def close(self) -> None:
        if self._rw_pool is not None:
            self._rw_pool.close()
            self._rw_pool = None
        if self._ro_pool is not None:
            self._ro_pool.close()
            self._ro_pool = None
