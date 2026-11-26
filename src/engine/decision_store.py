"""
Decision ledger: persists every underwriting decision for retrieval and audit.

Two interchangeable backends share one async interface (``DecisionRepository``):

* ``PostgresDecisionStore`` - production. Used whenever ``DATABASE_URL`` is set. Safe for many
  concurrent Modal containers: each holds a small asyncpg pool, and schema creation is serialised
  with a Postgres advisory lock so simultaneous cold starts cannot race.
* ``SQLiteDecisionStore`` - local development and tests (zero infrastructure). Do NOT use it on
  Modal: the container filesystem is ephemeral, and sharing one SQLite file across containers via a
  Volume corrupts it (no cross-host file locking).

``create_decision_store()`` picks the backend from settings, so the API and engine never care which
one is in use.
"""

import asyncio
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from src.common.config import AppSettings, settings
from src.common.schemas import DecisionPage, DecisionRecord, UnderwritingDecision

if TYPE_CHECKING:
    import asyncpg


class DecisionRepository(Protocol):
    """The contract every ledger backend implements."""

    backend: str

    async def aopen(self) -> None: ...
    async def aclose(self) -> None: ...
    async def save(self, record: DecisionRecord) -> None: ...
    async def get(self, decision_id: str) -> DecisionRecord | None: ...
    async def list(
        self,
        limit: int = 50,
        offset: int = 0,
        application_id: str | None = None,
        decision: UnderwritingDecision | None = None,
    ) -> DecisionPage: ...
    async def aping(self) -> bool: ...


def create_decision_store(cfg: AppSettings | None = None) -> DecisionRepository:
    """Postgres when DATABASE_URL is configured, otherwise SQLite at DECISION_STORE_PATH."""
    cfg = cfg or settings
    if cfg.database_url is not None:
        return PostgresDecisionStore(
            cfg.database_url.get_secret_value(),
            min_size=cfg.db_pool_min_size,
            max_size=cfg.db_pool_max_size,
            command_timeout=cfg.db_command_timeout_seconds,
        )
    return SQLiteDecisionStore(cfg.decision_store_path)


# --------------------------------------------------------------------------------------
# PostgreSQL (production)
# --------------------------------------------------------------------------------------

_PG_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS decisions (
        decision_id    TEXT PRIMARY KEY,
        application_id TEXT        NOT NULL,
        decision       TEXT        NOT NULL,
        decided_at     TIMESTAMPTZ NOT NULL,
        decided_by     TEXT        NOT NULL,
        request_id     TEXT,
        record         JSONB       NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_decisions_decided_at ON decisions (decided_at DESC, decision_id DESC)",
    "CREATE INDEX IF NOT EXISTS ix_decisions_application ON decisions (application_id, decided_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_decisions_decision ON decisions (decision, decided_at DESC)",
)
# Arbitrary constant: serialises CREATE TABLE/INDEX when several containers start at once.
_SCHEMA_LOCK_ID = 7_301_204_117


class PostgresDecisionStore:
    backend = "postgres"

    def __init__(
        self, dsn: str, *, min_size: int = 1, max_size: int = 5, command_timeout: float = 10.0
    ):
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._command_timeout = command_timeout
        self._pool: asyncpg.Pool | None = None

    @property
    def pool(self) -> "asyncpg.Pool":
        if self._pool is None:
            raise RuntimeError("PostgresDecisionStore is not open; call aopen() first.")
        return self._pool

    async def aopen(self) -> None:
        if self._pool is not None:
            return
        import asyncpg  # gateway-only dependency; keep it out of GPU/training imports

        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=self._min_size,
            max_size=self._max_size,
            command_timeout=self._command_timeout,
            # Required behind PgBouncer-style poolers in transaction mode (Neon, Supabase,
            # RDS Proxy), where server-side prepared statements do not survive between queries.
            statement_cache_size=0,
        )
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK_ID)
            for statement in _PG_SCHEMA:
                await conn.execute(statement)

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def save(self, record: DecisionRecord) -> None:
        await self.pool.execute(
            "INSERT INTO decisions (decision_id, application_id, decision, decided_at, decided_by,"
            " request_id, record) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)",
            record.decision_id,
            record.memo.application_id,
            record.memo.decision.value,
            record.decided_at,
            record.decided_by,
            record.request_id,
            record.model_dump_json(),
        )

    async def get(self, decision_id: str) -> DecisionRecord | None:
        raw = await self.pool.fetchval(
            "SELECT record::text FROM decisions WHERE decision_id = $1", decision_id
        )
        return DecisionRecord.model_validate_json(raw) if raw is not None else None

    async def list(
        self,
        limit: int = 50,
        offset: int = 0,
        application_id: str | None = None,
        decision: UnderwritingDecision | None = None,
    ) -> DecisionPage:
        where: list[str] = []
        params: list[Any] = []
        if application_id:
            params.append(application_id)
            where.append(f"application_id = ${len(params)}")
        if decision:
            params.append(decision.value)
            where.append(f"decision = ${len(params)}")
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        n = len(params)

        async with self.pool.acquire() as conn:
            total = await conn.fetchval(f"SELECT COUNT(*) FROM decisions {clause}", *params)
            rows = await conn.fetch(
                f"SELECT record::text AS record FROM decisions {clause} "
                f"ORDER BY decided_at DESC, decision_id DESC LIMIT ${n + 1} OFFSET ${n + 2}",
                *params,
                limit,
                offset,
            )
        return DecisionPage(
            items=[DecisionRecord.model_validate_json(r["record"]) for r in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def aping(self) -> bool:
        await self.pool.fetchval("SELECT 1")
        return True


# --------------------------------------------------------------------------------------
# SQLite (local development and tests)
# --------------------------------------------------------------------------------------

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    decision_id    TEXT PRIMARY KEY,
    application_id TEXT NOT NULL,
    decision       TEXT NOT NULL,
    decided_at     TEXT NOT NULL,
    decided_by     TEXT NOT NULL,
    request_id     TEXT,
    record_json    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_decisions_application ON decisions (application_id, decided_at);
CREATE INDEX IF NOT EXISTS ix_decisions_decided_at ON decisions (decided_at);
"""


class SQLiteDecisionStore:
    """Single-process ledger. Calls run in a worker thread so the event loop never blocks."""

    backend = "sqlite"

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # -- lifecycle -----------------------------------------------------------------------
    def open(self) -> None:
        if self._conn is not None:
            return
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SQLITE_SCHEMA)
        self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    # -- sync operations -----------------------------------------------------------------
    def _save(self, record: DecisionRecord) -> None:
        with self._lock, self.conn:  # one transaction per decision
            self.conn.execute(
                "INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.decision_id,
                    record.memo.application_id,
                    record.memo.decision.value,
                    record.decided_at.isoformat(),
                    record.decided_by,
                    record.request_id,
                    record.model_dump_json(),
                ),
            )

    def _get(self, decision_id: str) -> DecisionRecord | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT record_json FROM decisions WHERE decision_id = ?", (decision_id,)
            ).fetchone()
        return DecisionRecord.model_validate_json(row[0]) if row else None

    def _list(
        self,
        limit: int,
        offset: int,
        application_id: str | None,
        decision: UnderwritingDecision | None,
    ) -> DecisionPage:
        where, params = [], []
        if application_id:
            where.append("application_id = ?")
            params.append(application_id)
        if decision:
            where.append("decision = ?")
            params.append(decision.value)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._lock:
            total = self.conn.execute(
                f"SELECT COUNT(*) FROM decisions {clause}", params
            ).fetchone()[0]
            rows = self.conn.execute(
                f"SELECT record_json FROM decisions {clause} "
                "ORDER BY decided_at DESC, decision_id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return DecisionPage(
            items=[DecisionRecord.model_validate_json(r[0]) for r in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    def ping(self) -> bool:
        with self._lock:
            self.conn.execute("SELECT 1").fetchone()
        return True

    # -- async facade --------------------------------------------------------------------
    async def aopen(self) -> None:
        await asyncio.to_thread(self.open)

    async def aclose(self) -> None:
        await asyncio.to_thread(self.close)

    async def save(self, record: DecisionRecord) -> None:
        await asyncio.to_thread(self._save, record)

    async def get(self, decision_id: str) -> DecisionRecord | None:
        return await asyncio.to_thread(self._get, decision_id)

    async def list(
        self,
        limit: int = 50,
        offset: int = 0,
        application_id: str | None = None,
        decision: UnderwritingDecision | None = None,
    ) -> DecisionPage:
        return await asyncio.to_thread(self._list, limit, offset, application_id, decision)

    async def aping(self) -> bool:
        return await asyncio.to_thread(self.ping)
