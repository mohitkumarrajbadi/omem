"""Namespace clear / delete_scope / delete must persist to the backend, not only to memory.

Probe design (validated by the preconditions in `_seed`): write -> flush the write buffer ->
confirm rows exist in the SQLite file with raw SQL -> erase -> flush -> assert on the raw
SQLite rows AND on a brand-new OMem instance.
"""

import sqlite3

import pytest

from omem.api import OMem
from omem.governance.layer import GovernanceOS

DROP_TEXT = "drop-me: the quarterly incident report for the payments team"
KEEP_TEXT = "keep-me: onboarding notes for the new infrastructure engineers"


def _raw(db, sql, params=()):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, params).fetchall()
    finally:
        c.close()


def _count(db, ns, active_only=False):
    q = "SELECT COUNT(*) FROM memories WHERE namespace=?" + (" AND active=1" if active_only else "")
    return _raw(db, q, (ns,))[0][0]


def _open(db):
    return OMem(backend="sqlite", db_path=db, embedding_provider="local")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OMEM_DISABLE_WRITE_BUFFER_WAL", "1")
    return str(tmp_path / "brain.db")


def _seed(db, drop_ns="drop", keep_ns="keep"):
    a = _open(db)
    drop_id = a.add(DROP_TEXT, namespace=drop_ns, importance=0.9)
    a.add(KEEP_TEXT, namespace=keep_ns, importance=0.9)
    a.brain.write_buffer.flush()
    # probe validity: both rows really are in the SQLite file before we erase anything
    assert _count(db, drop_ns) == 1 and _count(db, keep_ns) == 1, "probe invalid: rows not persisted"
    fresh = _open(db)
    assert fresh.namespace_stats(keep_ns)["total"] == 1, "probe invalid: fresh instance cannot see data"
    return a, getattr(drop_id, "id", drop_id)


def _assert_gone(db, drop_ns="drop", keep_ns="keep"):
    assert _count(db, drop_ns) == 0, "rows still in the backend"
    assert _count(db, keep_ns) == 1, "collateral damage"
    b = _open(db)
    assert b.namespace_stats(drop_ns)["total"] == 0
    assert b.namespace_stats(keep_ns)["total"] == 1


def test_clear_namespace_is_durable(env):
    a, _ = _seed(env)
    a.clear(namespace="drop")
    a.brain.write_buffer.flush()
    _assert_gone(env)


def test_clear_namespace_does_not_resurrect_buffered_writes(env):
    a, _ = _seed(env)
    a.add("buffered: another drop-namespace memory about the payments outage", namespace="drop", importance=0.9)
    a.clear(namespace="drop")  # no flush before clear: a pending write must not come back
    a.brain.write_buffer.flush()
    _assert_gone(env)


def test_clear_all_still_works(env):
    a, _ = _seed(env)
    a.clear()
    a.brain.write_buffer.flush()
    assert _raw(env, "SELECT COUNT(*) FROM memories")[0][0] == 0


@pytest.mark.parametrize("scope", ["namespace", "memory_id", "user", "org"])
def test_delete_scope_is_durable(env, scope):
    ns = {"namespace": "drop", "memory_id": "drop", "user": "personal/u1", "org": "org/acme/team"}[scope]
    a, mid = _seed(env, drop_ns=ns)
    gov = GovernanceOS(omem=a, audit_db_path=env + ".audit")
    ident = {"namespace": ns, "memory_id": mid, "user": "u1", "org": "acme"}[scope]
    report = gov.delete_scope(scope, ident, cascade=False)
    assert report.deleted_memories == 1 and not report.errors, report
    a.brain.write_buffer.flush()
    _assert_gone(env, drop_ns=ns)


def test_plain_delete_persists_inactive_state(env):
    a, mid = _seed(env)
    assert a.delete(mid) is True
    a.brain.write_buffer.flush()
    # soft delete: the row may remain, but must not come back active after a reload
    assert _count(env, "drop", active_only=True) == 0
    b = _open(env)
    assert all(m.id != mid for m in b.all(namespace="drop"))


@pytest.mark.parametrize("how", ["clear", "erase"])
def test_erased_content_is_not_recallable_in_same_instance(env, how):
    a, mid = _seed(env)
    if how == "clear":
        a.clear(namespace="drop")
    else:
        assert a.erase(mid) is True
    hits = a.recall("quarterly incident report payments team", top_k=10)
    assert all("drop-me" not in m.content for m in hits)
    assert a.erase("mem_does_not_exist") is False
