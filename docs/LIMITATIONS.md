# What OMem does not do

Plain limits for architects and compliance reviewers.

## Positioning

- OMem is the audit, governance, and state-rollback layer. It is not a
  hit-rate competitor to Mem0, Zep, or a vector database.
- Local `add` / `remember` stores what you wrote. It does not run an LLM
  extractor. Latency ratios against extract-on-write systems are not
  comparisons of the same operation.
- Diligence retrieval suites under `distribution/` (LongMemEval, LoCoMo,
  STATE-Bench, KV probes) are optional lab artifacts. They are not the
  product claim and are not quoted on the README.

## Governance boundaries

- Application-level namespace isolation tests are not a Postgres row-level
  security proof. Live RLS for `omem_app` is operator evidence in omem-cloud
  (`make rls-proof`).
- `OMem.clear(namespace=...)`, `delete` and governance `delete_scope` now delete rows from the
  SQLite backend (tests: `tests/test_clear_namespace_durable.py`, `tests/test_erasure_durable.py`).
  The Postgres backend implements the same method but is untested here. Retention eviction now hard-deletes (fix/retention-hard-delete), and backups, WAL files and audit/provenance history are not
  scrubbed. Do not treat this as a complete erasure guarantee.
- Setting `OMEM_ENCRYPTION_KEY` enables AES-256-GCM at rest. Without that key,
  content is not field-encrypted.
- Right-to-erasure workflows depend on retention / deletion policy
  configuration and on operators actually running them. Exporting the audit
  trail does not by itself delete source systems outside OMem.

## Reliability

- Crash-resume smoke tests are not a failure rate. The chaos suite reports a
  rate (`scripts/chaos_resume.py`, nightly CI). Treat unpublished rates as
  unproven.

## Cloud is not GA

OMem Cloud is a design-partner preview. It does not currently provide:

- multi-region high availability
- a load-test SLO gate on every commit
- key rotation as a product flow (operator procedure only)

See [`omem-cloud/PRODUCTION_READINESS.md`](../../omem-cloud/PRODUCTION_READINESS.md).

## Observability and Alpha surfaces

- HTTP OpenTelemetry in omem-os is not full auto-instrumentation. omem-cloud
  instruments some routes, not every route.
- The Python AST codebase index and the local dashboard are Alpha. They are
  not part of the enterprise audit pitch.

## Plaintext labels and query text

- Snapshot labels (`agent.snapshot(label=...)`) are stored in plaintext in provenance
  events and in in-memory trace events. **Do not put secrets or personal data in labels.**
- Durable audit no longer stores recall query text (it stores `query_len`, and a per-tenant
  HMAC tag only when `OMEM_TENANT_HMAC_KEY` is set). In-memory trace events still carry the
  first 80 characters of a recall query for the lifetime of the process.

## Ledger on Windows (experimental)

- The tamper-evident ledger is tested on Linux and macOS; Windows support is **experimental**.
- POSIX file modes do not exist on Windows, so the signing-key permission check cannot run there. The key
  loader therefore **refuses to load a key file on non-POSIX platforms unless
  `OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS=1`** is set (exact value `1`); with it set, the key loads with a loud
  warning and you must restrict the file to your user yourself. (An earlier version silently skipped the
  check on Windows; that was the unsafe default this replaces.) A real ACL check is tracked in #22.
- `omem ledger keygen` on Windows warns that the file is not access-restricted.
- Chain-conflict retries are configurable (`OMEM_LEDGER_APPEND_RETRIES`, default 32) with jittered
  exponential backoff; exhausting them raises `LedgerError` (fail closed; the chain is never forked).
