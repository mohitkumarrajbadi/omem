"""Non-POSIX key files need an explicit opt-in; chain-conflict retries are configurable with backoff+jitter."""
import logging
import os

import pytest

from omem.ledger.chain import ChainConflictError, LedgerConfig, LedgerError
from omem.ledger.sign import Ed25519Signer
from omem.state import RunOS
from omem.state.run_store import SQLiteRunStore

SEED_HEX = "11" * 32  # not a public test seed


@pytest.fixture
def keyfile(tmp_path):
    p = tmp_path / "k.key"
    p.write_text(SEED_HEX)
    os.chmod(p, 0o600)
    return str(p)


# ---- non-POSIX key permission handling ---------------------------------------------------
def _pretend_windows(monkeypatch):
    import omem.ledger.sign as sign

    monkeypatch.setattr(sign, "_is_posix", lambda: False, raising=False)
    monkeypatch.setattr(sign.os, "name", "nt")  # also covers the current implementation


def test_non_posix_refuses_by_default(monkeypatch, keyfile):
    _pretend_windows(monkeypatch)
    monkeypatch.delenv("OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS", raising=False)
    with pytest.raises(LedgerError, match="OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS"):
        Ed25519Signer.from_file(keyfile)


def test_non_posix_opt_in_loads_with_loud_warning(monkeypatch, keyfile, caplog):
    _pretend_windows(monkeypatch)
    monkeypatch.setenv("OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS", "1")
    with caplog.at_level(logging.WARNING):
        s = Ed25519Signer.from_file(keyfile)
    assert s.public_hex
    assert "INSECURE" in caplog.text and "experimental" in caplog.text.lower()


@pytest.mark.parametrize("val", ["", "0", "true", "yes", "2"])
def test_opt_in_requires_exact_value_1(monkeypatch, keyfile, val):
    _pretend_windows(monkeypatch)
    monkeypatch.setenv("OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS", val)
    with pytest.raises(LedgerError):
        Ed25519Signer.from_file(keyfile)


@pytest.mark.skipif(os.name != "posix", reason="POSIX behaviour")
def test_posix_unchanged_loose_mode_still_refused_and_opt_in_does_not_override(monkeypatch, tmp_path):
    p = tmp_path / "loose.key"
    p.write_text(SEED_HEX)
    os.chmod(p, 0o644)
    monkeypatch.setenv("OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS", "1")
    with pytest.raises(LedgerError, match="chmod 600"):
        Ed25519Signer.from_file(str(p))


# ---- configurable retries with backoff + jitter --------------------------------------------------
class _AlwaysConflict(SQLiteRunStore):
    attempts = 0

    def append_event(self, event):
        type(self).attempts += 1
        raise ChainConflictError("forced")


def _os_with_conflicts(tmp_path, **cfg):
    store = _AlwaysConflict(str(tmp_path / "x.db"))
    r = RunOS(store=store, ledger=LedgerConfig(org_id="o", **cfg))
    return r


def test_retries_are_configurable_and_exhaustion_fails_closed(tmp_path, monkeypatch):
    import omem.state.runs as runs

    monkeypatch.setattr(runs, "_sleep", lambda s: None, raising=False)
    _AlwaysConflict.attempts = 0
    r = _os_with_conflicts(tmp_path, append_retries=5)
    with pytest.raises(LedgerError, match="contention"):
        r.start_run("s", goal="g")
    assert _AlwaysConflict.attempts == 5


def test_backoff_is_jittered_and_bounded(tmp_path, monkeypatch):
    import omem.state.runs as runs

    sleeps = []
    monkeypatch.setattr(runs, "_sleep", sleeps.append, raising=False)
    r = _os_with_conflicts(tmp_path, append_retries=8, backoff_base_s=0.002, backoff_cap_s=0.05)
    with pytest.raises(LedgerError):
        r.start_run("s", goal="g")
    assert len(sleeps) == 7  # no sleep after the final attempt
    assert all(0 <= s <= 0.05 for s in sleeps)
    for i, s in enumerate(sleeps):  # full jitter: bounded by base * 2**i (and cap)
        assert s <= min(0.05, 0.002 * 2 ** i) + 1e-9
    assert len(set(sleeps)) > 1  # not constant


def test_env_configuration(monkeypatch):
    monkeypatch.setenv("OMEM_LEDGER", "1")
    monkeypatch.setenv("OMEM_LEDGER_APPEND_RETRIES", "21")
    assert LedgerConfig.from_env().append_retries == 21
    monkeypatch.setenv("OMEM_LEDGER_APPEND_RETRIES", "not-a-number")
    assert LedgerConfig.from_env().append_retries == LedgerConfig().append_retries
    monkeypatch.setenv("OMEM_LEDGER_APPEND_RETRIES", "0")
    assert LedgerConfig.from_env().append_retries >= 1


def test_default_retries_raised_above_old_hardcoded_8():
    assert LedgerConfig().append_retries > 8
