"""Tamper-evidence tests for the v2 event ledger (SQLite-backed, real files)."""

import sqlite3

import pytest

from omem.ledger.chain import LedgerError
from omem.ledger.verify import BROKEN, UNCHAINED, VALID_SEALED, VALID_UNSEALED
from omem.state import RunEventError

from .conftest import ORG, sql, verify


def codes(res):
    return {e["code"] for e in res.errors}


def test_clean_chain_is_valid_unsealed(make_run):
    _, rid, path = make_run(6)
    res = verify(path, rid)
    assert res.state == VALID_UNSEALED and res.events == 6 and not res.errors
    assert res.signatures == "absent"


def test_modified_payload_detected(make_run):
    _, rid, path = make_run(6)
    sql(path, "UPDATE run_events SET payload_json = ? WHERE run_id=? AND sequence=3", ('{"i":99}', rid))
    res = verify(path, rid)
    assert res.state == BROKEN and "EVENT_HASH" in codes(res)
    assert {e["seq"] for e in res.errors if e["code"] == "EVENT_HASH"} == {3}


@pytest.mark.parametrize("col,val", [("actor", "human"), ("type", "tool_result"), ("timestamp", 1.0),
                                       ("causation_id", "x"), ("payload_ref", "s3://x")])
def test_modified_any_field_detected(make_run, col, val):
    _, rid, path = make_run(4)
    sql(path, f"UPDATE run_events SET {col} = ? WHERE run_id=? AND sequence=2", (val, rid))
    assert verify(path, rid).state == BROKEN


def test_recomputed_hash_after_edit_still_breaks_next_link(make_run):
    """Attacker edits event 3 and fixes its own hash: event 4's prev_hash breaks."""
    from omem.ledger.chain import compute_event_hash
    from omem.state.run_store import SQLiteRunStore

    _, rid, path = make_run(6)
    store = SQLiteRunStore(path)
    ev = store.list_events(rid)[2]
    ev.payload = {"i": 99}
    new_hash = compute_event_hash(ev)
    sql(path, "UPDATE run_events SET payload_json=?, event_hash=? WHERE run_id=? AND sequence=3",
        ('{"i":99}', new_hash, rid))
    res = verify(path, rid)
    assert res.state == BROKEN and "PREV_HASH" in codes(res)


def test_deleted_middle_event_detected(make_run):
    _, rid, path = make_run(6)
    sql(path, "DELETE FROM run_events WHERE run_id=? AND sequence=3", (rid,))
    res = verify(path, rid)
    assert res.state == BROKEN and "SEQ_GAP" in codes(res)


def test_deleted_and_renumbered_event_detected(make_run):
    _, rid, path = make_run(6)
    sql(path, "DELETE FROM run_events WHERE run_id=? AND sequence=3", (rid,))
    sql(path, "UPDATE run_events SET sequence = sequence - 1 WHERE run_id=? AND sequence > 3", (rid,))
    res = verify(path, rid)
    assert res.state == BROKEN and ("PREV_HASH" in codes(res) or "EVENT_HASH" in codes(res))


def test_reordered_events_detected(make_run):
    _, rid, path = make_run(6)
    c = sqlite3.connect(path)
    c.execute("UPDATE run_events SET sequence = -1 WHERE run_id=? AND sequence=3", (rid,))
    c.execute("UPDATE run_events SET sequence = 3 WHERE run_id=? AND sequence=4", (rid,))
    c.execute("UPDATE run_events SET sequence = 4 WHERE run_id=? AND sequence=-1", (rid,))
    c.commit()
    c.close()
    assert verify(path, rid).state == BROKEN


def test_tail_truncation_undetectable_alone_but_caught_by_anchors(make_run, signer):
    runos, rid, path = make_run(6, signer=signer)
    full_head = runos._store.get_chain_head(rid)[1]
    sql(path, "DELETE FROM run_events WHERE run_id=? AND sequence > 4", (rid,))
    # chain alone: still valid, but explicitly NOT sealed
    res = verify(path, rid, pubkey=signer.public_raw)
    # the first-event head (written at seq 1) is below the cut, so nothing local catches it
    assert res.state == VALID_UNSEALED
    assert any("truncation" in w for w in res.warnings)
    # witness head caught it
    res = verify(path, rid, pubkey=signer.public_raw, expect_head=full_head)
    assert res.state == BROKEN and "EXPECT_HEAD" in codes(res)


def test_signed_head_beyond_truncation_point_detected(make_run, signer):
    runos, rid, path = make_run(4, signer=signer, head_every_n=2)  # heads at seq 2,4 (+first)
    assert [h["seq"] for h in runos.export_heads(rid)][-1] == 4
    sql(path, "DELETE FROM run_events WHERE run_id=? AND sequence > 3", (rid,))
    res = verify(path, rid, pubkey=signer.public_raw)
    assert res.state == BROKEN and "HEAD_TRUNCATED" in codes(res)


def test_seal_gives_valid_sealed_and_truncating_seal_does_not(make_run, signer):
    runos, rid, path = make_run(4, signer=signer)
    seal = runos.seal_run(rid)
    res = verify(path, rid, pubkey=signer.public_raw)
    assert res.state == VALID_SEALED and res.anchor == "seal"
    # without the pubkey a seal is NOT trusted
    assert verify(path, rid).state == VALID_UNSEALED
    # truncate the seal: back to unsealed (and the in-store head for the seal now dangles)
    sql(path, "DELETE FROM run_events WHERE run_id=? AND sequence=?", (rid, seal.sequence))
    res = verify(path, rid, pubkey=signer.public_raw)
    assert res.state == BROKEN and "HEAD_TRUNCATED" in codes(res)
    # attacker also deletes the heads table rows: now indistinguishable from a crash
    sql(path, "DELETE FROM run_heads WHERE run_id=?", (rid,))
    assert verify(path, rid, pubkey=signer.public_raw).state == VALID_UNSEALED


def test_no_events_after_seal(make_run, signer):
    runos, rid, _ = make_run(3, signer=signer)
    runos.seal_run(rid)
    with pytest.raises(RunEventError):
        runos.record_event(rid, "tool_call", {})


def test_expect_head_matching_last_event_anchors(make_run):
    runos, rid, path = make_run(4)
    head = runos._store.get_chain_head(rid)[1]
    res = verify(path, rid, expect_head=head)
    assert res.state == VALID_SEALED and res.anchor == "expected_head"


def test_forged_signature_wrong_key_and_swapped_key_id(make_run, signer):
    from omem.ledger.sign import Ed25519Signer

    _, rid, path = make_run(4, signer=signer)
    other = Ed25519Signer(bytes([7] * 32))
    # wrong key supplied out of band
    res = verify(path, rid, pubkey=other.public_raw)
    assert res.state == BROKEN and "KEY_ID" in codes(res)
    # forged signature bytes
    sql(path, "UPDATE run_events SET signature=? WHERE run_id=? AND sequence=2", ("00" * 64, rid))
    res = verify(path, rid, pubkey=signer.public_raw)
    assert res.state == BROKEN and "SIG_INVALID" in codes(res)


def test_attacker_resigns_whole_chain_with_own_key_rejected_by_pinned_pubkey(make_run, signer):
    from omem.ledger.sign import Ed25519Signer
    from omem.ledger.chain import compute_event_hash
    from omem.state.run_store import SQLiteRunStore

    _, rid, path = make_run(4, signer=signer)
    evil = Ed25519Signer(bytes([9] * 32))
    store = SQLiteRunStore(path)
    prev = None
    for ev in store.list_events(rid):
        ev.signer_id, ev.key_id = evil.signer_id, evil.key_id
        if prev:
            ev.prev_hash = prev
        ev.event_hash = compute_event_hash(ev)
        ev.signature = evil.sign_event_hash(ev.event_hash)
        prev = ev.event_hash
        sql(path, "UPDATE run_events SET signer_id=?, key_id=?, prev_hash=?, event_hash=?, signature=? "
                  "WHERE run_id=? AND sequence=?",
            (ev.signer_id, ev.key_id, ev.prev_hash, ev.event_hash, ev.signature, rid, ev.sequence))
    # in-store heads still pin the original hashes, so a lazy rewrite is caught...
    assert verify(path, rid).state == BROKEN
    # ...but an attacker with DB access also wipes the heads table. Without an external
    # witness or a pinned key the rewritten chain is self-consistent (honest limit):
    sql(path, "DELETE FROM run_heads WHERE run_id=?", (rid,))
    assert verify(path, rid).state == VALID_UNSEALED
    assert verify(path, rid, pubkey=signer.public_raw).state == BROKEN  # ...caught by the real key


def test_unsigned_event_rejected_when_pubkey_supplied(make_run, signer):
    _, rid, path = make_run(3, signer=signer)
    sql(path, "UPDATE run_events SET signature=NULL WHERE run_id=? AND sequence=2", (rid,))
    res = verify(path, rid, pubkey=signer.public_raw)
    assert res.state == BROKEN and "SIG_MISSING" in codes(res)


def test_chain_cannot_be_spliced_across_runs_or_orgs(make_run, tmp_path):
    _, rid, path = make_run(4)
    # same events verified under another org -> genesis differs -> BROKEN
    assert verify(path, rid, org_id="other-org").state == BROKEN
    # copy events of run A under run B's id
    _, rid2, path2 = make_run(4, db=str(tmp_path / "b.db"))
    from omem.state.run_store import SQLiteRunStore
    from omem.ledger.verify import verify_run

    evs = SQLiteRunStore(path).list_events(rid)
    res = verify_run(evs, run_id=rid2, org_id=ORG, namespace="default")
    assert res.state == BROKEN


def test_idempotency_retry_one_event_chain_intact(make_run):
    runos, rid, path = make_run(2)
    a = runos.record_event(rid, "tool_call", {"k": 1}, idempotency_key="idem-1")
    b = runos.record_event(rid, "tool_call", {"k": 1}, idempotency_key="idem-1")
    assert a.event_id == b.event_id
    evs = runos.list_events(rid)
    assert len(evs) == 3 and [e.sequence for e in evs] == [1, 2, 3]
    assert verify(path, rid).state == VALID_UNSEALED
    from omem.state import IdempotencyConflictError

    with pytest.raises(IdempotencyConflictError):
        runos.record_event(rid, "tool_call", {"k": 2}, idempotency_key="idem-1")
    assert len(runos.list_events(rid)) == 3


def test_idempotency_retry_at_store_level_returns_existing(make_run):
    runos, rid, _ = make_run(2)
    from omem.types import RunEvent
    import dataclasses

    a = runos.record_event(rid, "tool_call", {"k": 1}, idempotency_key="z")
    dup = dataclasses.replace(a, event_id="evt_other", sequence=a.sequence + 1)
    assert runos._store.append_event(dup).event_id == a.event_id


def test_strict_payloads_v2(make_run):
    import datetime

    runos, rid, path = make_run(2)
    for bad in ({"t": datetime.datetime.now()}, {"n": 2 ** 60}, {"x": float("nan")}, {"s": {1, 2}}, {"b": b"x"}):
        with pytest.raises(RunEventError):
            runos.record_event(rid, "tool_call", bad)
    with pytest.raises(RunEventError):
        runos.record_event(rid, "tool_call", {}, payload_ref="s3://bucket/obj")  # no payload_hash
    ok = runos.record_event(rid, "tool_call", {}, payload_ref="s3://bucket/obj", payload_hash="ab" * 32)
    assert ok.payload_hash == "ab" * 32
    assert verify(path, rid).state == VALID_UNSEALED
    # rejected events consumed no sequence number
    assert [e.sequence for e in runos.list_events(rid)] == [1, 2, 3]


def test_payload_hash_tamper_detected(make_run):
    runos, rid, path = make_run(2)
    runos.record_event(rid, "tool_call", {}, payload_ref="s3://b/o", payload_hash="ab" * 32)
    sql(path, "UPDATE run_events SET payload_hash=? WHERE run_id=? AND sequence=3", ("cd" * 32, rid))
    assert verify(path, rid).state == BROKEN


def test_float_payload_roundtrips_through_storage(make_run):
    runos, rid, path = make_run(2)
    runos.record_event(rid, "tool_call", {"a": 0.1, "b": 1e21, "c": 1.0, "d": -0.0, "e": 123456789.123456789, "u": "é "})
    assert verify(path, rid).state == VALID_UNSEALED


def test_failure_to_write_fails_closed(make_run, monkeypatch):
    """A failed append must: raise, leave the head and rows untouched, not consume a
    sequence number, not advance the run cursor, and a retry must succeed on a valid chain."""
    runos, rid, path = make_run(3)
    store = runos._store
    head_before = store.get_chain_head(rid)
    rows_before = len(store.list_events(rid))
    cursor_before = runos.get_run(rid).last_event_seq
    real_append = store.append_event

    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "append_event", boom)
    with pytest.raises(sqlite3.OperationalError):
        runos.record_event(rid, "tool_call", {"will": "fail"})

    assert store.get_chain_head(rid) == head_before
    assert len(store.list_events(rid)) == rows_before
    c = sqlite3.connect(path)
    try:
        assert c.execute("SELECT COUNT(*) FROM run_events WHERE run_id=?", (rid,)).fetchone()[0] == rows_before
        assert c.execute("SELECT COUNT(*) FROM run_events WHERE payload_json LIKE '%will%'").fetchone()[0] == 0
    finally:
        c.close()
    assert runos.get_run(rid).last_event_seq == cursor_before
    assert verify(path, rid).state == VALID_UNSEALED  # chain still valid after the failure

    monkeypatch.setattr(store, "append_event", real_append)
    ok = runos.record_event(rid, "tool_call", {"after": "retry"})
    assert ok.sequence == head_before[0] + 1  # the failed attempt consumed no sequence
    assert ok.prev_hash == head_before[1]
    res = verify(path, rid)
    assert res.state == VALID_UNSEALED and res.events == rows_before + 1 and not res.errors


def test_active_run_record_accepts_payload_hash(make_run):
    runos, rid, path = make_run(2)
    active = runos.get_active_run("sess-1")
    ev = active.record("tool_call", {}, payload_ref="s3://b/o", payload_hash="ef" * 32)
    assert ev.payload_hash == "ef" * 32
    assert verify(path, rid).state == VALID_UNSEALED
