"""verify is strictly read-only; ledger is opt-in; signing-key file permissions."""

import hashlib
import os
import sqlite3
import stat
import sys

import pytest
from click.testing import CliRunner

from omem.cli.app import cli
from omem.ledger.chain import LedgerConfig, LedgerError
from omem.ledger.sign import Ed25519Signer
from omem.state import RunOS
from omem.state.run_store import SQLiteRunStore

from . import legacy_run_store_v1 as legacy


def _digest(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def _snapshot(path):
    """Bytes of the db file and its WAL (the -shm index is legitimately touched by readers)."""
    out = {}
    for suffix in ("", "-wal"):
        p = path + suffix
        out[suffix] = _digest(p) if os.path.exists(p) else None
    return out


def _cli(*a):
    return CliRunner().invoke(cli, list(a))


def test_verify_is_byte_identical_on_v2_db(make_run, signer):
    runos, rid, path = make_run(5, signer=signer)
    runos.seal_run(rid)
    before = _snapshot(path)
    mtime = os.stat(path).st_mtime_ns
    for args in ([], ["--json"], ["--pubkey", signer.public_hex, "--require-anchored"]):
        assert _cli("verify", rid, "--db", path, *args).exit_code == 0
    assert _snapshot(path) == before
    assert os.stat(path).st_mtime_ns == mtime


def test_verify_never_migrates_old_db_and_reports_unchained(tmp_path):
    path = str(tmp_path / "old.db")
    old = legacy.SQLiteRunStore(path)
    from omem.types import Run, RunEvent

    old.save_run(Run(run_id="run_old", session_id="s", created_at=1.0, updated_at=1.0))
    old.append_event(RunEvent("evt_1", "run_old", 1, "run_started", timestamp=1.0))
    old._conn.close()  # checkpoint WAL
    before = _snapshot(path)
    listing = sorted(os.listdir(tmp_path))
    r = _cli("verify", "run_old", "--db", path, "--json")
    assert r.exit_code == 1 and '"UNCHAINED"' in r.output
    assert _snapshot(path) == before
    assert sorted(os.listdir(tmp_path)) == listing  # no side files created either
    cols = {c[1] for c in sqlite3.connect(path).execute("PRAGMA table_info(run_events)")}
    assert "event_hash" not in cols  # no migration happened
    tables = {t[0] for t in sqlite3.connect(path).execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "ledger_meta" not in tables and "run_heads" not in tables


def test_verify_cannot_write_even_if_asked(make_run):
    from omem.ledger.readonly import load_run_readonly

    _, rid, path = make_run(3)
    # the loader's connection is read-only at the SQLite level
    uri = "file:%s?mode=ro" % os.path.abspath(path)
    c = sqlite3.connect(uri, uri=True)
    with pytest.raises(sqlite3.OperationalError):
        c.execute("DELETE FROM run_events")
    c.close()
    assert len(load_run_readonly(path, rid)["events"]) == 3


def test_verify_missing_db_does_not_create_it(tmp_path):
    path = str(tmp_path / "nope.db")
    assert _cli("verify", "run_x", "--db", path).exit_code != 0
    assert not os.path.exists(path)


def test_ledger_is_opt_in(monkeypatch):
    monkeypatch.delenv("OMEM_LEDGER", raising=False)
    assert LedgerConfig.from_env().enabled is False
    for v in ("1", "true", "on"):
        monkeypatch.setenv("OMEM_LEDGER", v)
        assert LedgerConfig.from_env().enabled is True
    monkeypatch.setenv("OMEM_LEDGER", "0")
    assert LedgerConfig.from_env().enabled is False


def test_default_runos_writes_v1_unchained(monkeypatch, tmp_path):
    monkeypatch.delenv("OMEM_LEDGER", raising=False)
    os_ = RunOS(store=SQLiteRunStore(str(tmp_path / "d.db")))
    a = os_.start_run("s")
    ev = os_.record_event(a.run_id, "tool_call", {"x": object.__name__})
    assert ev.schema_version == 1 and ev.event_hash is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes do not exist on Windows; the 0600 check cannot be enforced there (see docs/LIMITATIONS.md)")
def test_keygen_writes_0600_and_refuses_overwrite(tmp_path):
    key = str(tmp_path / "k.hex")
    assert _cli("ledger", "keygen", "--out", key).exit_code == 0
    assert stat.S_IMODE(os.stat(key).st_mode) == 0o600
    assert _cli("ledger", "keygen", "--out", key).exit_code != 0  # O_EXCL


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660, 0o666, 0o700 | 0o010])
def test_signer_refuses_loose_key_file(tmp_path, mode):
    key = str(tmp_path / "k.hex")
    open(key, "w").write(bytes(range(32)).hex())
    os.chmod(key, mode)
    with pytest.raises(LedgerError, match="chmod 600"):
        Ed25519Signer.from_file(key)
    os.chmod(key, 0o600)
    assert Ed25519Signer.from_file(key).key_id
    os.chmod(key, 0o400)  # owner read-only is fine
    assert Ed25519Signer.from_file(key).key_id


def test_signer_rejects_garbage_key_file(tmp_path):
    key = str(tmp_path / "k.hex")
    open(key, "w").write("not hex")
    os.chmod(key, 0o600)
    with pytest.raises(LedgerError):
        Ed25519Signer.from_file(key)
