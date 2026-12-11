"""Step B: duplicates are visible; near-duplicates are stored linked, not dropped."""
import pytest

from omem.api import OMem

A = "Employee 4471 salary is 182000 dollars per year, approved by finance"
B = "Employee 4471 salary is 128000 dollars per year, approved by finance"
UNRELATED = "The quarterly infrastructure budget review covers cloud spend and headcount"


@pytest.fixture
def mem(tmp_path, monkeypatch):
    monkeypatch.setenv("OMEM_DISABLE_WRITE_BUFFER_WAL", "1")
    monkeypatch.setenv("OMEM_AUDIT_DB_PATH", str(tmp_path / "a.db"))
    return OMem(backend="sqlite", db_path=str(tmp_path / "b.db"), embedding_provider="local")


def test_new_memory_is_not_flagged(mem):
    r = mem.add_ex(A, namespace="ns", importance=0.9)
    assert r.id and r.deduplicated is False and r.existing_id is None and r.near_dup_of is None


def test_exact_duplicate_is_visible(mem):
    first = mem.add_ex(A, namespace="ns", importance=0.9)
    r = mem.add_ex(A, namespace="ns", importance=0.9)
    assert r.deduplicated is True and r.existing_id == first.id and r.id == first.id
    assert len(mem.all(namespace="ns")) == 1


def test_near_duplicate_is_stored_and_linked_not_dropped(mem):
    first = mem.add_ex(A, namespace="ns", importance=0.9)
    mem.brain.dedup_threshold = -1.0  # embedder-independent: any same-namespace candidate counts as near
    r = mem.add_ex(B, namespace="ns", importance=0.9)
    assert r.deduplicated is False and r.near_dup_of == first.id and r.id != first.id
    assert mem.get(r.id).content == B and mem.get(first.id).content == A
    assert mem.get(r.id).metadata.get("near_dup_of") == first.id


def test_near_dup_threshold_is_configurable(mem):
    mem.add_ex(A, namespace="ns", importance=0.9)
    mem.brain.dedup_threshold = 0.999999  # nothing is a near-duplicate any more
    r = mem.add_ex(B, namespace="ns", importance=0.9)
    assert r.near_dup_of is None and r.deduplicated is False


def test_unrelated_content_not_linked(mem):
    mem.add_ex(A, namespace="ns", importance=0.9)
    assert mem.add_ex(UNRELATED, namespace="ns", importance=0.9).near_dup_of is None


def test_plain_add_still_returns_a_string_id(mem):
    assert isinstance(mem.add(A, namespace="ns", importance=0.9), str)


def test_env_threshold(monkeypatch, tmp_path):
    monkeypatch.setenv("OMEM_DEDUP_THRESHOLD", "0.9999999")
    monkeypatch.setenv("OMEM_DISABLE_WRITE_BUFFER_WAL", "1")
    monkeypatch.setenv("OMEM_AUDIT_DB_PATH", str(tmp_path / "a.db"))
    m = OMem(backend="sqlite", db_path=str(tmp_path / "b.db"), embedding_provider="local")
    assert m.brain.dedup_threshold == pytest.approx(0.9999999)
