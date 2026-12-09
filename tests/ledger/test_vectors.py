"""The published spec vectors must match the implementation byte for byte."""

import os
import re

from omem.ledger.chain import compute_event_hash, genesis_hash, hashable_view
from omem.ledger.jcs import canonicalize
from omem.ledger.sign import Ed25519Signer
from omem.types import RunEvent

SPEC = os.path.join(os.path.dirname(__file__), "..", "..", "docs", "spec", "EVENT_FORMAT.md")


def _spec():
    with open(SPEC, encoding="utf-8") as fh:
        return fh.read()


def _vectors():
    s = Ed25519Signer(bytes(range(32)))
    g = genesis_hash("org-test", "default", "run_vec")
    e1 = RunEvent("evt_1", "run_vec", 1, "run_started", actor="system", timestamp=1700000000.5,
                  payload={"goal": "x", "n": 1.5, "u": "é"}, schema_version=2, event_class="evidence", prev_hash=g,
                  signer_id=s.signer_id, key_id=s.key_id)
    e1.event_hash = compute_event_hash(e1)
    e2 = RunEvent("evt_2", "run_vec", 2, "run_sealed", actor="system", timestamp=1700000001.0,
                  payload={"final_seq": 1}, schema_version=2, event_class="evidence", prev_hash=e1.event_hash,
                  signer_id=s.signer_id, key_id=s.key_id)
    e2.event_hash = compute_event_hash(e2)
    return s, g, e1, e2


def test_spec_vectors_match_implementation():
    spec = _spec()
    s, g, e1, e2 = _vectors()
    for expected in (
        s.public_hex, s.key_id, g, canonicalize(hashable_view(e1)), e1.event_hash,
        s.sign_event_hash(e1.event_hash), e2.event_hash, s.sign_event_hash(e2.event_hash),
        s.sign_head("run_vec", 2, e2.event_hash),
    ):
        assert expected in spec, expected
    assert len(re.findall(r"[0-9a-f]{64}", spec)) >= 5
