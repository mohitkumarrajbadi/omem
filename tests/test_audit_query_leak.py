"""Durable audit must not store recall query text. A keyed per-tenant HMAC tag is stored only
when OMEM_TENANT_HMAC_KEY is set; never an unkeyed hash."""

import hashlib
import hmac
import json
import os
import sqlite3
import time

import pytest

from omem.api import OMem

QUERY = "ZQXMARKQUERY what is the salary of employee 4471"
KEY = "ab" * 32


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setenv("OMEM_DISABLE_WRITE_BUFFER_WAL", "1")

    def _make(key=None, ns="tenant-a"):
        if key:
            monkeypatch.setenv("OMEM_TENANT_HMAC_KEY", key)
        else:
            monkeypatch.delenv("OMEM_TENANT_HMAC_KEY", raising=False)
        audit = str(tmp_path / ("audit_%s.db" % (key or "nokey")[:4]))
        m = OMem(backend="sqlite", db_path=str(tmp_path / "b.db"), embedding_provider="local", audit_db_path=audit)
        m.add("employee 4471 salary note for the payroll team", namespace=ns, importance=0.9)
        m.recall(QUERY, namespace=ns)
        m._audit.flush()
        deadline = time.time() + 5
        while time.time() < deadline and not _rows(audit, "recall"):
            time.sleep(0.05)
        return audit

    return _make


def _rows(audit, op):
    c = sqlite3.connect(audit)
    try:
        return [json.loads(r[0]) for r in c.execute("select extra from audit_log where operation=?", (op,))]
    finally:
        c.close()


def _raw_bytes(audit):
    out = b""
    for suffix in ("", "-wal"):
        if os.path.exists(audit + suffix):
            out += open(audit + suffix, "rb").read()
    return out


def test_durable_audit_has_no_plaintext_query(make):
    audit = make()
    extras = _rows(audit, "recall")
    assert extras, "probe invalid: no recall row written"
    assert "query" not in extras[0]
    assert b"ZQXMARK" not in _raw_bytes(audit)
    assert b"salary of employee" not in _raw_bytes(audit)


def test_without_key_only_length_is_recorded(make):
    extras = _rows(make(), "recall")[0]
    assert extras.get("query_len") == len(QUERY)
    assert "query_hmac" not in extras  # never an unkeyed hash


def _expected_tag(key_hex, ns, query):
    sub = hmac.new(bytes.fromhex(key_hex), b"omem.audit.query\0" + b"\0" + ns.encode(), hashlib.sha256).digest()
    return hmac.new(sub, query.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def test_with_key_records_per_tenant_hmac_tag(make):
    extras = _rows(make(KEY, "tenant-a"), "recall")[0]
    assert extras["query_hmac"] == _expected_tag(KEY, "tenant-a", QUERY)
    assert extras["query_hmac"] != hashlib.sha256(QUERY.encode()).hexdigest()[:32]
    assert "query" not in extras


def test_tag_is_tenant_and_key_specific(make, tmp_path):
    a = _rows(make(KEY, "tenant-a"), "recall")[0]["query_hmac"]
    b = _expected_tag(KEY, "tenant-b", QUERY)
    c = _expected_tag("cd" * 32, "tenant-a", QUERY)
    assert len({a, b, c}) == 3


def test_audit_log_api_still_reports_recall(make):
    audit = make()
    from omem.governance.audit import AuditLogger

    log = AuditLogger(db_path=audit).get_audit_log(operation="recall")
    assert log and log[0]["operation"] == "recall"


def test_tags_are_stable_and_logged_fallback(monkeypatch, caplog):
    from omem.governance import audit as audit_mod

    monkeypatch.setenv("OMEM_TENANT_HMAC_KEY", KEY)
    t1 = audit_mod.query_audit_fields(QUERY, "tenant-a")["query_hmac"]
    assert t1 == audit_mod.query_audit_fields(QUERY, "tenant-a")["query_hmac"]  # deterministic
    assert t1 != audit_mod.query_audit_fields(QUERY + " ", "tenant-a")["query_hmac"]
    assert len(t1) == 32

    def boom(**kw):
        raise RuntimeError("no session")

    monkeypatch.setattr("omem.backends.pg_session.resolve_pg_session", boom)
    with caplog.at_level("WARNING"):
        t2 = audit_mod.query_audit_fields(QUERY, "tenant-a")["query_hmac"]
    assert "could not resolve org" in caplog.text
    assert t2 == t1  # no org configured in this env, so the fallback "" yields the same tag
