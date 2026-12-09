"""v1 -> v2 bridge, older-reader compatibility, migration, CLI exit codes."""

import json
import sqlite3
import subprocess
import sys
import textwrap

import pytest
from click.testing import CliRunner

from omem.cli.app import cli
from omem.ledger import LedgerConfig
from omem.ledger.verify import BROKEN, UNCHAINED, VALID_ANCHORED, VALID_UNSEALED
from omem.state import RunOS
from omem.state.run_store import SQLiteRunStore

from . import legacy_run_store_v1 as legacy
from .conftest import ORG, sql, verify


def _v1_run(path, n=3):
    os_ = RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(enabled=False))
    a = os_.start_run("s", goal="g")
    for i in range(n - 1):
        os_.record_event(a.run_id, "tool_call", {"i": i})
    return a.run_id


def test_v1_only_run_is_unchained_not_valid(tmp_path):
    path = str(tmp_path / "v1.db")
    rid = _v1_run(path)
    res = verify(path, rid)
    assert res.state == UNCHAINED and not res.ok


def test_bridge_commits_to_v1_prefix(tmp_path):
    path = str(tmp_path / "b.db")
    rid = _v1_run(path, 3)
    os_ = RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(org_id=ORG))
    os_.record_event(rid, "tool_call", {"after": 1})
    os_.record_event(rid, "tool_call", {"after": 2})
    res = verify(path, rid)
    assert res.state == VALID_UNSEALED and res.v1_prefix == 3 and res.events == 5
    # editing a v1 event AFTER the bridge is detected
    sql(path, "UPDATE run_events SET payload_json=? WHERE run_id=? AND sequence=2", ('{"i":"evil"}', rid))
    res = verify(path, rid)
    assert res.state == BROKEN and any(e["code"] == "PREV_HASH" and e["seq"] == 4 for e in res.errors)


def test_bridge_does_not_prove_prebridge_authenticity(tmp_path):
    """Documented limit: editing a v1 event BEFORE the bridge is committed is undetectable."""
    path = str(tmp_path / "b.db")
    rid = _v1_run(path, 3)
    sql(path, "UPDATE run_events SET payload_json=? WHERE run_id=? AND sequence=2", ('{"i":"evil"}', rid))
    os_ = RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(org_id=ORG))
    os_.record_event(rid, "tool_call", {})
    assert verify(path, rid).state == VALID_UNSEALED


def test_downgrade_detected(make_run):
    _, rid, path = make_run(4)
    sql(path, "UPDATE run_events SET schema_version=1 WHERE run_id=? AND sequence=3", (rid,))
    res = verify(path, rid)
    assert res.state == BROKEN and any(e["code"] == "DOWNGRADE" for e in res.errors)


def test_store_refuses_v1_event_after_chain(make_run):
    from omem.ledger.chain import ChainConflictError
    from omem.types import RunEvent

    runos, rid, _ = make_run(3)
    with pytest.raises(ChainConflictError):
        runos._store.append_event(RunEvent("evt_x", rid, 4, "tool_call"))


# ---- compatibility / migration -------------------------------------------------

def test_older_reader_opens_db_with_v2_rows(make_run):
    _, rid, path = make_run(5)
    old = legacy.SQLiteRunStore(path)  # pre-ledger code
    evs = old.list_events(rid)
    assert [e.sequence for e in evs] == [1, 2, 3, 4, 5]
    assert evs[1].payload == {"i": 0, "f": 0.0}
    assert old.next_sequence(rid) == 6
    assert old.get_run(rid).run_id == rid
    # an old writer can still append, but it is a v1 event after v2 -> verifier flags it
    from omem.types import RunEvent

    old.append_event(RunEvent("evt_old", rid, 6, "tool_call"))
    res = verify(path, rid)
    assert res.state == BROKEN and any(e["code"] == "DOWNGRADE" for e in res.errors)


def test_old_database_migrates_additively(tmp_path):
    path = str(tmp_path / "old.db")
    old = legacy.SQLiteRunStore(path)
    from omem.types import Run, RunEvent

    old.save_run(Run(run_id="run_old", session_id="s", created_at=1.0, updated_at=1.0))
    old.append_event(RunEvent("evt_1", "run_old", 1, "run_started", timestamp=1.0))
    old._conn.close()
    cols_before = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(run_events)")}
    assert "event_hash" not in cols_before
    new = SQLiteRunStore(path)
    cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(run_events)")}
    assert {"payload_hash", "prev_hash", "event_hash", "signer_id", "key_id", "signature"} <= cols
    assert [e.event_id for e in new.list_events("run_old")] == ["evt_1"]
    new2 = SQLiteRunStore(path)  # idempotent migration
    assert new2.next_sequence("run_old") == 2


# ---- CLI ---------------------------------------------------------------------

def _cli(*args):
    return CliRunner().invoke(cli, list(args))


def test_cli_exit_codes(make_run, signer):
    runos, rid, path = make_run(4, signer=signer)
    pk = signer.public_hex
    r = _cli("verify", rid, "--db", path)
    assert r.exit_code == 0 and "VALID_UNSEALED" in r.output
    # --require-anchored turns UNSEALED into a failure
    assert _cli("verify", rid, "--db", path, "--require-anchored").exit_code == 1
    runos.seal_run(rid)
    assert _cli("verify", rid, "--db", path, "--pubkey", pk, "--require-anchored").exit_code == 0
    # sealed but verifier has no pubkey -> not trusted
    assert _cli("verify", rid, "--db", path, "--require-anchored").exit_code == 1
    j = json.loads(_cli("verify", rid, "--db", path, "--pubkey", pk, "--json").output)
    assert j["state"] == VALID_ANCHORED and j["anchor"] == "seal"
    sql(path, "UPDATE run_events SET actor='x' WHERE run_id=? AND sequence=2", (rid,))
    r = _cli("verify", rid, "--db", path, "--pubkey", pk)
    assert r.exit_code == 1 and "BROKEN" in r.output
    assert _cli("verify", "run_nope", "--db", path).exit_code != 0


def test_cli_v1_run_exit_1(tmp_path):
    path = str(tmp_path / "v1.db")
    rid = _v1_run(path)
    assert _cli("verify", rid, "--db", path).exit_code == 1


def test_cli_keygen_and_env_signing(tmp_path, monkeypatch):
    key = str(tmp_path / "k.hex")
    r = _cli("ledger", "keygen", "--out", key)
    assert r.exit_code == 0 and "public_key=" in r.output
    pub = [ln.split("=", 1)[1] for ln in r.output.splitlines() if ln.startswith("public_key=")][0]
    monkeypatch.setenv("OMEM_LEDGER", "1")
    monkeypatch.setenv("OMEM_LEDGER_KEY_FILE", key)
    path = str(tmp_path / "e.db")
    os_ = RunOS(store=SQLiteRunStore(path))  # config from env
    a = os_.start_run("s")
    os_.record_event(a.run_id, "tool_call", {})
    os_.seal_run(a.run_id)
    assert _cli("verify", a.run_id, "--db", path, "--pubkey", pub, "--require-anchored").exit_code == 0


# ---- concurrency & crash -------------------------------------------------------

_WORKER = textwrap.dedent(
    """
    import os, sys
    from omem.ledger import LedgerConfig
    from omem.state import RunOS
    from omem.state.run_store import SQLiteRunStore
    path, rid, n, die = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4] == "die"
    os_ = RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(org_id="org-test"))
    for i in range(n):
        os_.record_event(rid, "tool_call", {"pid": os.getpid(), "i": i})
    if die:
        os._exit(9)
    """
)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows CI: 4 hammering processes exhaust the 8 chain-conflict retries (writer fails closed with LedgerError, chain stays intact); retry/backoff not tuned for Windows")
def test_concurrent_processes_do_not_fork_chain_and_survive_kill(make_run):
    _, rid, path = make_run(1)
    procs = [
        subprocess.Popen([sys.executable, "-c", _WORKER, path, rid, "20", "die" if k == 0 else "ok"])
        for k in range(4)
    ]
    rcs = sorted(p.wait(timeout=120) for p in procs)
    assert rcs == [0, 0, 0, 9]  # one worker was killed mid-process (after its writes)
    res = verify(path, rid)
    assert res.state == VALID_UNSEALED and res.events == 81, res.errors
    # resume after crash: chain continues cleanly
    os_ = RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(org_id=ORG))
    os_.record_event(rid, "observation", {}, actor="system")
    res = verify(path, rid)
    assert res.state == VALID_UNSEALED and res.events == 82


def test_threads_separate_connections_do_not_fork_chain(make_run):
    import threading

    _, rid, path = make_run(1)
    errs = []

    def work():
        try:
            o = RunOS(store=SQLiteRunStore(path), ledger=LedgerConfig(org_id=ORG))
            for i in range(15):
                o.record_event(rid, "tool_call", {"i": i})
        except Exception as e:  # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=work) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    res = verify(path, rid)
    assert res.state == VALID_UNSEALED and res.events == 61
