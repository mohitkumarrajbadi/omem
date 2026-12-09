"""Event class is mandatory in v2, inside the hash, and tied to reserved type families."""
import dataclasses

import pytest

from omem.ledger.chain import (
    LedgerConfig,
    LedgerError,
    compute_event_hash,
    payload_content_tag,
    validate_v2_strict,
)
from omem.ledger.verify import verify_run
from omem.state import RunOS
from omem.state.exceptions import RunEventError
from omem.state.run_store import SQLiteRunStore
from omem.types import RunEvent, is_valid_run_event_type


def _os(tmp_path):
    return RunOS(store=SQLiteRunStore(str(tmp_path / "x.db")), ledger=LedgerConfig(org_id="o"))


def _ev(**kw):
    base = dict(event_id="e1", run_id="r", sequence=1, type="custom.x", timestamp=1.0, payload={},
                schema_version=2, prev_hash="0" * 64, event_class="evidence")
    base.update(kw)
    return RunEvent(**base)


def test_class_is_in_hash():
    a, b = _ev(event_class="evidence"), _ev(type="trace.x", event_class="telemetry")
    assert compute_event_hash(a) != compute_event_hash(_ev(event_class="evidence", payload={"a": 1}))
    assert compute_event_hash(a) != compute_event_hash(dataclasses.replace(b, type="custom.x"))


@pytest.mark.parametrize("cls", [None, "", "Evidence", "debug"])
def test_missing_or_unknown_class_rejected(cls):
    with pytest.raises(LedgerError):
        validate_v2_strict(_ev(event_class=cls))


def test_family_class_binding():
    validate_v2_strict(_ev(type="audit.add"))
    validate_v2_strict(_ev(type="prov.create"))
    validate_v2_strict(_ev(type="trace.recall", event_class="telemetry"))
    for bad in (_ev(type="audit.add", event_class="telemetry"), _ev(type="trace.recall"),
                _ev(type="custom.x", event_class="telemetry")):
        with pytest.raises(LedgerError):
            validate_v2_strict(bad)


def test_reserved_families_not_writable_by_public_api(tmp_path):
    r = _os(tmp_path)
    rid = r.start_run("g").run_id
    for t in ("audit.add", "prov.create", "trace.recall"):
        assert not is_valid_run_event_type(t)
        with pytest.raises(RunEventError):
            r.record_event(rid, t, {})
    assert is_valid_run_event_type("audit.add", first_party=True)
    assert not is_valid_run_event_type("audit.", first_party=True)
    assert not is_valid_run_event_type("other.add", first_party=True)


def test_first_party_events_carry_class_and_verify(tmp_path):
    r = _os(tmp_path)
    rid = r.start_run("g").run_id
    a = r.record_event(rid, "audit.add", {"mref": "m"}, first_party=True)
    t = r.record_event(rid, "trace.recall", {"n": 1}, first_party=True)
    c = r.record_event(rid, "custom.note", {})
    assert (a.event_class, t.event_class, c.event_class) == ("evidence", "telemetry", "evidence")
    res = verify_run(r.list_events(rid), run_id=rid, org_id="o", namespace="default")
    assert res.state == "VALID_UNSEALED", res


def test_stripping_or_flipping_class_in_store_is_detected(tmp_path):
    r = _os(tmp_path)
    rid = r.start_run("g").run_id
    r.record_event(rid, "trace.recall", {"n": 1}, first_party=True)
    st = r._store
    st._conn.execute("UPDATE run_events SET event_class='evidence' WHERE type='trace.recall'")
    st._conn.commit()
    res = verify_run(r.list_events(rid), run_id=rid, org_id="o", namespace="default")
    assert res.state == "BROKEN", res


def test_payload_tag_is_keyed():
    k1, k2 = b"k" * 32, b"j" * 32
    assert payload_content_tag(k1, b"x") != payload_content_tag(k2, b"x")
    with pytest.raises(LedgerError):
        payload_content_tag(b"short", b"x")
    import hashlib
    assert payload_content_tag(k1, b"x") != hashlib.sha256(b"omem.payload.v2\0x").hexdigest()
