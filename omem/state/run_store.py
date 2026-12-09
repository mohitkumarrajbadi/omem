"""Durable Run / RunEvent storage — OMem v1 history SoT.

Lives alongside StateOS tables (same SQLite file when using SQLiteRunStore).
Does **not** replace StatePayload / checkpoints (live SoT for Mode A resume).

See: yc-w27-materials/OMEM_V1_ENGINEERING_SPEC.md §0A.1, §8
"""

from __future__ import annotations

import copy
import json
import logging
import sqlite3
import threading
from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Tuple

from ..core.utils.retry import retry_with_backoff
from ..ledger.chain import ChainConflictError, compute_event_hash
from ..ledger.jcs import canonicalize
from ..types import Run, RunEvent

logger = logging.getLogger(__name__)

_RUNS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id              TEXT    PRIMARY KEY,
    session_id          TEXT    NOT NULL,
    namespace           TEXT    NOT NULL DEFAULT 'default',
    agent_id            TEXT,
    status              TEXT    NOT NULL DEFAULT 'running',
    parent_run_id       TEXT,
    fork_checkpoint_id  TEXT,
    fork_seq            INTEGER,
    label               TEXT,
    goal                TEXT,
    lease_owner         TEXT,
    lease_until         REAL,
    heartbeat_ms        INTEGER NOT NULL DEFAULT 30000,
    needs_reconcile     INTEGER NOT NULL DEFAULT 0,
    last_checkpoint_id  TEXT,
    last_event_seq      INTEGER NOT NULL DEFAULT 0,
    created_at          REAL    NOT NULL,
    updated_at          REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id, created_at);

CREATE TABLE IF NOT EXISTS run_events (
    event_id         TEXT    PRIMARY KEY,
    run_id           TEXT    NOT NULL,
    sequence         INTEGER NOT NULL,
    type             TEXT    NOT NULL,
    actor            TEXT    NOT NULL DEFAULT 'agent',
    timestamp        REAL    NOT NULL,
    causation_id     TEXT,
    correlation_id   TEXT,
    idempotency_key  TEXT,
    payload_json     TEXT    NOT NULL,
    payload_ref      TEXT,
    schema_version   INTEGER NOT NULL DEFAULT 1,
    UNIQUE(run_id, sequence)
);
CREATE INDEX IF NOT EXISTS idx_run_events_run ON run_events(run_id, sequence);
CREATE UNIQUE INDEX IF NOT EXISTS idx_run_events_idem
    ON run_events(run_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS ledger_meta (
    run_id        TEXT PRIMARY KEY,
    org_id        TEXT NOT NULL,
    namespace     TEXT NOT NULL,
    genesis_hash  TEXT NOT NULL,
    start_hash    TEXT NOT NULL,
    v1_count      INTEGER NOT NULL DEFAULT 0,
    created_ts    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS run_heads (
    run_id      TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    event_hash  TEXT NOT NULL,
    key_id      TEXT,
    signature   TEXT,
    ts          REAL NOT NULL,
    PRIMARY KEY (run_id, seq)
);
"""

# Additive, nullable columns on run_events (ledger, schema_version >= 2).
# Older readers use SELECT * + dict.get and ignore them.
_LEDGER_COLUMNS = (
    ("payload_hash", "TEXT"),
    ("prev_hash", "TEXT"),
    ("event_hash", "TEXT"),
    ("signer_id", "TEXT"),
    ("key_id", "TEXT"),
    ("signature", "TEXT"),
    ("event_class", "TEXT"),
)


def _check_chain(event: RunEvent, last_seq: int, last_hash, meta) -> None:
    """Raise ChainConflictError unless *event* extends the current chain head."""
    if meta is None:
        raise ChainConflictError("no ledger meta for run %s" % event.run_id)
    if event.sequence != last_seq + 1:
        raise ChainConflictError(
            "sequence %d does not extend head %d" % (event.sequence, last_seq)
        )
    expected = last_hash if last_hash else meta["start_hash"]
    if event.prev_hash != expected:
        raise ChainConflictError("prev_hash does not match chain head")
    if not event.event_hash or event.event_hash != compute_event_hash(event):
        raise ChainConflictError("event_hash does not match event content")


class RunStore(ABC):
    """Abstract persistence for runs and append-only run_events."""

    @abstractmethod
    def save_run(self, run: Run) -> None:
        ...

    @abstractmethod
    def get_run(self, run_id: str) -> Optional[Run]:
        ...

    @abstractmethod
    def list_runs(self, session_id: str, namespace: Optional[str] = None) -> List[Run]:
        ...

    @abstractmethod
    def append_event(self, event: RunEvent) -> RunEvent:
        """Insert event. On idempotency hit, return the existing event.

        Raises IdempotencyConflictError if key reused with different payload.
        """

    @abstractmethod
    def get_event_by_idempotency(
        self, run_id: str, idempotency_key: str
    ) -> Optional[RunEvent]:
        ...

    @abstractmethod
    def list_events(
        self,
        run_id: str,
        *,
        from_seq: Optional[int] = None,
        to_seq: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[RunEvent]:
        ...

    @abstractmethod
    def next_sequence(self, run_id: str) -> int:
        """Return the next sequence number (max+1, or 1 if empty)."""

    # -- ledger support (format v2). Defaults make third-party stores opt in. --

    def get_chain_head(self, run_id: str) -> Optional[Tuple[int, Optional[str]]]:
        """(last sequence, last event_hash or None for a v1 event); None if empty."""
        evs = self.list_events(run_id)
        if not evs:
            return None
        return evs[-1].sequence, evs[-1].event_hash

    def get_ledger_meta(self, run_id: str) -> Optional[Dict]:
        raise NotImplementedError

    def init_ledger_meta(self, run_id: str, meta: Dict) -> Dict:
        """Insert meta if absent; return the stored (first-writer-wins) meta."""
        raise NotImplementedError

    def save_head(self, run_id: str, head: Dict) -> None:
        raise NotImplementedError

    def list_heads(self, run_id: str) -> List[Dict]:
        raise NotImplementedError


class InMemoryRunStore(RunStore):
    """Thread-safe in-memory run store (tests / ephemeral)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._runs: Dict[str, Run] = {}
        self._events: Dict[str, List[RunEvent]] = {}  # run_id → ordered
        self._idem: Dict[Tuple[str, str], str] = {}  # (run_id, key) → event_id
        self._meta: Dict[str, Dict] = {}
        self._heads: Dict[str, Dict[int, Dict]] = {}

    def save_run(self, run: Run) -> None:
        with self._lock:
            self._runs[run.run_id] = copy.deepcopy(run)

    def get_run(self, run_id: str) -> Optional[Run]:
        with self._lock:
            r = self._runs.get(run_id)
            return copy.deepcopy(r) if r else None

    def list_runs(self, session_id: str, namespace: Optional[str] = None) -> List[Run]:
        with self._lock:
            out = []
            for r in self._runs.values():
                if r.session_id != session_id:
                    continue
                if namespace is not None and r.namespace != namespace:
                    continue
                out.append(copy.deepcopy(r))
            out.sort(key=lambda x: x.created_at)
            return out

    def next_sequence(self, run_id: str) -> int:
        with self._lock:
            evs = self._events.get(run_id, [])
            if not evs:
                return 1
            return max(e.sequence for e in evs) + 1

    def get_event_by_idempotency(
        self, run_id: str, idempotency_key: str
    ) -> Optional[RunEvent]:
        with self._lock:
            eid = self._idem.get((run_id, idempotency_key))
            if not eid:
                return None
            for e in self._events.get(run_id, []):
                if e.event_id == eid:
                    return copy.deepcopy(e)
            return None

    def append_event(self, event: RunEvent) -> RunEvent:
        from .exceptions import IdempotencyConflictError

        with self._lock:
            if event.idempotency_key:
                eid = self._idem.get((event.run_id, event.idempotency_key))
                if eid:
                    for e in self._events.get(event.run_id, []):
                        if e.event_id == eid:
                            if e.type != event.type or e.payload != event.payload:
                                raise IdempotencyConflictError(
                                    event.run_id, event.idempotency_key
                                )
                            return copy.deepcopy(e)

            self._events.setdefault(event.run_id, [])
            evs = self._events[event.run_id]
            if event.schema_version >= 2:
                last = evs[-1] if evs else None  # kept sorted by sequence
                _check_chain(
                    event,
                    last.sequence if last else 0,
                    last.event_hash if last else None,
                    self._meta.get(event.run_id),
                )
            elif any(e.schema_version >= 2 for e in evs):
                raise ChainConflictError("v1 event after chained events (downgrade)")
            for e in evs:
                if e.sequence == event.sequence:
                    raise ValueError(
                        f"Duplicate sequence {event.sequence} on run {event.run_id}"
                    )
            stored = copy.deepcopy(event)
            self._events[event.run_id].append(stored)
            self._events[event.run_id].sort(key=lambda x: x.sequence)
            if event.idempotency_key:
                self._idem[(event.run_id, event.idempotency_key)] = event.event_id
            return copy.deepcopy(stored)

    def list_events(
        self,
        run_id: str,
        *,
        from_seq: Optional[int] = None,
        to_seq: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[RunEvent]:
        with self._lock:
            evs = list(self._events.get(run_id, []))
            if from_seq is not None:
                evs = [e for e in evs if e.sequence >= from_seq]
            if to_seq is not None:
                evs = [e for e in evs if e.sequence <= to_seq]
            if limit is not None:
                evs = evs[:limit]
            return [copy.deepcopy(e) for e in evs]


    def get_ledger_meta(self, run_id: str) -> Optional[Dict]:
        with self._lock:
            m = self._meta.get(run_id)
            return dict(m) if m else None

    def init_ledger_meta(self, run_id: str, meta: Dict) -> Dict:
        with self._lock:
            self._meta.setdefault(run_id, dict(meta))
            return dict(self._meta[run_id])

    def save_head(self, run_id: str, head: Dict) -> None:
        with self._lock:
            self._heads.setdefault(run_id, {})[int(head["seq"])] = dict(head)

    def list_heads(self, run_id: str) -> List[Dict]:
        with self._lock:
            return [dict(v) for _, v in sorted(self._heads.get(run_id, {}).items())]


class SQLiteRunStore(RunStore):
    """File-backed run store (same DB as StateOS when paths match)."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            self._conn.executescript(_RUNS_SCHEMA_SQL)
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(run_events)")}
            for col, typ in _LEDGER_COLUMNS:
                if col not in have:
                    self._conn.execute(
                        "ALTER TABLE run_events ADD COLUMN %s %s" % (col, typ)
                    )
            self._conn.commit()

    def _exec(self, sql: str, params: tuple = (), operation: str = "sql") -> sqlite3.Cursor:
        def _do():
            with self._lock:
                cur = self._conn.execute(sql, params)
                self._conn.commit()
                return cur

        return retry_with_backoff(
            _do,
            retryable_exceptions=(sqlite3.OperationalError,),
            operation_name=f"run_store.{operation}",
        )

    def _query(self, sql: str, params: tuple = ()) -> list:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def save_run(self, run: Run) -> None:
        self._exec(
            """INSERT INTO runs (
                   run_id, session_id, namespace, agent_id, status,
                   parent_run_id, fork_checkpoint_id, fork_seq, label, goal,
                   lease_owner, lease_until, heartbeat_ms, needs_reconcile,
                   last_checkpoint_id, last_event_seq, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(run_id) DO UPDATE SET
                   session_id = excluded.session_id,
                   namespace = excluded.namespace,
                   agent_id = excluded.agent_id,
                   status = excluded.status,
                   parent_run_id = excluded.parent_run_id,
                   fork_checkpoint_id = excluded.fork_checkpoint_id,
                   fork_seq = excluded.fork_seq,
                   label = excluded.label,
                   goal = excluded.goal,
                   lease_owner = excluded.lease_owner,
                   lease_until = excluded.lease_until,
                   heartbeat_ms = excluded.heartbeat_ms,
                   needs_reconcile = excluded.needs_reconcile,
                   last_checkpoint_id = excluded.last_checkpoint_id,
                   last_event_seq = excluded.last_event_seq,
                   updated_at = excluded.updated_at
            """,
            (
                run.run_id,
                run.session_id,
                run.namespace,
                run.agent_id,
                run.status,
                run.parent_run_id,
                run.fork_checkpoint_id,
                run.fork_seq,
                run.label,
                run.goal,
                run.lease_owner,
                run.lease_until,
                run.heartbeat_ms,
                1 if run.needs_reconcile else 0,
                run.last_checkpoint_id,
                run.last_event_seq,
                run.created_at,
                run.updated_at,
            ),
            "save_run",
        )

    def get_run(self, run_id: str) -> Optional[Run]:
        rows = self._query("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        if not rows:
            return None
        return self._row_to_run(rows[0])

    def list_runs(self, session_id: str, namespace: Optional[str] = None) -> List[Run]:
        if namespace is None:
            rows = self._query(
                "SELECT * FROM runs WHERE session_id = ? ORDER BY created_at ASC",
                (session_id,),
            )
        else:
            rows = self._query(
                "SELECT * FROM runs WHERE session_id = ? AND namespace = ? "
                "ORDER BY created_at ASC",
                (session_id, namespace),
            )
        return [self._row_to_run(r) for r in rows]

    def _row_to_run(self, row: sqlite3.Row) -> Run:
        d = dict(row)
        return Run(
            run_id=d["run_id"],
            session_id=d["session_id"],
            namespace=d.get("namespace") or "default",
            agent_id=d.get("agent_id"),
            status=d.get("status") or "running",
            parent_run_id=d.get("parent_run_id"),
            fork_checkpoint_id=d.get("fork_checkpoint_id"),
            fork_seq=d.get("fork_seq"),
            label=d.get("label"),
            goal=d.get("goal"),
            lease_owner=d.get("lease_owner"),
            lease_until=d.get("lease_until"),
            heartbeat_ms=int(d.get("heartbeat_ms") or 30000),
            needs_reconcile=bool(d.get("needs_reconcile")),
            last_checkpoint_id=d.get("last_checkpoint_id"),
            last_event_seq=int(d.get("last_event_seq") or 0),
            created_at=float(d["created_at"]),
            updated_at=float(d["updated_at"]),
        )

    def next_sequence(self, run_id: str) -> int:
        rows = self._query(
            "SELECT COALESCE(MAX(sequence), 0) FROM run_events WHERE run_id = ?",
            (run_id,),
        )
        return int(rows[0][0]) + 1

    def get_event_by_idempotency(
        self, run_id: str, idempotency_key: str
    ) -> Optional[RunEvent]:
        rows = self._query(
            "SELECT * FROM run_events WHERE run_id = ? AND idempotency_key = ?",
            (run_id, idempotency_key),
        )
        if not rows:
            return None
        return self._row_to_event(rows[0])

    _INSERT_SQL = """INSERT INTO run_events (
                       event_id, run_id, sequence, type, actor, timestamp,
                       causation_id, correlation_id, idempotency_key,
                       payload_json, payload_ref, schema_version,
                       payload_hash, prev_hash, event_hash, signer_id, key_id, signature, event_class
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

    @staticmethod
    def _insert_params(event: RunEvent) -> tuple:
        if event.schema_version >= 2:
            payload_json = canonicalize(event.payload)  # byte-identical to what is hashed
        else:
            payload_json = json.dumps(event.payload, default=str)
        return (
            event.event_id,
            event.run_id,
            event.sequence,
            event.type,
            event.actor,
            event.timestamp,
            event.causation_id,
            event.correlation_id,
            event.idempotency_key,
            payload_json,
            event.payload_ref,
            event.schema_version,
            event.payload_hash,
            event.prev_hash,
            event.event_hash,
            event.signer_id,
            event.key_id,
            event.signature,
            event.event_class,
        )

    def _idem_hit(self, event: RunEvent, existing: RunEvent) -> RunEvent:
        from .exceptions import IdempotencyConflictError

        if existing.type != event.type or existing.payload != event.payload:
            raise IdempotencyConflictError(event.run_id, event.idempotency_key)
        return existing

    def _append_chained(self, event: RunEvent) -> RunEvent:
        """Atomic: idempotency lookup, head read, chain check and insert in one
        BEGIN IMMEDIATE transaction, so concurrent writers cannot fork a chain."""

        def _do() -> RunEvent:
            with self._lock:
                conn = self._conn
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if event.idempotency_key:
                        row = conn.execute(
                            "SELECT * FROM run_events WHERE run_id = ? AND idempotency_key = ?",
                            (event.run_id, event.idempotency_key),
                        ).fetchone()
                        if row is not None:
                            conn.rollback()
                            return self._idem_hit(event, self._row_to_event(row))
                    last = conn.execute(
                        "SELECT sequence, event_hash FROM run_events WHERE run_id = ? "
                        "ORDER BY sequence DESC LIMIT 1",
                        (event.run_id,),
                    ).fetchone()
                    meta = conn.execute(
                        "SELECT start_hash FROM ledger_meta WHERE run_id = ?",
                        (event.run_id,),
                    ).fetchone()
                    _check_chain(
                        event,
                        int(last[0]) if last else 0,
                        last[1] if last else None,
                        {"start_hash": meta[0]} if meta else None,
                    )
                    conn.execute(self._INSERT_SQL, self._insert_params(event))
                    conn.commit()
                    return event
                except BaseException:
                    if conn.in_transaction:
                        conn.rollback()
                    raise

        return retry_with_backoff(
            _do,
            retryable_exceptions=(sqlite3.OperationalError,),
            operation_name="run_store.append_chained",
        )

    def append_event(self, event: RunEvent) -> RunEvent:
        if event.schema_version >= 2:
            return self._append_chained(event)

        if event.idempotency_key:
            existing = self.get_event_by_idempotency(event.run_id, event.idempotency_key)
            if existing is not None:
                return self._idem_hit(event, existing)
        if self._query(
            "SELECT 1 FROM run_events WHERE run_id = ? AND schema_version >= 2 LIMIT 1",
            (event.run_id,),
        ):
            raise ChainConflictError("v1 event after chained events (downgrade)")
        try:
            self._exec(self._INSERT_SQL, self._insert_params(event), "append_event")
        except sqlite3.IntegrityError:
            # Race on idempotency unique index
            if event.idempotency_key:
                existing = self.get_event_by_idempotency(
                    event.run_id, event.idempotency_key
                )
                if existing is not None:
                    return self._idem_hit(event, existing)
            raise
        return event

    def get_chain_head(self, run_id: str) -> Optional[Tuple[int, Optional[str]]]:
        rows = self._query(
            "SELECT sequence, event_hash FROM run_events WHERE run_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (run_id,),
        )
        return (int(rows[0][0]), rows[0][1]) if rows else None

    def get_ledger_meta(self, run_id: str) -> Optional[Dict]:
        rows = self._query("SELECT * FROM ledger_meta WHERE run_id = ?", (run_id,))
        return dict(rows[0]) if rows else None

    def init_ledger_meta(self, run_id: str, meta: Dict) -> Dict:
        self._exec(
            "INSERT OR IGNORE INTO ledger_meta (run_id, org_id, namespace, genesis_hash, "
            "start_hash, v1_count, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                meta["org_id"],
                meta["namespace"],
                meta["genesis_hash"],
                meta["start_hash"],
                int(meta.get("v1_count", 0)),
                float(meta["created_ts"]),
            ),
            "init_ledger_meta",
        )
        return self.get_ledger_meta(run_id)  # type: ignore[return-value]

    def save_head(self, run_id: str, head: Dict) -> None:
        self._exec(
            "INSERT OR REPLACE INTO run_heads (run_id, seq, event_hash, key_id, signature, ts) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                run_id,
                int(head["seq"]),
                head["event_hash"],
                head.get("key_id"),
                head.get("signature"),
                float(head["ts"]),
            ),
            "save_head",
        )

    def list_heads(self, run_id: str) -> List[Dict]:
        rows = self._query(
            "SELECT * FROM run_heads WHERE run_id = ? ORDER BY seq ASC", (run_id,)
        )
        return [dict(r) for r in rows]

    def list_events(
        self,
        run_id: str,
        *,
        from_seq: Optional[int] = None,
        to_seq: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[RunEvent]:
        sql = "SELECT * FROM run_events WHERE run_id = ?"
        params: list = [run_id]
        if from_seq is not None:
            sql += " AND sequence >= ?"
            params.append(from_seq)
        if to_seq is not None:
            sql += " AND sequence <= ?"
            params.append(to_seq)
        sql += " ORDER BY sequence ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._query(sql, tuple(params))
        return [self._row_to_event(r) for r in rows]

    def _row_to_event(self, row: sqlite3.Row) -> RunEvent:
        d = dict(row)
        return RunEvent(
            event_id=d["event_id"],
            run_id=d["run_id"],
            sequence=int(d["sequence"]),
            type=d["type"],
            actor=d.get("actor") or "agent",
            timestamp=float(d["timestamp"]),
            causation_id=d.get("causation_id"),
            correlation_id=d.get("correlation_id"),
            idempotency_key=d.get("idempotency_key"),
            payload=json.loads(d["payload_json"] or "{}"),
            payload_ref=d.get("payload_ref"),
            schema_version=int(d.get("schema_version") or 1),
            payload_hash=d.get("payload_hash"),
            prev_hash=d.get("prev_hash"),
            event_hash=d.get("event_hash"),
            signer_id=d.get("signer_id"),
            key_id=d.get("key_id"),
            signature=d.get("signature"),
            event_class=d.get("event_class"),
        )

    def close(self) -> None:
        self._conn.close()
