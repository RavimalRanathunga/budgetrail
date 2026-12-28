"""Where traces are kept. `Store` is the interface; `SQLiteStore` is the local default."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol

Status = Literal["running", "ok", "error"]

DEFAULT_PATH = Path(".budgetrail") / "traces.db"


@dataclass(frozen=True)
class RunRecord:
    """One traced run: a tree of spans and LLM calls."""

    id: str
    project: str
    name: str
    started_at: datetime
    ended_at: datetime | None = None
    status: Status = "running"


@dataclass(frozen=True)
class SpanRecord:
    """One step of a run. `parent_id` is None for a step at the top of the run."""

    id: str
    run_id: str
    parent_id: str | None
    name: str
    started_at: datetime
    ended_at: datetime | None = None
    status: Status = "running"
    error: str | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CallRecord:
    """One LLM call. `span_id` is the step that made it, or None outside any span."""

    id: str
    run_id: str
    span_id: str | None
    provider: str
    model: str
    started_at: datetime
    latency_ms: float
    status: Status
    error: str | None = None
    response_model: str | None = None
    """The model that answered, as the provider reported it."""
    prompt_version: str | None = None
    request: str | None = None
    """JSON with the `messages`, and every other parameter (system, tools...) under `settings`."""
    messages_hash: str | None = None
    """SHA-256 of the messages, to find calls that had the same prompt."""
    output: str | None = None
    """The content blocks of the response as JSON."""
    stop_reason: str | None = None
    input_tokens: int | None = None
    """Input tokens that were neither read from nor written to the prompt cache."""
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    cost_usd: Decimal | None = None
    """None if the call failed or its price is not known."""
    price_version: str | None = None


Record = RunRecord | SpanRecord | CallRecord


class Store(Protocol):
    """Keeps trace records. Saving a record whose ID exists replaces it.

    Budgetrail saves from one background thread and reads from the caller's threads.
    """

    def save(self, record: Record) -> None: ...

    def get_run(self, run_id: str) -> RunRecord | None: ...

    def list_spans(self, run_id: str) -> list[SpanRecord]:
        """The spans of a run, oldest first."""
        ...

    def list_calls(self, run_id: str) -> list[CallRecord]:
        """The LLM calls of a run, oldest first."""
        ...

    def close(self) -> None: ...


_SCHEMA_VERSION = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS spans (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    parent_id TEXT,
    name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL,
    error TEXT,
    attributes TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS spans_run ON spans (run_id, started_at);
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    span_id TEXT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    started_at TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    response_model TEXT,
    prompt_version TEXT,
    request TEXT,
    messages_hash TEXT,
    output TEXT,
    stop_reason TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_5m_tokens INTEGER,
    cache_write_1h_tokens INTEGER,
    cost_usd TEXT,
    price_version TEXT
);
CREATE INDEX IF NOT EXISTS calls_run ON calls (run_id, started_at);
"""
_TABLES = {RunRecord: "runs", SpanRecord: "spans", CallRecord: "calls"}


class SQLiteStore:
    """Traces in a local SQLite file, which is created on first use."""

    def __init__(self, path: str | Path = DEFAULT_PATH) -> None:
        self.path = Path(path)
        # Reentrant because garbage collection can close a client, and so this store, at any point
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None

    def save(self, record: Record) -> None:
        # vars() and not asdict(), which would deep-copy the span attributes
        row = {name: _to_column(value) for name, value in vars(record).items()}
        sql = (
            f"INSERT OR REPLACE INTO {_TABLES[type(record)]} ({', '.join(row)}) "
            f"VALUES ({', '.join('?' * len(row))})"
        )
        with self._lock, self._connect() as connection:
            connection.execute(sql, tuple(row.values()))

    def get_run(self, run_id: str) -> RunRecord | None:
        rows = self._select("SELECT * FROM runs WHERE id = ?", run_id)
        return RunRecord(**rows[0]) if rows else None

    def list_spans(self, run_id: str) -> list[SpanRecord]:
        rows = self._select("SELECT * FROM spans WHERE run_id = ? ORDER BY started_at", run_id)
        return [SpanRecord(**row) for row in rows]

    def list_calls(self, run_id: str) -> list[CallRecord]:
        rows = self._select("SELECT * FROM calls WHERE run_id = ? ORDER BY started_at", run_id)
        return [CallRecord(**row) for row in rows]

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def _select(self, sql: str, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connect().execute(sql, (run_id,)).fetchall()
        return [{name: _from_column(name, row[name]) for name in tuple(row.keys())} for row in rows]

    def _connect(self) -> sqlite3.Connection:
        if self._connection is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path == DEFAULT_PATH:
                # Traces hold prompts and outputs, so keep them out of the user's repository
                self.path.with_name(".gitignore").write_text("*\n", encoding="utf-8")
            connection = sqlite3.connect(self.path, check_same_thread=False)
            try:
                _prepare(connection)
            except BaseException:
                connection.close()
                raise
            self._connection = connection
        return self._connection


def _prepare(connection: sqlite3.Connection) -> None:
    connection.row_factory = sqlite3.Row
    # Lets another process read while this one writes, without a disk sync on every record
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, _SCHEMA_VERSION):
        raise RuntimeError(f"the trace database has schema {version}, not {_SCHEMA_VERSION}")
    connection.executescript(_SCHEMA)
    connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


def _to_column(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat(timespec="microseconds")
    if isinstance(value, Decimal):
        return f"{value:f}"
    if isinstance(value, Mapping):
        return json.dumps(value, default=repr)
    return value


def _from_column(name: str, value: Any) -> Any:
    if value is None:
        return None
    if name in ("started_at", "ended_at"):
        return datetime.fromisoformat(value)
    if name == "cost_usd":
        return Decimal(value)
    if name == "attributes":
        return json.loads(value)
    return value
