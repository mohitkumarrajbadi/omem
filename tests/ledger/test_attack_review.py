"""Findings from the independent attack review of PR #9 (failing-first)."""
import inspect

import pytest

from omem.ledger.chain import LedgerConfig
from omem.ledger.verify import BROKEN, VALID_ANCHORED, verify_run
from omem.state import RunEventError, RunOS
from omem.state.run_store import SQLiteRunStore

from .conftest import ORG, sql, verify

RESERVED = ["run_sealed", "run_started", "run_resumed", "run_crashed", "run_completed",
            "checkpoint", "fork_created", "approval_requested", "approval_granted"]


def _os(tmp_path, ledger=True):
    return RunOS(store=SQLiteRunStore(str(tmp_path / "x.db")),
                 ledger=LedgerConfig(org_id=ORG) if ledger else LedgerConfig(enabled=False))


# ---- (1) reserved first-party-only core types ------------------------------------------
@pytest.mark.parametrize("ledger", [True, False])
@pytest.mark.parametrize("etype", RESERVED)
def test_public_record_event_refuses_reserved_types(tmp_path, etype, ledger):
    r = _os(tmp_path, ledger)
    rid = r.start_run("s", goal="g").run_id
    before = len(r.list_events(rid))
    with pytest.raises(RunEventError):
        r.record_event(rid, etype, {"forged": True})
    assert len(r.list_events(rid)) == before


def test_active_run_record_and_agentstate_cannot_forge(tmp_path):
    r = _os(tmp_path)
    active = r.start_run("s", goal="g")
    with pytest.raises(RunEventError):
        active.record("run_sealed", {"final_seq": 1})
    from omem.agent_state import AgentState

    assert "first_party" not in inspect.signature(AgentState.record_event).parameters


def test_ordinary_types_still_public(tmp_path):
    r = _os(tmp_path)
    rid = r.start_run("s", goal="g").run_id
    for t in ("tool_call", "tool_result", "observation", "memory_write", "custom.x"):
        r.record_event(rid, t, {})


def test_internal_lifecycle_still_works(tmp_path):
    r = _os(tmp_path)
    a = r.start_run("s", goal="g")
    r.complete_run(a.run_id)
    types = [e.type for e in r.list_events(a.run_id)]
    assert types[0] == "run_started" and "run_completed" in types and types[-1] == "run_sealed"


def test_actor_is_documented_unauthenticated():
    import os

    spec = open(os.path.join(os.path.dirname(__file__), "..", "..", "docs", "spec", "EVENT_FORMAT.md"), encoding="utf-8").read()
    assert "`actor` is unauthenticated" in spec


# ---- (2) erased / downgraded chains ---------------------------------------------------------
def test_all_events_deleted_but_meta_exists_is_broken(make_run):
    _, rid, path = make_run(n=4)
    sql(path, "DELETE FROM run_events WHERE run_id=?", (rid,))
    assert verify(path, rid).state == BROKEN


def test_only_heads_remain_is_broken(make_run):
    _, rid, path = make_run(n=4, head_every_n=1)
    sql(path, "DELETE FROM run_events WHERE run_id=?", (rid,))
    sql(path, "DELETE FROM ledger_meta WHERE run_id=?", (rid,))
    assert verify(path, rid).state == BROKEN


def test_all_events_relabelled_v1_is_broken_not_unchained(make_run):
    _, rid, path = make_run(n=4)
    sql(path, "UPDATE run_events SET schema_version=1 WHERE run_id=?", (rid,))
    res = verify(path, rid)
    assert res.state == BROKEN and any(e["code"] == "V1_WITH_CHAIN_FIELDS" for e in res.errors)


def test_v1_row_carrying_hash_or_signature_fields_is_broken():
    from omem.types import RunEvent

    ev = RunEvent("e1", "r", 1, "tool_call", timestamp=1.0, schema_version=1)
    ev.event_hash = "ab" * 32
    res = verify_run([ev], run_id="r", org_id=ORG, namespace="default")
    assert res.state == BROKEN


def test_plain_legacy_run_without_meta_stays_unchained():
    from omem.types import RunEvent

    res = verify_run([RunEvent("e1", "r", 1, "tool_call", timestamp=1.0, schema_version=1)],
                     run_id="r", org_id=ORG, namespace="default")
    assert res.state == "UNCHAINED"


# ---- (3) head signature message is unambiguous -----------------------------------------------
def test_head_message_has_no_delimiter_ambiguity():
    from omem.ledger.sign import _head_msg

    h = "ab" * 32
    assert _head_msg("a\x001", 2, h) != _head_msg("a", 1, "2\x00" + h)
    assert _head_msg("a", 1, h) != _head_msg("a", 11, h)


# ---- (4) VALID_SEALED renamed ------------------------------------------------------------------
def test_state_renamed_to_valid_anchored(make_run, signer):
    os_, rid, path = make_run(n=3, signer=signer)
    os_.seal_run(rid)
    res = verify(path, rid, pubkey=signer.public_raw)
    assert res.state == VALID_ANCHORED == "VALID_ANCHORED" and res.anchor == "seal"
    import omem.ledger.verify as v

    assert not hasattr(v, "VALID_SEALED")


def test_documented_erasure_edges(make_run):
    """Spec limits 13/14: meta kept + no events = BROKEN; everything erased = UNCHAINED (needs a witness)."""
    _, rid, path = make_run(n=2)
    sql(path, "DELETE FROM run_events WHERE run_id=?", (rid,))
    assert verify(path, rid).state == BROKEN
    for t in ("ledger_meta", "run_heads"):
        sql(path, "DELETE FROM %s WHERE run_id=?" % t, (rid,))
    assert verify(path, rid).state == "UNCHAINED"
