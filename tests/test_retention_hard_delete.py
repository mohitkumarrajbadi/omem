"""Retention eviction must hard-delete (like erase) and must evaluate age correctly."""
import sqlite3
import time

import pytest

from omem.api import OMem
from omem.governance.layer import GovernanceOS, RetentionPolicy

T_OLD = "old note: the 2019 vendor contract renewal terms for the facilities team"
T_NEW = "new note: the current sprint planning agenda for the platform team"
T_C1 = "count note one: logistics checklist for the offsite in lisbon this spring"
T_C2 = "count note two: budget approval thresholds for the marketing department"


def _count(db, ns):
    c = sqlite3.connect(db)
    try:
        return c.execute("SELECT COUNT(*) FROM memories WHERE namespace=?", (ns,)).fetchone()[0]
    finally:
        c.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OMEM_DISABLE_WRITE_BUFFER_WAL", "1")
    db = str(tmp_path / "b.db")
    m = OMem(backend="sqlite", db_path=db, embedding_provider="local")
    return m, db, GovernanceOS(omem=m, audit_db_path=db + ".audit")


def _backdate(m, mid, days):
    mem = m.get(mid)
    mem.timestamp = time.time() - days * 86400
    m.brain.kv.set(mid, mem)
    m.brain.write_buffer.enqueue(mem)


def test_age_policy_keeps_recent_memories(env):
    m, db, gov = env
    m.add(T_NEW, namespace="ret", importance=0.9)
    m.brain.write_buffer.flush()
    gov.set_policy(RetentionPolicy(namespace_pattern="ret", max_age_days=30))
    rep = gov.enforce_retention()
    m.brain.write_buffer.flush()
    assert rep.memories_evicted == 0 and not rep.errors, rep
    assert _count(db, "ret") == 1


def test_age_policy_hard_deletes_old_memories_only(env):
    m, db, gov = env
    old = m.add(T_OLD, namespace="ret", importance=0.9)
    m.add(T_NEW, namespace="ret", importance=0.9)
    _backdate(m, old, 400)
    m.brain.write_buffer.flush()
    assert _count(db, "ret") == 2
    gov.set_policy(RetentionPolicy(namespace_pattern="ret", max_age_days=30))
    rep = gov.enforce_retention()
    m.brain.write_buffer.flush()
    assert rep.memories_evicted == 1 and not rep.errors, rep
    assert _count(db, "ret") == 1, "evicted row must be physically deleted, not soft-deleted"
    fresh = OMem(backend="sqlite", db_path=db, embedding_provider="local")
    assert [x.content for x in fresh.all(namespace="ret")] == [T_NEW]


def test_count_policy_hard_deletes_excess(env):
    m, db, gov = env
    m.add(T_C1, namespace="cnt", importance=0.9)
    m.add(T_C2, namespace="cnt", importance=0.3)
    m.brain.write_buffer.flush()
    gov.set_policy(RetentionPolicy(namespace_pattern="cnt", max_count=1))
    rep = gov.enforce_retention()
    m.brain.write_buffer.flush()
    assert rep.memories_evicted == 1 and not rep.errors, rep
    assert _count(db, "cnt") == 1
