"""Benchmark: verify a 100k-event hash chain (no signatures, then Ed25519).

Usage: python benchmarks/ledger_verify.py [N] [REPEATS]
Method: events are built in memory with the production hashing code, then
verify_run() is timed (perf_counter, single run, single thread). Also times
SQLite append throughput and SQLite load+verify for N_DB events.
"""
import os
import sys
import tempfile
import time

# The public spec seed is fine for a benchmark; the library refuses it otherwise.
os.environ.setdefault("OMEM_LEDGER_ALLOW_TEST_KEYS", "1")

from omem.ledger.chain import LedgerConfig, compute_event_hash, genesis_hash
from omem.ledger.sign import Ed25519Signer
from omem.ledger.verify import verify_run
from omem.state import RunOS
from omem.state.run_store import SQLiteRunStore
from omem.types import RunEvent

N = int(sys.argv[1]) if len(sys.argv) > 1 else 100_000
REPEATS = int(sys.argv[2]) if len(sys.argv) > 2 else 5


def stats(xs):
    xs = sorted(xs)
    return "min=%.2fs median=%.2fs max=%.2fs (n=%d)" % (xs[0], xs[len(xs) // 2], xs[-1], len(xs))


def build(n, signer=None):
    prev = genesis_hash("o", "default", "r")
    out = []
    for i in range(1, n + 1):
        e = RunEvent("evt_%d" % i, "r", i, "tool_call", timestamp=1.7e9 + i, payload={"i": i, "f": i / 7, "s": "x" * 40},
                     schema_version=2, prev_hash=prev,
                     signer_id=signer.signer_id if signer else None, key_id=signer.key_id if signer else None)
        e.event_hash = compute_event_hash(e)
        if signer:
            e.signature = signer.sign_event_hash(e.event_hash)
        prev = e.event_hash
        out.append(e)
    return out


evs = build(N)
ts = []
for _ in range(REPEATS):
    t = time.perf_counter()
    r = verify_run(evs, run_id="r", org_id="o", namespace="default")
    ts.append(time.perf_counter() - t)
print("verify %d events, hash only, state=%s: %s" % (N, r.state, stats(ts)))
sg = Ed25519Signer(bytes(range(32)))
evs = build(N, sg)
ts = []
for _ in range(REPEATS):
    t = time.perf_counter()
    r = verify_run(evs, run_id="r", org_id="o", namespace="default", pubkey=sg.public_raw)
    ts.append(time.perf_counter() - t)
print("verify %d events, hash+Ed25519, state=%s: %s" % (N, r.state, stats(ts)))

n_db = 10_000
with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "b.db")
    o = RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(org_id="o", head_every_n=1000))
    rid = o.start_run("s").run_id
    t = time.perf_counter()
    for i in range(n_db):
        o.record_event(rid, "tool_call", {"i": i})
    ta = time.perf_counter() - t
    t = time.perf_counter()
    st = SQLiteRunStore(path)
    r = verify_run(st.list_events(rid), run_id=rid, org_id="o", namespace="default", heads=st.list_heads(rid))
    tl = time.perf_counter() - t
    print("sqlite append %d events: %.2fs (%.0f ev/s, unsigned, WAL, synchronous=NORMAL); load+verify: %.2fs state=%s"
          % (n_db, ta, n_db / ta, tl, r.state))
