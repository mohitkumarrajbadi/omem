"""Step A: id hits compare full content + namespace; dedup is namespace-scoped. No silent data loss."""
import pytest

from omem.api import OMem

A = "Employee 4471 salary is 182000 dollars per year, approved by finance"
C = "Completely different content about the quarterly infrastructure budget review"


@pytest.fixture
def mem(tmp_path, monkeypatch):
    monkeypatch.setenv("OMEM_DISABLE_WRITE_BUFFER_WAL", "1")
    monkeypatch.setenv("OMEM_AUDIT_DB_PATH", str(tmp_path / "a.db"))
    return OMem(backend="sqlite", db_path=str(tmp_path / "b.db"), embedding_provider="local")


def _contents(m, ns):
    return sorted(x.content for x in m.all(namespace=ns))


def test_same_content_same_namespace_is_a_true_duplicate(mem):
    i1 = mem.add(A, namespace="ns", importance=0.9)
    i2 = mem.add(A, namespace="ns", importance=0.9)
    assert i1 == i2 and _contents(mem, "ns") == [A]


def test_dedup_is_namespace_scoped(mem):
    i1 = mem.add(A, namespace="ns", importance=0.9)
    i2 = mem.add(A, namespace="ns2", importance=0.9)
    assert i1 and i2 and i1 != i2
    assert _contents(mem, "ns") == [A] and _contents(mem, "ns2") == [A]
    assert mem.get(i2).namespace == "ns2"


def test_forced_id_collision_with_different_content_keeps_both(mem):
    i1 = mem.add(A, namespace="ns", importance=0.9)
    i2 = mem.add(C, namespace="ns", importance=0.9, force=True, memory_id=i1)
    assert i2 and i2 != i1
    assert mem.get(i1).content == A and mem.get(i2).content == C


def test_natural_hash_collision_keeps_both_and_reports(mem, monkeypatch):
    import omem.core.engine.add as add_mod

    monkeypatch.setattr(add_mod, "_scoped_memory_id", lambda ns, c: "deadbeef0000")
    seen = []
    monkeypatch.setattr(type(mem.brain), "_on_id_collision", lambda self, old, new, ns: seen.append((old, new, ns)), raising=False)
    i1 = mem.add(A, namespace="ns", importance=0.9)
    i2 = mem.add(C, namespace="ns", importance=0.9)
    assert i1 == "deadbeef0000" and i2 and i2 != i1
    assert _contents(mem, "ns") == sorted([A, C])
    assert seen == [(i1, i2, "ns")]
    # retrying either is idempotent, no new rows, no new collision events
    assert mem.add(A, namespace="ns", importance=0.9) == i1
    assert mem.add(C, namespace="ns", importance=0.9) == i2
    assert len(mem.all(namespace="ns")) == 2 and len(seen) == 1


def test_collision_across_namespaces_is_not_a_duplicate(mem, monkeypatch):
    import omem.core.engine.add as add_mod

    monkeypatch.setattr(add_mod, "_scoped_memory_id", lambda ns, c: "deadbeef0000")
    i1 = mem.add(A, namespace="ns", importance=0.9)
    i2 = mem.add(A, namespace="ns2", importance=0.9)
    assert i1 != i2 and _contents(mem, "ns2") == [A]


def test_collision_derived_id_survives_reload(tmp_path, monkeypatch):
    monkeypatch.setenv("OMEM_DISABLE_WRITE_BUFFER_WAL", "1")
    monkeypatch.setenv("OMEM_AUDIT_DB_PATH", str(tmp_path / "a.db"))
    import omem.core.engine.add as add_mod

    monkeypatch.setattr(add_mod, "_scoped_memory_id", lambda ns, c: "deadbeef0000")
    m = OMem(backend="sqlite", db_path=str(tmp_path / "b.db"), embedding_provider="local")
    i1 = m.add(A, namespace="ns", importance=0.9)
    i2 = m.add(C, namespace="ns", importance=0.9)
    m.brain.write_buffer.flush()
    m2 = OMem(backend="sqlite", db_path=str(tmp_path / "b.db"), embedding_provider="local")
    assert {m2.get(i1).content, m2.get(i2).content} == {A, C}
