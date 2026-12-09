"""Async audit trail stored in a separate audit.db (WAL mode)."""

import hashlib
import hmac
import json
import logging
import os
import queue
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

def _tenant_org(namespace: str) -> str:
    try:
        from ..backends.pg_session import resolve_pg_session

        return resolve_pg_session(fallback_namespace=namespace or "default").org_id or ""
    except Exception:
        # A silent fallback to "" would change tags (different tenant subkey) without a trace.
        logger.warning("could not resolve org for audit query tag; using empty org", exc_info=True)
        return ""


def query_audit_fields(query: str, namespace: str = "") -> Dict[str, Any]:
    """Audit-safe description of a recall query. NEVER includes the query text.

    Always ``query_len``. With ``OMEM_TENANT_HMAC_KEY`` (hex, >= 16 bytes) also
    ``query_hmac``: HMAC-SHA256 under a per-tenant subkey (org + namespace), so tags
    are not comparable across tenants and are not an unkeyed content fingerprint.
    """
    out: Dict[str, Any] = {"query_len": len(query or "")}
    raw = os.environ.get("OMEM_TENANT_HMAC_KEY", "").strip()
    if not raw:
        return out
    try:
        key = bytes.fromhex(raw)
        if len(key) < 16:
            raise ValueError("too short")
    except ValueError:
        logger.warning("OMEM_TENANT_HMAC_KEY is not valid hex of >= 16 bytes; recall tag omitted")
        return out
    sub = hmac.new(
        key, b"omem.audit.query\0" + _tenant_org(namespace).encode() + b"\0" + (namespace or "").encode(),
        hashlib.sha256,
    ).digest()
    out["query_hmac"] = hmac.new(sub, (query or "").encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return out


class AuditLogger:
    """Non-blocking audit trail that persists operations to a separate SQLite DB.

    All ``log()`` calls are non-blocking — they enqueue to an in-memory queue
    and a background thread flushes to ``~/.omem/audit.db``.
    """

    def __init__(self, db_path: Optional[str] = None) -> None:
        if db_path is None:
            db_path = os.path.expanduser("~/.omem/audit.db")
        # :memory: (and bare filenames) have no parent dir to create.
        if db_path != ":memory:":
            parent = os.path.dirname(db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._db_path = db_path
        if db_path == ":memory:":
            # Bare :memory: is per-connection. Share so worker + queries see one DB.
            self._db_uri = f"file:omem_audit_{uuid.uuid4().hex}?mode=memory&cache=shared"
        else:
            self._db_uri = None
        self._queue: queue.Queue = queue.Queue()
        self._running = True
        # Initialise the DB on the main thread *before* the worker starts so
        # there is no race between _init_db and _worker both trying to acquire
        # an exclusive lock for PRAGMA journal_mode=WAL.
        self._keep_alive: Optional[sqlite3.Connection] = None
        if self._db_uri:
            # Shared in-memory DBs vanish when the last connection closes.
            self._keep_alive = self._connect()
        self._init_db()
        self._thread = threading.Thread(
            target=self._worker, daemon=True, name="omem-audit"
        )
        self._thread.start()

    def _connect(self) -> sqlite3.Connection:
        if self._db_uri:
            return sqlite3.connect(
                self._db_uri, uri=True, timeout=30, check_same_thread=False
            )
        return sqlite3.connect(self._db_path, timeout=30, check_same_thread=False)

    def _init_db(self) -> None:
        conn = self._connect()
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id          TEXT PRIMARY KEY,
                ts          REAL NOT NULL,
                operation   TEXT NOT NULL,
                memory_id   TEXT DEFAULT '',
                namespace   TEXT DEFAULT '',
                trace_id    TEXT DEFAULT '',
                source      TEXT DEFAULT '',
                extra       TEXT DEFAULT '{}'
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_op ON audit_log(operation)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_ns ON audit_log(namespace)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts)")
        conn.commit()
        conn.close()

    def log(
        self,
        operation: str,
        memory_id: str = "",
        namespace: str = "",
        trace_id: str = "",
        source: str = "",
        **extra,
    ) -> None:
        """Enqueue an audit entry (non-blocking)."""
        entry = {
            "id": str(uuid.uuid4()),
            "ts": time.time(),
            "operation": operation,
            "memory_id": memory_id,
            "namespace": namespace,
            "trace_id": trace_id,
            "source": source,
            "extra": json.dumps(extra, default=str),
        }
        self._queue.put(entry)

    def _worker(self) -> None:
        conn = self._connect()
        # WAL mode was already set by _init_db(); no need to set it again here.
        while self._running:
            batch = []
            try:
                entry = self._queue.get(timeout=1.0)
                batch.append(entry)
                # Drain remaining queued items
                while not self._queue.empty():
                    try:
                        batch.append(self._queue.get_nowait())
                    except queue.Empty:
                        break
            except queue.Empty:
                continue

            if batch:
                try:
                    conn.executemany(
                        """INSERT OR IGNORE INTO audit_log
                           (id, ts, operation, memory_id, namespace, trace_id, source, extra)
                           VALUES (:id, :ts, :operation, :memory_id, :namespace,
                                   :trace_id, :source, :extra)""",
                        batch,
                    )
                    conn.commit()
                except Exception as exc:
                    logger.error("Audit flush error: %s", exc)
                finally:
                    for _ in batch:
                        self._queue.task_done()

        # Final flush on shutdown
        remaining = []
        while not self._queue.empty():
            try:
                remaining.append(self._queue.get_nowait())
            except queue.Empty:
                break
        if remaining:
            try:
                conn.executemany(
                    """INSERT OR IGNORE INTO audit_log
                       (id, ts, operation, memory_id, namespace, trace_id, source, extra)
                       VALUES (:id, :ts, :operation, :memory_id, :namespace,
                               :trace_id, :source, :extra)""",
                    remaining,
                )
                conn.commit()
            except Exception as exc:
                logger.error("Audit final flush error: %s", exc)
            finally:
                for _ in remaining:
                    self._queue.task_done()
        conn.close()

    def get_audit_log(
        self,
        limit: int = 100,
        operation: Optional[str] = None,
        namespace: Optional[str] = None,
        memory_id: Optional[str] = None,
        since_ts: Optional[float] = None,
    ) -> List[Dict]:
        """Query the audit log with optional filters."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        try:
            conditions = []
            params: list = []
            if operation:
                conditions.append("operation = ?")
                params.append(operation)
            if namespace:
                conditions.append("namespace = ?")
                params.append(namespace)
            if memory_id:
                conditions.append("memory_id = ?")
                params.append(memory_id)
            if since_ts is not None:
                conditions.append("ts >= ?")
                params.append(since_ts)

            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            params.append(limit)
            rows = conn.execute(
                f"SELECT * FROM audit_log {where} ORDER BY ts DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def flush(self) -> None:
        """Block until all enqueued audit entries have been written to disk."""
        self._queue.join()

    def stop(self) -> None:
        """Graceful shutdown — waits for queue to drain."""
        self._running = False
        if self._thread.is_alive():
            self._thread.join(timeout=5.0)
