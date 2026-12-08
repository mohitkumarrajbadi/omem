"""Reusable conformance suite for ``RunStore`` implementations.

Subclass ``RunStoreConformance`` in a test module, set ``make_store``, and pytest
will run every check against your store (e.g. a Postgres store in omem-cloud)::

    class TestMyStore(RunStoreConformance):
        def make_store(self, tmp_path):
            return MyStore(...)

Set ``persistent = True`` and implement ``reopen(store, tmp_path)`` if the store
survives process restarts.
"""

import dataclasses
import threading
import time

import pytest

from omem.ledger.chain import (
    SCHEMA_V2,
    ChainConflictError,
    compute_event_hash,
    genesis_hash,
)
from omem.state import IdempotencyConflictError
from omem.types import Run, RunEvent

RID = "run_conf"


def make_chain_event(store, run_id, seq, prev, payload=None, idem=None, type_="tool_call"):
    ev = RunEvent(
        event_id="evt_%s_%d" % (run_id, seq), run_id=run_id, sequence=seq, type=type_,
        timestamp=1700000000.0 + seq, payload=payload if payload is not None else {"i": seq},
        idempotency_key=idem, schema_version=SCHEMA_V2, prev_hash=prev,
    )
    ev.event_hash = compute_event_hash(ev)
    return ev


class RunStoreConformance:
    persistent = False

    def make_store(self, tmp_path):  # pragma: no cover - override
        raise NotImplementedError

    def reopen(self, store, tmp_path):  # pragma: no cover - persistent stores override
        raise NotImplementedError

    @pytest.fixture
    def store(self, tmp_path):
        s = self.make_store(tmp_path)
        s.save_run(Run(run_id=RID, session_id="s", created_at=1.0, updated_at=1.0))
        return s

    def _init(self, store):
        gen = genesis_hash("o", "default", RID)
        store.init_ledger_meta(RID, {"org_id": "o", "namespace": "default", "genesis_hash": gen,
                                     "start_hash": gen, "v1_count": 0, "created_ts": time.time()})
        return gen

    def _chain(self, store, n):
        prev = self._init(store)
        out = []
        for i in range(1, n + 1):
            ev = store.append_event(make_chain_event(store, RID, i, prev))
            prev = ev.event_hash
            out.append(ev)
        return out

    # -- basic ------------------------------------------------------------
    def test_roundtrip_all_ledger_fields_in_order(self, store):
        evs = self._chain(store, 4)
        got = store.list_events(RID)
        assert [e.sequence for e in got] == [1, 2, 3, 4]
        assert got[2].event_hash == evs[2].event_hash and got[2].prev_hash == evs[1].event_hash
        assert got[1].payload == {"i": 2} and got[0].schema_version == SCHEMA_V2
        assert store.next_sequence(RID) == 5
        assert store.get_chain_head(RID) == (4, evs[3].event_hash)

    def test_list_events_range_and_limit(self, store):
        self._chain(store, 5)
        assert [e.sequence for e in store.list_events(RID, from_seq=2, to_seq=4)] == [2, 3, 4]
        assert [e.sequence for e in store.list_events(RID, from_seq=5, limit=1)] == [5]

    def test_empty_run_head_is_none(self, store):
        assert store.get_chain_head(RID) is None

    # -- chain enforcement (fail closed) -----------------------------------
    def test_rejects_wrong_prev_hash(self, store):
        self._chain(store, 2)
        bad = make_chain_event(store, RID, 3, "00" * 32)
        with pytest.raises(ChainConflictError):
            store.append_event(bad)
        assert store.get_chain_head(RID)[0] == 2

    def test_rejects_sequence_gap_duplicate_and_fork(self, store):
        evs = self._chain(store, 2)
        with pytest.raises(ChainConflictError):
            store.append_event(make_chain_event(store, RID, 4, evs[1].event_hash))  # gap
        with pytest.raises(ChainConflictError):
            store.append_event(make_chain_event(store, RID, 2, evs[0].event_hash))  # fork
        assert [e.sequence for e in store.list_events(RID)] == [1, 2]

    def test_rejects_forged_event_hash(self, store):
        evs = self._chain(store, 1)
        ev = make_chain_event(store, RID, 2, evs[0].event_hash)
        ev.event_hash = "ab" * 32
        with pytest.raises(ChainConflictError):
            store.append_event(ev)

    def test_rejects_chained_event_without_meta(self, store):
        ev = make_chain_event(store, RID, 1, "00" * 32)
        with pytest.raises(ChainConflictError):
            store.append_event(ev)

    def test_rejects_v1_after_v2(self, store):
        self._chain(store, 1)
        with pytest.raises(ChainConflictError):
            store.append_event(RunEvent("evt_v1", RID, 2, "tool_call"))

    # -- idempotency ---------------------------------------------------------
    def test_idempotent_retry_returns_existing_and_conflict_raises(self, store):
        gen = self._init(store)
        a = store.append_event(make_chain_event(store, RID, 1, gen, payload={"k": 1}, idem="K"))
        retry = make_chain_event(store, RID, 2, a.event_hash, payload={"k": 1}, idem="K")
        assert store.append_event(retry).event_id == a.event_id
        assert len(store.list_events(RID)) == 1
        other = make_chain_event(store, RID, 2, a.event_hash, payload={"k": 2}, idem="K")
        with pytest.raises(IdempotencyConflictError):
            store.append_event(other)
        assert store.get_event_by_idempotency(RID, "K").event_id == a.event_id

    # -- meta & heads --------------------------------------------------------
    def test_meta_first_writer_wins(self, store):
        gen = self._init(store)
        got = store.init_ledger_meta(RID, {"org_id": "EVIL", "namespace": "x", "genesis_hash": "x",
                                           "start_hash": "x", "v1_count": 9, "created_ts": 1.0})
        assert got["org_id"] == "o" and got["start_hash"] == gen
        assert store.get_ledger_meta("nope") is None

    def test_heads_roundtrip(self, store):
        store.save_head(RID, {"seq": 2, "event_hash": "aa", "key_id": "k", "signature": "ss", "ts": 1.0})
        store.save_head(RID, {"seq": 1, "event_hash": "bb", "key_id": None, "signature": None, "ts": 2.0})
        hs = store.list_heads(RID)
        assert [h["seq"] for h in hs] == [1, 2] and hs[1]["signature"] == "ss"

    # -- concurrency ---------------------------------------------------------
    def test_concurrent_appenders_never_fork(self, store):
        gen = self._init(store)
        wins, lock = [], threading.Lock()

        def racer():
            head = store.get_chain_head(RID)
            seq = (head[0] + 1) if head else 1
            prev = head[1] if head and head[1] else gen
            try:
                store.append_event(make_chain_event(store, RID, seq, prev, payload={"t": threading.get_ident()}))
                with lock:
                    wins.append(seq)
            except ChainConflictError:
                pass

        for _ in range(5):
            ts = [threading.Thread(target=racer) for _ in range(6)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        evs = store.list_events(RID)
        assert [e.sequence for e in evs] == list(range(1, len(evs) + 1))
        prev = gen
        for e in evs:
            assert e.prev_hash == prev
            prev = e.event_hash
        assert len(wins) == len(evs) >= 5

    # -- durability ----------------------------------------------------------
    def test_survives_reopen(self, store, tmp_path):
        if not self.persistent:
            pytest.skip("store is not persistent")
        evs = self._chain(store, 3)
        store.save_head(RID, {"seq": 3, "event_hash": evs[2].event_hash, "key_id": None, "signature": None, "ts": 1.0})
        again = self.reopen(store, tmp_path)
        assert [e.event_hash for e in again.list_events(RID)] == [e.event_hash for e in evs]
        assert again.get_ledger_meta(RID)["org_id"] == "o"
        assert again.list_heads(RID)[0]["seq"] == 3
