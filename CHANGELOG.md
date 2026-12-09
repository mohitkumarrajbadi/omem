# Changelog

All notable changes to OMem will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **Naming:** PyPI package **`omem-os`**, import **`omem`**, CLI **`omem`**.
> See [docs/guides/VERSIONING.md](./docs/guides/VERSIONING.md).

## [Unreleased]

### Security

- **Ledger signing keys on non-POSIX platforms (Windows):** loading a key file now requires
  `OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS=1` (loud warning), because file permissions cannot be verified there.
  Windows key support is experimental. Chain-conflict retries are configurable (`OMEM_LEDGER_APPEND_RETRIES`,
  default 32) with jittered backoff.

- **Audit no longer stores recall query text.** New `recall` audit rows carry `query_len` and, only
  when `OMEM_TENANT_HMAC_KEY` is set, a per-tenant `query_hmac` tag. **Existing `audit.db` files may
  still contain plaintext recall queries** (the old `query` field, first 200 characters) from earlier
  versions; they are not rewritten. Until a scrub exists, treat old `audit.db` files and their backups
  as containing user text. Proposed (not yet implemented): `omem audit scrub --db FILE [--dry-run]`
  that backs up the file, removes the `query` key from `recall` rows' `extra` JSON, runs `VACUUM`, and
  reports the row count (`VACUUM` plus deleting WAL/backups is needed to remove bytes from disk).
- Snapshot labels and in-memory trace queries remain plaintext (see `docs/LIMITATIONS.md`).

### Fixed

- **Semantic dedup is now namespace-scoped.** Previously, adding text to namespace B that was
  near-identical to a memory in namespace A returned A's id and stored nothing in B (and revealed
  that A held similar content). Dedup now only matches memories in the same namespace.
  **Limit:** the matcher inspects the 32 nearest candidates across all namespaces; in an index
  dominated by other namespaces' near-identical content, a same-namespace duplicate outside the top 32
  can be missed and stored as a new memory (a duplicate, never data loss).
- **Id collisions no longer drop memories.** An id hit now compares full content and namespace; a
  different memory gets a deterministic collision-free id and a warning/`id_collision` metric.
  Known, not fixed: dedup does not distinguish orgs inside one shared engine.

### Changed

- **Branching** — open-source workflow is now `feat/*` → PR → **`main`**
  (tags from `main`). Legacy `dev` / `staging` are not PR targets.

### Added

- **Tamper-evident run ledger (opt-in)** — set `OMEM_LEDGER=1` to write
  hash-chained (SHA-256, RFC 8785) run events, optionally Ed25519-signed via the
  `secure` extra (`OMEM_LEDGER_KEY_FILE`, must be mode 0600). New `omem verify`
  (read-only; `VALID_ANCHORED` / `VALID_UNSEALED` / `BROKEN` / `UNCHAINED`),
  `omem ledger keygen`, `omem run seal`. Format: `docs/spec/EVENT_FORMAT.md`.
  v2 payloads are strict (no non-JSON values, ints above 2^53, or `payload_ref`
  without `payload_hash`). **The default will flip to on after Phase 2; this
  entry will be updated then.** Schema change is additive (nullable columns).
- **One-line installers** — `scripts/install.sh` (Mac/Linux) and
  `scripts/install.ps1` (Windows); `OMEM_PURE_PYTHON=1` skips flaky Rust
  sdist builds. Docs: `docs/guides/INSTALL.md`.
- **MCP working mode** — `manual` | `auto` | `all` via `omem serve --mode`,
  `working_mode` tool, `OMEM_MCP_MODE`, and Console → MCP. Default `auto`
  instructs agents to remember/snapshot without waiting to be asked.
  Also: MCP `snapshot` / `list_snapshots` / `rollback` tools.
- Versioning / branching / release guides (`docs/guides/VERSIONING.md`, `RELEASING.md`)

---

## [0.0.3] - 2026-10-07

Tech-preview Agent State cut. Install: `pip install omem-os==0.0.3`.

### Added

- **Run / RunEvent layer** — durable event history dual-written with live
  `StatePayload` checkpoints (`omem/state/run_store.py`, `runs.py`)
- **`AgentState` run APIs** — `start_run`, `resume_run`, `record_event`,
  `fork_run`, `inspect_events`, lease/crash inference
- **CLI** — `omem run`, `omem replay`, `omem fork`, `omem diff`,
  `omem demo kill-resume` (primary demo)
- LangGraph dual-write helper + `DurableLoop` custom-loop helper
- Kill-resume demo script and partner-facing pitch notes
- Six-layer product architecture (`memory`, `state`, `context`, `knowledge`,
  `observe`, `governance`) and cross-cutting `provenance` / `runtime`
- CI: public pytest failure annotations; Windows SQLite close hygiene

### Changed

- Default CLI demo is kill-resume (poison-recovery still available)
- Publish workflow: reliable wheel matrix (Linux x86_64, macOS universal2,
  Windows AMD64); tag-push triggers PyPI Trusted Publisher
- **Breaking (import paths):** legacy shims removed — update before upgrading:
  - `omem.org` → `omem.memory.org`
  - `omem.security` → `omem.governance`
  - `omem.codebase` → `omem.knowledge.codebase`
  - `omem.viz` → `omem.observe.dashboard`
  - `omem.classify` → `omem.core.brain.classify`

### Removed

- Commercial cloud package from this repo (lives in `omem-cloud`)
- Legacy `omem/org/`, `omem/security/`, `omem/codebase/`, `omem/viz/` packages

### Fixed

- Python 3.9 typing in codebase retriever
- Windows file-lock failures in persistence / kill-resume tests
- Ruff / CLI help test drift blocking CI

### Notes

- Package name remains **`omem-os`** (not `omem-oss`)
- Cloud API previews live in sibling `omem-cloud`; not part of this wheel

[0.0.3]: https://github.com/mohitkumarrajbadi/omem/releases/tag/v0.0.3

---

## [0.0.2] - 2026-05-23

GitHub release only (tag `v0.0.2`); not published to PyPI.

### Fixed

- Python 3.13 wheel compilation via PyO3 forward-compatibility flag
- `setuptools-rust` added to `build-system.requires` (fixes cibuildwheel)
- Seamless `pip install`: auto-configured env vars, `mcp` included in core deps
- Deterministic audit-log tests; ruff lint cleanup

### Changed

- Standardized and alphabetized module imports across the codebase
- Test suite overhauled for correctness and coverage

[0.0.2]: https://github.com/mohitkumarrajbadi/omem/releases/tag/v0.0.2

---

## [0.0.1] - 2026-05-06

First public release on PyPI (`pip install omem-os`). Pre-alpha.

### Added

- `OMem.add()` — embedding, auto-classification, dedup, entity-graph sync, async persist
- `OMem.recall()` — hybrid RAG (vector + keyword + recency + importance) with Graph-RAG expansion
- `OMem.sleep()` — maintenance cycle: compress, forget, reflect, dream
- `OMem.inspect()` — per-memory score breakdown for retrieval debugging
- `OMem.reflect()`, `OMem.resolve_conflict()` (TMS), `OMem.entities()`, `OMem.stats()`
- SQLite backend (thread-safe WAL mode, zero configuration); PostgreSQL backend (beta)
- MCP server (`omem serve`) for Claude Desktop and Cursor
- CLI, web dashboard, Rust-accelerated scoring (PyO3 + Rayon)

[0.0.1]: https://pypi.org/project/omem-os/0.0.1/

---

## [1.0.0] - 2026-04-25 [YANKED]

Published to PyPI with an incorrect version number and yanked shortly after
(yank reason: "incorrect version, use 0.0.1"). No code from this upload is
current; it predates the 0.0.1 release. Listed here so the version history
has no silent gaps.

---

## Pre-release history (never published)

Earlier drafts of this changelog listed `0.1.0`, `0.7.0`, and `0.8.0`
milestones (February–May 2026, partly under the project's previous name,
`memx-ai`). Those version numbers were internal development milestones only —
none were tagged on GitHub or published to PyPI. Their features (Rust core,
hybrid scoring, MCP integration, truth maintenance, knowledge graph, namespace
isolation) shipped publicly in 0.0.1 and 0.0.2 above.
