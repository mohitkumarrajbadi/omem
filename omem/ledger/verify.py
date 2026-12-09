"""Run-chain verification.  Pure function over events; no I/O."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from .chain import (
    SCHEMA_V2,
    LedgerError,
    bridge_hash,
    checked_event_hash,
    genesis_hash,
)

VALID_ANCHORED = "VALID_ANCHORED"  # anchor = "seal" | "expected_head"
VALID_UNSEALED = "VALID_UNSEALED"
BROKEN = "BROKEN"
UNCHAINED = "UNCHAINED"  # no v2 events at all: nothing to verify


@dataclass
class VerifyResult:
    state: str
    run_id: str
    events: int = 0
    v1_prefix: int = 0
    last_seq: int = 0
    last_hash: Optional[str] = None
    signatures: str = "absent"  # absent | unverified | verified
    anchor: Optional[str] = None  # seal | expected_head
    heads_checked: int = 0
    head_coverage_seq: int = 0
    errors: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)

    @property
    def ok(self) -> bool:
        return self.state in (VALID_ANCHORED, VALID_UNSEALED)


def verify_run(
    events: Sequence[Any],
    *,
    run_id: str,
    org_id: str,
    namespace: str,
    pubkey: Optional[bytes] = None,
    expect_head: Optional[str] = None,
    heads: Optional[Sequence[Dict[str, Any]]] = None,
    ledger_meta: Optional[Dict[str, Any]] = None,
) -> VerifyResult:
    res = VerifyResult(state=BROKEN, run_id=run_id, events=len(events))

    def fail(seq: int, code: str, msg: str) -> None:
        res.errors.append({"seq": seq, "code": code, "msg": msg})

    evs = list(events)
    chain_evidence = bool(ledger_meta) or bool(heads)  # ledger metadata/heads prove a chain existed
    if not evs:
        if chain_evidence:
            fail(0, "CHAIN_ERASED", "ledger metadata or heads exist but no events remain")
            return res
        res.state = UNCHAINED
        res.warnings.append("run has no events")
        return res

    # sequence continuity 1..n (detects deletion, duplicates, gaps)
    for i, e in enumerate(evs, start=1):
        if e.run_id != run_id:
            fail(e.sequence, "RUN_MISMATCH", "event belongs to run %r" % e.run_id)
        if e.sequence != i:
            fail(e.sequence, "SEQ_GAP", "expected sequence %d, found %d" % (i, e.sequence))
            break

    v1 = 0
    while v1 < len(evs) and evs[v1].schema_version < SCHEMA_V2:
        v1 += 1
    res.v1_prefix = v1
    for e in evs[:v1]:
        if any(getattr(e, a, None) for a in ("prev_hash", "event_hash", "signature", "payload_hash", "signer_id", "key_id", "event_class")):
            fail(e.sequence, "V1_WITH_CHAIN_FIELDS", "event labelled v1 carries chain fields: relabelled or downgraded")
    if res.errors:
        return res
    if v1 == len(evs):
        if chain_evidence:
            fail(0, "CHAIN_ERASED", "ledger metadata or heads exist but no v2 events remain")
            return res
        res.state = UNCHAINED
        res.warnings.append("legacy (v1) events carry no hashes: nothing to verify")
        return res

    gen = genesis_hash(org_id, namespace, run_id)
    expected_prev = gen if v1 == 0 else bridge_hash(gen, evs[:v1])
    from . import sign as _sign

    key_id = None
    if pubkey is not None:
        key_id = _sign.key_id_for(pubkey)
    sig_seen = 0
    sig_ok = 0
    prev_ev = None
    for e in evs[v1:]:
        if e.schema_version < SCHEMA_V2:
            fail(e.sequence, "DOWNGRADE", "v1 event after chained events")
            break
        if prev_ev is not None and prev_ev.type == "run_sealed":
            fail(e.sequence, "EVENT_AFTER_SEAL", "event follows run_sealed")
        if e.prev_hash != expected_prev:
            fail(e.sequence, "PREV_HASH", "prev_hash does not match the preceding event")
        try:
            h = checked_event_hash(e)
        except LedgerError as exc:
            fail(e.sequence, "NOT_CANONICAL", str(exc))
            h = None
        if h is not None and e.event_hash != h:
            fail(e.sequence, "EVENT_HASH", "event_hash does not match event content")
        if e.signature:
            sig_seen += 1
        if pubkey is not None:
            if not e.signature:
                fail(e.sequence, "SIG_MISSING", "event is unsigned")
            elif e.key_id != key_id:
                fail(e.sequence, "KEY_ID", "key_id does not match the supplied public key")
            elif h is None or not _sign.verify_event_signature(pubkey, e.event_hash, e.signature):
                fail(e.sequence, "SIG_INVALID", "signature does not verify")
            else:
                sig_ok += 1
        # next link is the *claimed* hash so one edit yields one error, not a cascade
        expected_prev = e.event_hash
        prev_ev = e

    last = evs[-1]
    res.last_seq = last.sequence
    res.last_hash = last.event_hash
    if pubkey is not None:
        res.signatures = "verified" if sig_ok == len(evs) - v1 else "absent" if not sig_seen else "unverified"
    elif sig_seen:
        res.signatures = "unverified"
        res.warnings.append("events are signed but no --pubkey was supplied: signatures NOT checked")

    # in-store heads (witness material)
    by_seq = {e.sequence: e for e in evs}
    for hd in heads or []:
        res.heads_checked += 1
        seq = int(hd["seq"])
        ev = by_seq.get(seq)
        if ev is None:
            fail(seq, "HEAD_TRUNCATED", "head at seq %d but run ends at %d" % (seq, last.sequence))
            continue
        if ev.event_hash != hd["event_hash"]:
            fail(seq, "HEAD_MISMATCH", "head hash differs from event hash at that sequence")
            continue
        if pubkey is not None:
            if not hd.get("signature") or not _sign.verify_head_signature(
                pubkey, run_id, seq, hd["event_hash"], hd["signature"]
            ):
                fail(seq, "HEAD_SIG", "head signature missing or invalid")
                continue
        res.head_coverage_seq = max(res.head_coverage_seq, seq)

    if expect_head:
        match = [e for e in evs if e.event_hash == expect_head]
        if not match:
            fail(0, "EXPECT_HEAD", "expected head hash not present: tail truncated or history rewritten")
        elif match[0].sequence == last.sequence:
            res.anchor = "expected_head"
        else:
            res.warnings.append(
                "expected head found at seq %d but run continues to %d: tail unanchored"
                % (match[0].sequence, last.sequence)
            )

    if res.errors:
        res.state = BROKEN
        return res

    if (
        last.type == "run_sealed"
        and last.signature
        and pubkey is not None
        and (last.payload or {}).get("final_seq") == last.sequence - 1
    ):
        res.anchor = res.anchor or "seal"
    elif last.type == "run_sealed":
        res.warnings.append("run_sealed present but not signature-verified (no --pubkey or unsigned): treated as unsealed")

    res.state = VALID_ANCHORED if res.anchor else VALID_UNSEALED
    if res.state == VALID_UNSEALED:
        res.warnings.append("tail truncation is undetectable without a verified seal or --expect-head")
    return res
