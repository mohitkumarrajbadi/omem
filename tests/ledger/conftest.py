import os
import sqlite3

import pytest

from omem.ledger import LedgerConfig
from omem.ledger.sign import Ed25519Signer
from omem.state import RunOS
from omem.state.run_store import SQLiteRunStore

ORG = "org-test"


@pytest.fixture(autouse=True)
def _allow_public_test_seeds(monkeypatch):
    """Tests use the published spec seeds; production code refuses them."""
    monkeypatch.setenv("OMEM_LEDGER_ALLOW_TEST_KEYS", "1")
    if os.name != "posix":  # key-file perms cannot be checked on Windows; tests opt in explicitly
        monkeypatch.setenv("OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS", "1")
    monkeypatch.delenv("OMEM_LEDGER", raising=False)
    monkeypatch.delenv("OMEM_LEDGER_KEY_FILE", raising=False)


@pytest.fixture
def signer():
    return Ed25519Signer(bytes(range(32)))


@pytest.fixture
def make_run(tmp_path):
    """Return (runos, run_id, db_path) with n events recorded."""

    def _make(n=5, signer=None, db=None, org=ORG, head_every_n=100):
        path = db or str(tmp_path / "runs.db")
        os_ = RunOS(
            store=SQLiteRunStore(path),
            ledger=LedgerConfig(org_id=org, signer=signer, head_every_n=head_every_n),
        )
        active = os_.start_run("sess-1", goal="g")
        for i in range(n - 1):
            os_.record_event(active.run_id, "tool_call", {"i": i, "f": 0.1 * i})
        return os_, active.run_id, path

    return _make


def verify(path, run_id, **kw):
    from omem.ledger.verify import verify_run

    store = SQLiteRunStore(path)
    meta = store.get_ledger_meta(run_id)
    kw.setdefault("org_id", ORG)
    return verify_run(
        store.list_events(run_id),
        run_id=run_id,
        namespace=meta["namespace"] if meta else "default",
        heads=store.list_heads(run_id),
        ledger_meta=meta,
        **kw,
    )


def sql(path, stmt, params=()):
    c = sqlite3.connect(path)
    try:
        c.execute(stmt, params)
        c.commit()
    finally:
        c.close()
