"""Phase 1.1: auto-seal, AgentState(ledger=), head export, langgraph fail-loud, test-seed refusal."""

import json
import os
import sqlite3

import pytest
from click.testing import CliRunner

from omem.agent_state import AgentState
from omem.cli.app import cli
from omem.ledger.chain import LedgerConfig, LedgerError
from omem.ledger.sign import Ed25519Signer
from omem.ledger.verify import BROKEN, VALID_SEALED, VALID_UNSEALED
from omem.state import RunEventError, RunOS
from omem.state.run_store import SQLiteRunStore

from .conftest import ORG, sql, verify


def _cli(*a):
    return CliRunner().invoke(cli, list(a))


def _runos(tmp_path, signer=None, **cfg):
    path = str(tmp_path / "p11.db")
    return RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(org_id=ORG, signer=signer, **cfg)), path


# ---- auto-seal ---------------------------------------------------------------

@pytest.mark.parametrize("terminal", ["complete", "fail"])
def test_auto_seal_on_complete_and_fail(tmp_path, signer, terminal):
    runos, path = _runos(tmp_path, signer)
    rid = runos.start_run("s").run_id
    runos.record_event(rid, "tool_call", {"a": 1})
    runos.complete_run(rid) if terminal == "complete" else runos.fail_run(rid, "boom")
    res = verify(path, rid, pubkey=signer.public_raw)
    assert res.state == VALID_SEALED and res.anchor == "seal"
    evs = runos.list_events(rid)
    assert evs[-1].type == "run_sealed" and evs[-2].type in ("run_completed", "observation")
    with pytest.raises(RunEventError):
        runos.record_event(rid, "tool_call", {})  # nothing after a seal


def test_auto_seal_off_switches(tmp_path, signer, monkeypatch):
    runos, path = _runos(tmp_path, signer, auto_seal=False)
    rid = runos.start_run("s").run_id
    runos.complete_run(rid)
    assert verify(path, rid, pubkey=signer.public_raw).state == VALID_UNSEALED
    monkeypatch.setenv("OMEM_LEDGER", "1")
    monkeypatch.setenv("OMEM_LEDGER_AUTOSEAL", "0")
    assert LedgerConfig.from_env().auto_seal is False
    # ledger disabled: complete_run never seals
    o2 = RunOS(store=SQLiteRunStore(str(tmp_path / "v1.db")), ledger=LedgerConfig(enabled=False))
    r2 = o2.start_run("s").run_id
    o2.complete_run(r2)
    assert all(e.type != "run_sealed" for e in o2.list_events(r2))


def test_seal_is_idempotent(tmp_path, signer):
    runos, path = _runos(tmp_path, signer)
    rid = runos.start_run("s").run_id
    a = runos.seal_run(rid)
    b = runos.seal_run(rid)
    assert a.event_id == b.event_id and len(runos.list_events(rid)) == 2
    assert verify(path, rid, pubkey=signer.public_raw).state == VALID_SEALED


def test_seal_failure_is_not_silent(tmp_path, signer, monkeypatch):
    runos, _ = _runos(tmp_path, signer)
    rid = runos.start_run("s").run_id
    monkeypatch.setattr(runos, "seal_run", lambda *_: (_ for _ in ()).throw(LedgerError("seal failed")))
    with pytest.raises(LedgerError):
        runos.complete_run(rid)


# ---- AgentState(ledger=) -------------------------------------------------------

def test_agentstate_explicit_ledger_arg(tmp_path, signer, monkeypatch):
    monkeypatch.delenv("OMEM_LEDGER", raising=False)
    db = str(tmp_path / "agent.db")
    a = AgentState(session_id="s1", backend="sqlite", db_path=db,
                   ledger=LedgerConfig(org_id=ORG, signer=signer))
    run = a.start_run(goal="g")
    a.record_event("tool_call", {"x": 1})
    a.runs.complete_run(run.run_id)
    assert a.runs.ledger.signer is signer
    evs = a.runs.list_events(run.run_id)
    assert all(e.schema_version == 2 for e in evs) and evs[-1].type == "run_sealed"


def test_agentstate_default_without_env_is_unchained(tmp_path, monkeypatch):
    monkeypatch.delenv("OMEM_LEDGER", raising=False)
    a = AgentState(session_id="s2", backend="sqlite", db_path=str(tmp_path / "a2.db"))
    run = a.start_run(goal="g")
    a.record_event("tool_call", {"x": 1})
    assert all(e.schema_version == 1 for e in a.runs.list_events(run.run_id))
    assert a.runs.ledger.enabled is False


# ---- head export ---------------------------------------------------------------

def test_head_export_and_witness_roundtrip(tmp_path, signer):
    runos, path = _runos(tmp_path, signer, head_every_n=2)
    rid = runos.start_run("s").run_id
    for i in range(5):
        runos.record_event(rid, "tool_call", {"i": i})
    before = os.stat(path).st_mtime_ns
    r = _cli("head", "export", rid, "--db", path)
    assert r.exit_code == 0, r.output
    doc = json.loads(r.output)
    assert doc["format"] == "omem.heads.v1" and doc["org_id"] == ORG and doc["run_id"] == rid
    assert doc["tip"]["seq"] == 6 and len(doc["heads"]) >= 2
    assert set(doc["heads"][0]) == {"seq", "event_hash", "key_id", "signature", "ts"}
    assert os.stat(path).st_mtime_ns == before  # read-only
    latest = json.loads(_cli("head", "export", rid, "--db", path, "--latest").output)
    assert len(latest["heads"]) == 1
    out = str(tmp_path / "heads.json")
    assert _cli("head", "export", rid, "--db", path, "--out", out).exit_code == 0
    assert json.load(open(out))["tip"] == doc["tip"]
    # the witness holds tip.event_hash; truncating the run is then caught
    tip = doc["tip"]["event_hash"]
    assert _cli("verify", rid, "--db", path, "--expect-head", tip, "--require-sealed").exit_code == 0
    sql(path, "DELETE FROM run_events WHERE run_id=? AND sequence > 3", (rid,))
    r = _cli("verify", rid, "--db", path, "--expect-head", tip)
    assert r.exit_code == 1 and "BROKEN" in r.output


def test_head_export_rejects_unchained_and_missing(tmp_path, monkeypatch):
    path = str(tmp_path / "v1.db")
    o = RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(enabled=False))
    rid = o.start_run("s").run_id
    assert _cli("head", "export", rid, "--db", path).exit_code != 0
    assert _cli("head", "export", "run_nope", "--db", path).exit_code != 0
    assert _cli("head", "export", rid, "--db", str(tmp_path / "none.db")).exit_code != 0
    assert not os.path.exists(str(tmp_path / "none.db"))


# ---- langgraph ----------------------------------------------------------------

class _BoomStore(SQLiteRunStore):
    def append_event(self, event):
        raise sqlite3.OperationalError("disk full")


def _saver(tmp_path, enabled):
    from omem.integrations.langgraph import OMemCheckpointSaver

    path = str(tmp_path / ("lg_%s.db" % enabled))
    good = RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(org_id=ORG, enabled=enabled))
    rid = good.start_run("thread-1").run_id
    bad = RunOS(store=_BoomStore(path), ledger=LedgerConfig(org_id=ORG, enabled=enabled))
    return OMemCheckpointSaver(run_os=bad, run_id=rid), rid


def test_langgraph_does_not_swallow_ledger_errors_when_ledger_on(tmp_path):
    saver, _ = _saver(tmp_path, True)
    with pytest.raises(sqlite3.OperationalError):
        saver._emit_run_checkpoint("thread-1", "chk_1")


def test_langgraph_still_best_effort_when_ledger_off(tmp_path):
    saver, _ = _saver(tmp_path, False)
    saver._emit_run_checkpoint("thread-1", "chk_1")  # must not raise


# ---- public test seeds -----------------------------------------------------------

def test_public_test_seeds_refused_without_explicit_env(monkeypatch, tmp_path):
    monkeypatch.delenv("OMEM_LEDGER_ALLOW_TEST_KEYS", raising=False)
    for seed in (bytes(range(32)), bytes([7] * 32), bytes([9] * 32), bytes(32)):
        with pytest.raises(LedgerError, match="publicly known"):
            Ed25519Signer(seed)
    key = str(tmp_path / "k.hex")
    open(key, "w").write(bytes(range(32)).hex())
    os.chmod(key, 0o600)
    with pytest.raises(LedgerError, match="publicly known"):
        Ed25519Signer.from_file(key)
    assert Ed25519Signer.generate().key_id  # real random keys are fine
    monkeypatch.setenv("OMEM_LEDGER_ALLOW_TEST_KEYS", "1")
    assert Ed25519Signer(bytes(range(32))).key_id == "d99a2c5043748891"
    monkeypatch.setenv("OMEM_LEDGER_ALLOW_TEST_KEYS", "true")  # only the exact value "1" counts
    with pytest.raises(LedgerError):
        Ed25519Signer(bytes(range(32)))


def test_fork_from_sealed_parent_works_and_parent_stays_sealed(tmp_path, signer):
    from omem.state import InMemoryStateBackend, StateOS
    from omem.types import StatePayload

    path = str(tmp_path / "fork.db")
    state = StateOS(backend=InMemoryStateBackend())
    runos = RunOS(store=SQLiteRunStore(path), state=state,
                  ledger=LedgerConfig(org_id=ORG, signer=signer))
    active = runos.start_run("sess-f", goal="g")
    chk = runos.checkpoint_run(active.run_id)
    runos.complete_run(active.run_id)  # auto-seals the parent
    child = runos.fork_run(active.run_id, checkpoint_id=chk, label="alt")
    assert verify(path, active.run_id, pubkey=signer.public_raw).state == VALID_SEALED
    assert verify(path, child.run_id, pubkey=signer.public_raw).state == VALID_UNSEALED
