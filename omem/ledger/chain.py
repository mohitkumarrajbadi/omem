"""Hash chain construction for OMem run events (event format v2).

Stdlib only.  See docs/spec/EVENT_FORMAT.md for the normative description.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .jcs import CanonicalizationError, canonical_bytes

EVENT_DOMAIN = b"omem.event.v2\x00"
GENESIS_DOMAIN = b"omem.genesis.v2\x00"
BRIDGE_DOMAIN = b"omem.bridge.v2\x00"
LEGACY_DOMAIN = b"omem.legacy.v1\x00"
PAYLOAD_DOMAIN = b"omem.payload.v2\x00"

SCHEMA_V2 = 2
EVENT_CLASSES = ("evidence", "telemetry")


class LedgerError(Exception):
    """Base class for ledger failures."""


class ChainConflictError(LedgerError):
    """Append rejected: sequence / prev_hash does not extend the current head."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ts_us(timestamp: float) -> int:
    """Wall-clock seconds -> integer microseconds (the hashed form)."""
    return int(round(timestamp * 1_000_000))


def canonical_timestamp(timestamp: float) -> float:
    """Snap a timestamp so ts_us(canonical) round-trips through storage."""
    return ts_us(timestamp) / 1_000_000


def genesis_hash(org_id: str, namespace: str, run_id: str) -> str:
    return sha256_hex(
        GENESIS_DOMAIN
        + canonical_bytes({"org_id": org_id, "namespace": namespace, "run_id": run_id})
    )


def payload_content_tag(tenant_key: bytes, content: bytes) -> str:
    """Tenant-keyed commitment to content referenced by ``payload_ref``.

    HMAC-SHA256(tenant_key, "omem.payload.v2\\0" || content). An UNKEYED hash of guessable
    content is a fingerprint (anyone can confirm a guess), so none is provided.
    """
    import hmac

    if len(tenant_key) < 16:
        raise LedgerError("tenant key must be at least 16 bytes")
    return hmac.new(tenant_key, PAYLOAD_DOMAIN + content, hashlib.sha256).hexdigest()


def legacy_digest(event: Any) -> str:
    """Digest of a v1 (unchained) event, used only for the v1 bridge.

    Python-specific encoding (json.dumps, sorted keys, default=str): it commits
    to the stored bytes of the legacy event, it is not a portable canonical form.
    """
    d = event.to_dict()
    s = json.dumps(d, sort_keys=True, separators=(",", ":"), default=str)
    return sha256_hex(LEGACY_DOMAIN + s.encode("utf-8"))


def bridge_hash(genesis: str, v1_events: List[Any]) -> str:
    """Start hash for a run whose first events were written before the ledger."""
    digests = ",".join(legacy_digest(e) for e in v1_events)
    return sha256_hex(
        BRIDGE_DOMAIN + ("%s:%d:%s" % (genesis, len(v1_events), digests)).encode("utf-8")
    )


def hashable_view(ev: Any) -> Dict[str, Any]:
    """The exact object whose canonical form is hashed (excludes event_hash/signature)."""
    return {
        "v": SCHEMA_V2,
        "event_id": ev.event_id,
        "run_id": ev.run_id,
        "sequence": ev.sequence,
        "type": ev.type,
        "actor": ev.actor,
        "ts_us": ts_us(ev.timestamp),
        "causation_id": ev.causation_id,
        "correlation_id": ev.correlation_id,
        "idempotency_key": ev.idempotency_key,
        "payload": ev.payload,
        "payload_ref": ev.payload_ref,
        "payload_hash": ev.payload_hash,
        "class": ev.event_class,
        "prev_hash": ev.prev_hash,
        "signer_id": ev.signer_id,
        "key_id": ev.key_id,
    }


def compute_event_hash(ev: Any) -> str:
    return sha256_hex(EVENT_DOMAIN + canonical_bytes(hashable_view(ev)))


def checked_event_hash(ev: Any) -> str:
    """Hash *ev*, raising LedgerError if it cannot be hashed reproducibly (v2 is strict)."""
    if ev.event_class not in EVENT_CLASSES:
        raise LedgerError("event class must be one of %s, got %r" % (EVENT_CLASSES, ev.event_class))
    from ..types import FIRST_PARTY_FAMILIES, first_party_family

    fam = first_party_family(ev.type)
    if fam and ev.event_class != FIRST_PARTY_FAMILIES[fam]:
        raise LedgerError("%s.* events must have class %r" % (fam, FIRST_PARTY_FAMILIES[fam]))
    if not fam and ev.event_class != "evidence":
        raise LedgerError("only trace.* events may be telemetry class")
    if ev.payload_ref and not ev.payload_hash:
        raise LedgerError("payload_ref requires payload_hash (commit to the referenced content)")
    try:
        return compute_event_hash(ev)
    except CanonicalizationError as exc:
        raise LedgerError("event not canonicalizable: %s" % exc)


def validate_v2_strict(ev: Any) -> None:
    """Raise LedgerError if *ev* cannot be hashed reproducibly (v2 is strict)."""
    checked_event_hash(ev)


@dataclass
class LedgerConfig:
    """Per-RunOS ledger settings."""

    enabled: bool = True
    org_id: str = "local"
    signer: Optional[Any] = None  # omem.ledger.sign.Ed25519Signer
    head_every_n: int = 100
    head_every_s: float = 60.0
    auto_seal: bool = True  # seal on complete_run/fail_run when the ledger is enabled
    append_retries: int = 32  # attempts per append when another writer extends the chain
    backoff_base_s: float = 0.002  # full-jitter exponential backoff between attempts
    backoff_cap_s: float = 0.05

    @classmethod
    def from_env(cls) -> "LedgerConfig":
        """Ledger is OPT-IN: set ``OMEM_LEDGER=1``. (Default flips after Phase 2.)"""
        on = os.environ.get("OMEM_LEDGER", "0").strip().lower() in ("1", "true", "on", "yes")
        cfg = cls(enabled=on, org_id=os.environ.get("OMEM_ORG_ID", "local"))
        if os.environ.get("OMEM_LEDGER_AUTOSEAL", "1").strip().lower() in ("0", "false", "off", "no"):
            cfg.auto_seal = False
        raw_retries = os.environ.get("OMEM_LEDGER_APPEND_RETRIES")
        if raw_retries:
            try:
                cfg.append_retries = max(1, int(raw_retries))
            except ValueError:
                pass  # keep the default; a typo must not disable retries
        key_file = os.environ.get("OMEM_LEDGER_KEY_FILE")
        if key_file and on:
            from .sign import Ed25519Signer

            cfg.signer = Ed25519Signer.from_file(key_file)
        return cfg
