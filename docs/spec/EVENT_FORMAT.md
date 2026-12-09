# OMem run-event format v2 (tamper-evident ledger)

Status: **draft, implemented in `omem/ledger/`**. Passes local tests only; not independently reviewed.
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
         idempotency_key, payload, payload_ref, payload_hash, prev_hash, signer_id, key_id }
event_hash = hex( SHA-256( "omem.event.v2\0" || JCS(view) ) )
```

`ts_us` = integer microseconds (`round(timestamp * 1e6)`). `event_hash` and `signature` are not part of `view`.
`payload_ref`, if set, MUST be accompanied by `payload_hash`, a commitment to the referenced content
(`SHA-256("omem.payload.v2\0" || content)` is the recommended form).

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
  `"omem.head.v2\0" || run_id \0 seq \0 event_hash`. The reference writer saves a head every 100 events or
  60 s, whichever first (checked at append time, no background thread), and at seal.
  Heads are small, self-describing records intended to be copied to an **external witness**
  (e.g. omem-cloud). Heads in the same database only catch partial attacks.
* **`run_sealed`** is a final event with payload `{final_seq}`. No event may follow it.

`omem verify` returns one of:

| state | meaning |
|---|---|
| `VALID_SEALED` | chain valid AND (final event is a `run_sealed` whose signature verifies under the supplied pubkey, OR the final `event_hash` equals `--expect-head`) |
| `VALID_UNSEALED` | chain valid, but **tail truncation is undetectable** (e.g. crashed run, or no pubkey / no witness) |
| `BROKEN` | any hash, link, sequence, signature, head or downgrade failure |
| `UNCHAINED` | only legacy v1 events: nothing was verified |

`--require-sealed` makes anything but `VALID_SEALED` exit 1. `UNCHAINED` and `BROKEN` always exit 1.

## 6. v1 -> v2 bridge

Runs written before the ledger have v1 events (no hashes). When the first v2 event is appended to such a run,
its `prev_hash` is `SHA-256("omem.bridge.v2\0" || genesis ":" count ":" digest(v1_1),...)`, where each digest is
`SHA-256("omem.legacy.v1\0" || json.dumps(event.to_dict(), sort_keys, compact, default=str))`.

* **Proves:** the v1 events existed in exactly this form when the bridge was written, and any later edit,
  deletion or reordering of them is detected.
* **Does NOT prove:** that v1 events were authentic, unmodified or complete *before* the bridge was written;
  who wrote them; or when. The digest encoding is Python-specific, not portable.
* v1 events after a v2 event are a downgrade and report `BROKEN`.

## 7. Known limits

Integrity of a log vs. an attacker with full write access to log, heads and keys is not provided without an
external witness or pinned public key. Signing keys are local files in this phase; agent identity, delegation
and key rotation are out of scope here.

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
JCS(view) = {"actor":"system","causation_id":null,"correlation_id":null,"event_id":"evt_1","idempotency_key":null,"key_id":"d99a2c5043748891","payload":{"goal":"x","n":1.5,"u":"é"},"payload_hash":null,"payload_ref":null,"prev_hash":"ba822c8f0ae60001c8495c42c5c739ccf555605926376c752b6f7c67069c9474","run_id":"run_vec","sequence":1,"signer_id":"key:d99a2c5043748891","ts_us":1700000000500000,"type":"run_started","v":2}
event_hash  = d06770e9eed4edcb588232de2fae7e746b0f46822e58d4b1798334cb153a3bda
signature   = 0336902c8c315df76e83c711d07dedbf02353ce7ed3752eb3fbcf94924181cf812ef566af24a63e5f85b90009db097d7cbb09afa2bfa22209daff2059f481b07
```

Event 2 (`run_sealed`, actor `system`, timestamp 1700000001.0, payload `{"final_seq":1}`, `event_id=evt_2`):

```
event_hash  = 7b542530033d0968d7d201dcca2ce1bffd18185b3d40a71f16dd2b9a0d5a12c3
signature   = e7e89efc588a36f26b9debac6fac82cb92c4942fe40702f560145b472e6abf0a12bdb710e05be9114912efc93aa83017f271eb07722063480666830249f77103
head(run_vec, 2) signature = bda8b27bd8d311e7816ce75038272b4f0cdd7bfeef4d71555dcd524eb8a9e2d0c687c3bb6e6e8e7081770a4bf5dd106977d55236017ad51c765297fad090d708
```

RFC 8785 number vectors are in `tests/ledger/test_jcs.py`.
