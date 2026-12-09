# OMem run-event format v2 (tamper-evident ledger)

Status: **v2 FROZEN (2026-12-09)**: any change to the hashed view, domain strings, message formats or vectors requires a new format version (v3). Implemented in `omem/ledger/`. One independent attack review (two rounds) found issues that were fixed and re-confirmed; this is NOT an audit or a certification. Vectors in section 8 were also checked with an independent script using only this text, `hashlib` and `cryptography`.
Normative words: MUST / SHOULD as in RFC 2119.

**Enabling:** the ledger is opt-in. Set `OMEM_LEDGER=1` (and optionally `OMEM_LEDGER_KEY_FILE`, mode 0600).
Without it, events are written as v1 (unchained) and `omem verify` reports `UNCHAINED`.

## 1. Canonical form

All hashed JSON is canonicalized with **RFC 8785 (JCS)**, UTF-8 encoded.

* Object keys sort by UTF-16 code units (not code points).
* Floats use ECMAScript `Number::toString` formatting; `-0` is `0`; NaN/Infinity MUST be rejected.
* Integers with magnitude above 2^53 - 1 MUST be rejected (encode large integers as strings).
* v2 payloads are **strict**: only `object` (string keys), `array`, `string`, `number`, `bool`, `null`.
  No `default=str`, datetimes, bytes, sets or tuples. A writer that cannot canonicalize an event MUST NOT append it.

## 2. Event hash

```
view = { v:2, event_id, run_id, sequence, type, actor, ts_us, causation_id, correlation_id,
         idempotency_key, payload, payload_ref, payload_hash, prev_hash, signer_id, key_id, class }
event_hash = hex( SHA-256( "omem.event.v2\0" || JCS(view) ) )
```

`ts_us` = integer microseconds (`round(timestamp * 1e6)`). `event_hash` and `signature` are not part of `view`.
`payload_ref`, if set, MUST be accompanied by `payload_hash`, a commitment to the referenced content.
The commitment MUST be **tenant-keyed**: `HMAC-SHA256(tenant_key, "omem.payload.v2\0" || content)`.
An unkeyed hash of guessable content is a fingerprint (anyone can confirm a guess) and is NOT recommended.
The verifier cannot check the commitment without the tenant key and does not fetch referenced content.

## 3. Chain

`sequence` starts at 1 and increases by exactly 1. `prev_hash` of sequence 1 is the genesis hash:

```
genesis = hex( SHA-256( "omem.genesis.v2\0" || JCS({org_id, namespace, run_id}) ) )
```

Binding org and namespace stops a chain being replayed under another tenant or run.
Every later event's `prev_hash` is the previous event's `event_hash`.
Appends MUST be atomic with respect to the chain head: read head, check
`sequence == head+1` and `prev_hash == head.event_hash`, insert, in one transaction.
A store MUST reject a violating append (fail closed). The reference SQLite store uses `BEGIN IMMEDIATE`
plus `UNIQUE(run_id, sequence)`.

## 4. Signatures (optional; requires `cryptography`)

Ed25519 over `"omem.sig.v2\0" || raw(event_hash)`. `key_id = hex(SHA-256("omem.keyid.v2\0" || pubkey))[:16]`;
`signer_id` is a free-form identity string (reference writer: `key:<key_id>`). Both are inside the hashed view,
so swapping them changes `event_hash`.

**Trust model.** A verifier MUST obtain the public key out of band (`omem verify --pubkey`). A key stored
next to the log proves only internal consistency: anyone who can rewrite the log can also rewrite the key.

## 5. Heads, seals, and what verification reports

* **Head** `{run_id, seq, event_hash, key_id, signature, ts}`; `signature` is Ed25519 over
  `"omem.head.v2\0" || JCS({"event_hash":..., "run_id":..., "seq":...})` (JCS, not delimiter-joined, so no run_id can alias another field split). The reference writer saves a head every 100 events or
  60 s, whichever first (checked at append time, no background thread), and at seal.
  Heads are small, self-describing records intended to be copied to an **external witness**
  (e.g. omem-cloud). Heads in the same database only catch partial attacks.
* **`run_sealed`** is a final event with payload `{final_seq}`. No event may follow it.

`omem verify` returns one of:

| state | meaning |
|---|---|
| `VALID_ANCHORED` | chain valid AND the tail is anchored: `anchor=seal` (final event is a `run_sealed` whose signature verifies under the supplied pubkey) OR `anchor=expected_head` (final `event_hash` equals `--expect-head`) |
| `VALID_UNSEALED` | chain valid, but **tail truncation is undetectable** (e.g. crashed run, or no pubkey / no witness) |
| `BROKEN` | any hash, link, sequence, signature, head or downgrade failure; also `CHAIN_ERASED` (ledger metadata or heads exist but no v2 events remain) and `V1_WITH_CHAIN_FIELDS` (a row labelled v1 carries hash/signature/class fields) |
| `UNCHAINED` | only legacy v1 events: nothing was verified |

`--require-anchored` (alias `--require-sealed`) makes anything but `VALID_ANCHORED` exit 1. `UNCHAINED` and `BROKEN` always exit 1.

## 6. v1 -> v2 bridge

Runs written before the ledger have v1 events (no hashes). When the first v2 event is appended to such a run,
its `prev_hash` is `SHA-256("omem.bridge.v2\0" || genesis ":" count ":" digest(v1_1),...)`, where each digest is
`SHA-256("omem.legacy.v1\0" || json.dumps(event.to_dict(), sort_keys, compact, default=str))`.

* **Proves:** the v1 events existed in exactly this form when the bridge was written, and any later edit,
  deletion or reordering of them is detected.
* **Does NOT prove:** that v1 events were authentic, unmodified or complete *before* the bridge was written;
  who wrote them; or when. The digest encoding is Python-specific, not portable.
* v1 events after a v2 event are a downgrade and report `BROKEN`.

## 7. Known limits (read before relying on this)

What a passing `omem verify` does **not** establish:

1. **Tail truncation** is invisible without an anchor: a verified `run_sealed`, `--expect-head`, or a signed head that lies beyond the cut. A crashed run is never sealed.
2. **A writer with full write access** to the events, the heads table and the signing key (or an attacker who can re-sign with a key *you did not pin*) can rewrite history undetectably. Protection requires a public key obtained out of band (`--pubkey`) **or** a head held by an external witness. Heads stored in the same database are not a witness.
3. **Heads are written at append time** (every N events / T seconds, plus seal); there is no background timer, so an idle run has no fresh head.
4. **Unsigned chains** prove internal consistency only. Without signatures anyone able to rewrite the log can recompute every hash.
5. **No trusted time.** `ts_us` is the writer's clock; the ledger proves order, not when.
6. **No confidentiality.** Payloads are stored in clear. Hashes of `payload_ref` content are commitments; the verifier does not fetch or check the referenced content.
7. **v1 bridge** limits are in section 6. The legacy digest encoding is Python-specific.
8. **Key management is minimal.** Keys are local 0600 files (POSIX permission check only). No rotation, revocation, HSM or multi-signer support. Public spec seeds (`00..1f`, `07*32`, `09*32`, all-zero, all-ff) are refused as signing keys unless `OMEM_LEDGER_ALLOW_TEST_KEYS=1`; this is a guard, not a security boundary.
9. **Tenancy:** `org_id` is taken from `OMEM_ORG_ID` (default `local`) or `LedgerConfig`; omem-cloud does not yet set it per tenant, so the org binding in the genesis hash is only as meaningful as that configuration.
10. **Auto-seal** (on `complete_run` / `fail_run`, when the ledger is on) makes a run terminal: later events, including `resume_run` on a failed run, are refused. Disable with `OMEM_LEDGER_AUTOSEAL=0`.
11. **Scope:** only the SQLite and in-memory stores are implemented and tested. Other stores must pass `tests/conformance`. Not independently audited; passes local tests only.
12. **Read-only verification** uses SQLite `mode=ro` (or `immutable=1` when no `-wal` exists). With a live WAL SQLite may maintain the `-shm` index file; the main database and WAL are not modified. `immutable=1` must not be used against a database that is being written concurrently.
13. **Benign crash vs erasure:** ledger metadata is created just before a run's first event (separate transactions). A crash in that window leaves metadata with zero events, which `verify` reports as `BROKEN` (`CHAIN_ERASED`); it cannot be told apart from deletion of every event. Fail-closed by design.
14. **Total erasure is invisible without a witness:** if an attacker removes a run's events, `ledger_meta` AND all heads, `verify` reports `UNCHAINED` (exit 1, nothing to anchor). Only an external witness (heads/`--expect-head` held elsewhere) detects this.

## 7b. First-party-only types and `actor`

Event types `run_started`, `run_resumed`, `run_crashed`, `run_completed`, `run_sealed`, `checkpoint`,
`fork_created`, `approval_requested`, `approval_granted` (and any `run_*` / `approval_*`) are written only by
OMem internals (`first_party`); the public append path refuses them so a caller cannot forge lifecycle,
seal or approval events. `actor` is unauthenticated free text: it is inside the hash but nothing proves who
set it. Only `signer_id`/`key_id` + a verified signature attribute an event, and only to the key holder.
Whether a resume is modelled as a *fork from the sealed head* (instead of appending to a sealed run) is
an open design question (see `PIVOT_STATE.md`).

## 7a. Event class (mandatory in v2)

Every v2 event carries `class` inside the hashed view: `"evidence"` or `"telemetry"`. A missing or other
value is rejected by the writer and reported BROKEN by the verifier. Reserved first-party type families
`audit.*` and `prov.*` MUST be `evidence`; `trace.*` MUST be `telemetry`; every other type
(core types and `custom.*`) MUST be `evidence`. Reserved families are writable only by OMem internals,
never through public APIs. Evidence is never sampled; telemetry is lower assurance and may be sampled.

## 8. Test vectors

Signer seed = bytes `00 01 ... 1f`.

```
public_key  = 03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8
key_id      = d99a2c5043748891
genesis(org-test, default, run_vec) = ba822c8f0ae60001c8495c42c5c739ccf555605926376c752b6f7c67069c9474
```

Event 1 (`run_started`, actor `system`, timestamp 1700000000.5, payload `{"goal":"x","n":1.5,"u":"é"}`,
`event_id=evt_1`, `signer_id=key:d99a2c5043748891`):

```
JCS(view) = {"actor":"system","causation_id":null,"class":"evidence","correlation_id":null,"event_id":"evt_1","idempotency_key":null,"key_id":"d99a2c5043748891","payload":{"goal":"x","n":1.5,"u":"é"},"payload_hash":null,"payload_ref":null,"prev_hash":"ba822c8f0ae60001c8495c42c5c739ccf555605926376c752b6f7c67069c9474","run_id":"run_vec","sequence":1,"signer_id":"key:d99a2c5043748891","ts_us":1700000000500000,"type":"run_started","v":2}
event_hash  = 0e4eb2b9ef619443777aacf5a661243f33b16a72f6dd9a7403b52b56f4c43495
signature   = 1755cc8a313d9c5eedfb80d8c889e6eed9cb3b81e27865c80afa94c996eb170e68e3641c2f49dbcece50387255cb200efa991bc4d297e023a50db763e4ce410b
```

Event 2 (`run_sealed`, actor `system`, timestamp 1700000001.0, payload `{"final_seq":1}`, `event_id=evt_2`):

```
event_hash  = 9621ad16ab8fee5c0fe3ad3ce2442bf392b6d18466939569a4a94a10a6dd862c
signature   = 045cccf362c49542a0717a7b4dcdd8bb287e090964e6033571e9369847ba705f8b38cee25ca7de7cec8805a9f12dad94149bae870591e1166294d9294d885d03
head(run_vec, 2) signature = befde605392671ad0aa9be256e7053db0da59c268b5dbe4ddfd9334cbb963793e90eac1679be058db7b391c04807e25c32d877e75a55c096984171aa633dd907
```

RFC 8785 number vectors are in `tests/ledger/test_jcs.py`.
