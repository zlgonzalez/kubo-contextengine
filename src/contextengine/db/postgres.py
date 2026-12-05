"""PostgreSQL 16 connection pool management (separate RW and strictly read-only RO roles)."""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from psycopg_pool import ConnectionPool, PoolTimeout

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
                            "-c statement_timeout=300000 "
                            "-c lock_timeout=5000 "
                            "-c idle_in_transaction_session_timeout=15000"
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
                            "-c lock_timeout=5000 "
                            "-c idle_in_transaction_session_timeout=15000"
                        )
                    },
                    open=True,
                )
            return self._ro_pool

    @staticmethod
    def _diagnose_pool_timeout(conninfo: str, original_exc: PoolTimeout) -> None:
        """Surface the underlying PostgreSQL OperationalError instead of an opaque PoolTimeout."""
        import psycopg

        try:
            with psycopg.connect(conninfo, connect_timeout=3):
                pass
        except Exception as diag_exc:
            raise ConnectionError(
                f"PostgreSQL connection failed ({type(diag_exc).__name__}): {diag_exc}"
            ) from diag_exc
        raise original_exc

    @contextmanager
    def rw_connection(self) -> Iterator[Any]:
        pool = self._ensure_rw_pool()
        try:
            conn_cm = pool.connection()
            conn = conn_cm.__enter__()
        except PoolTimeout as exc:
            assert self.settings.pg_rw_dsn is not None
            self._diagnose_pool_timeout(self.settings.pg_rw_dsn.get_secret_value(), exc)
            raise
        exc_info: tuple[Any, Any, Any] = (None, None, None)
        try:
            yield conn
        except BaseException:
            exc_info = sys.exc_info()
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn_cm.__exit__(*exc_info)

    @contextmanager
    def ro_connection(
        self,
        *,
        principals: Iterable[str] | None = None,
        repeatable_read: bool = False,
    ) -> Iterator[Any]:
        """Yield a strictly read-only connection inside a transaction with optional RLS principal binding."""
        pool = self._ensure_ro_pool()
        try:
            conn_cm = pool.connection()
            conn = conn_cm.__enter__()
        except PoolTimeout as exc:
            assert self.settings.pg_ro_dsn is not None
            self._diagnose_pool_timeout(self.settings.pg_ro_dsn.get_secret_value(), exc)
            raise
        exc_info: tuple[Any, Any, Any] = (None, None, None)
        try:
            with conn.transaction():
                if repeatable_read:
                    with conn.cursor() as cur:
                        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                if principals is not None:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT acl.set_request_principals(%s::text[])",
                            (sorted(set(principals)),),
                        )
                yield conn
        except BaseException:
            exc_info = sys.exc_info()
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn_cm.__exit__(*exc_info)

    def resolve_user_principals(self, sub: str, email: str | None = None) -> list[str]:
        """Resolve additional group principals via PostgreSQL SECURITY DEFINER function acl.resolve_user_principals."""
        with self.ro_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT acl.resolve_user_principals(%s, %s)", (sub, email))
            row = cur.fetchone()
            return list(row[0] or []) if row else []

    def run_migrations(self, migrations_dir: Path | None = None) -> list[str]:
        """Apply ordered SQL migrations idempotently under a PostgreSQL advisory lock."""
        target_dir = migrations_dir or MIGRATIONS_DIR
        applied: list[str] = []
        no_tx_files: list[Path] = []

        with self.rw_connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '60s'")
                    cur.execute("SET LOCAL statement_timeout = '0'")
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
                            no_tx_files.append(sql_file)
                            continue
                        cur.execute(sql)
                        cur.execute(
                            "INSERT INTO public.contextengine_schema_migrations (filename) VALUES (%s)",
                            (sql_file.name,),
                        )
                        applied.append(sql_file.name)

        # Execute non-transactional migrations on a dedicated autocommit connection outside the pool (SYS-H4)
        if no_tx_files:
            import psycopg

            assert self.settings.pg_rw_dsn is not None
            with psycopg.connect(self.settings.pg_rw_dsn.get_secret_value(), autocommit=True) as conn:
                with conn.cursor() as cur:
                    locked = False
                    try:
                        cur.execute("SET lock_timeout = '60s'")
                        cur.execute("SET statement_timeout = '0'")
                        cur.execute("SELECT pg_advisory_lock(728391041)")
                        locked = True
                        cur.execute("SELECT filename FROM public.contextengine_schema_migrations")
                        already_now = {row[0] for row in cur.fetchall()}
                        for sql_file in no_tx_files:
                            if sql_file.name in already_now:
                                continue
                            cur.execute(sql_file.read_text(encoding="utf-8"))
                            cur.execute(
                                "INSERT INTO public.contextengine_schema_migrations (filename) "
                                "VALUES (%s) ON CONFLICT DO NOTHING",
                                (sql_file.name,),
                            )
                            applied.append(sql_file.name)
                    finally:
                        if locked:
                            try:
                                cur.execute("SELECT pg_advisory_unlock(728391041)")
                            except Exception:
                                pass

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
