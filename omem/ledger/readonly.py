"""Strictly read-only access to a run database for verification.

Opens SQLite ``mode=ro`` (or ``immutable=1`` when there is no WAL) plus
``PRAGMA query_only``; never creates, migrates, or writes the database file.
With a live WAL, SQLite may maintain the ``-shm`` index file; the main DB file
and the ``-wal`` are not modified.  Tolerates pre-ledger databases (missing columns / tables).
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Dict, Optional
from urllib.parse import quote

from ..types import RunEvent


def _table_cols(conn: sqlite3.Connection, table: str) -> Optional[set]:
    rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    return {r[1] for r in rows} or None


def load_run_readonly(db_path: str, run_id: str) -> Dict[str, Any]:
    if not os.path.exists(db_path):
        raise FileNotFoundError(db_path)
    ap = os.path.abspath(db_path)
    # A WAL-mode DB opened mode=ro with no -wal file makes SQLite create empty -wal/-shm
    # side files. If there is no WAL to read, open immutable so NOTHING is created.
    # If a -wal exists (live/uncheckpointed writer), mode=ro reads it without touching the main file.
    if os.path.exists(ap + "-wal"):
        uri = "file:%s?mode=ro" % quote(ap)
    else:
        uri = "file:%s?immutable=1" % quote(ap)
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = 1")
        conn.row_factory = sqlite3.Row
        out: Dict[str, Any] = {"run_found": False, "namespace": None, "events": [], "meta": None, "heads": []}
        if _table_cols(conn, "runs"):
            r = conn.execute("SELECT namespace FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if r is not None:
                out["run_found"] = True
                out["namespace"] = r["namespace"]
        if _table_cols(conn, "run_events"):
            for row in conn.execute(
                "SELECT * FROM run_events WHERE run_id = ? ORDER BY sequence ASC", (run_id,)
            ):
                d = dict(row)
                out["events"].append(
                    RunEvent(
                        event_id=d["event_id"], run_id=d["run_id"], sequence=int(d["sequence"]),
                        type=d["type"], actor=d.get("actor") or "agent", timestamp=float(d["timestamp"]),
                        causation_id=d.get("causation_id"), correlation_id=d.get("correlation_id"),
                        idempotency_key=d.get("idempotency_key"),
                        payload=json.loads(d["payload_json"] or "{}"), payload_ref=d.get("payload_ref"),
                        schema_version=int(d.get("schema_version") or 1),
                        payload_hash=d.get("payload_hash"), prev_hash=d.get("prev_hash"),
                        event_hash=d.get("event_hash"), signer_id=d.get("signer_id"),
                        key_id=d.get("key_id"), signature=d.get("signature"),
                        event_class=d.get("event_class"),
                    )
                )
        if _table_cols(conn, "ledger_meta"):
            m = conn.execute("SELECT * FROM ledger_meta WHERE run_id = ?", (run_id,)).fetchone()
            out["meta"] = dict(m) if m else None
        if _table_cols(conn, "run_heads"):
            out["heads"] = [
                dict(h)
                for h in conn.execute("SELECT * FROM run_heads WHERE run_id = ? ORDER BY seq ASC", (run_id,))
            ]
        return out
    finally:
        conn.close()
