# Changelog

Version 0.1.0 is the only version. This log is derived from the repository history (`git log`), which is the authoritative record; commit times are the author's clock. The product has had no release, no deployment and no users.

## Round V: evolution record and compatibility check (unreleased)

No product code changed. Added `docs/EVOLUTION.md`, `tests/test_compat_v1_checkpoint.py` and fixtures written by the schema 1 code at `a197947` (`tests/fixtures/v1_ckpt_*`, regenerated with `tests/fixtures/make_v1_ckpt.py`).

## Round IV: independent engineering review (unreleased, after `3013dbc`)

No financial features were added. Findings and evidence: `docs/REVIEW.md`.

- D-016, D-017, D-018, D-019: HTTP framing. Requests with both Content-Length and Transfer-Encoding, any Transfer-Encoding, repeated or non-ASCII-digit Content-Length, or header lines the parser would stop at are refused (422) and the connection closed. An unread, validated body of a refused request is drained, never parsed as the next request. Malformed targets and too many query fields are client errors.
- D-020: a transfer with an open or lost dispute can no longer be reversed (it refunded the payer twice).
- D-021: a retried submission no longer fails because an account it names was closed after the first attempt.
- D-022: line, hold and fee amounts are bounded by `MAX_MINOR`; before, a tenant could make checkpoints, `head()` and `verify` fail for everyone.
- D-023, D-024, D-025: report line without amount, failed automatic checkpoint after a durable commit, non-ASCII digits in amounts, rates and dates.
- Added `tests/test_http_framing.py` and `tests/test_review_round4.py` (56 test cases) and `docs/REVIEW.md`.

## Round III: verification, measurement and operational completeness (unreleased, after `ac3b89b`)

No financial features were added. Changes:

- Measured line and branch coverage with `coverage.py` and closed the gaps it showed in financial operations: settlement report outcomes never exercised before (return after part settlement, currency mismatch, ambiguous matches, exception resolution rules, requeue, report validation and redelivery), velocity amount limit, policy and routing validation, provider outcome handling in the processor (unregistered provider, unknown error outcome, lookup after repeated timeouts), hold expiry, FX with inverse rates, ledger and identity refusal paths (`tests/test_closure.py`).
- Added mutation tests of the invariant checker: 20 kinds of deliberate damage to a copy of live state, each of which `integrity.invariants` must name (`tests/test_invariants_detect.py`).
- Added tests of every way a checkpoint can be wrong, meaningless but checksum-valid records, restore and backup failure cleanup and atomic write failure (`tests/test_store_gaps.py`).
- Added tests of every `txe` subcommand (`tests/test_cli.py`), whole business flows over HTTP (`tests/test_api_flows.py`) and execution of the documented quick start (`tests/test_quickstart.py`).
- Fixed D-012: `txe audit` opened the journal for writing, which could truncate a torn tail and would race a live writer. It is now strictly read-only.
- Fixed D-013: generated error documentation showed the Python base class text for most error codes; each error class now has its own description.
- Fixed D-014: a checksum-valid journal record whose payload was a list of non-objects escaped recovery as a TypeError; recovery now refuses it with CorruptionError (found while writing `tests/test_store_gaps.py`).
- Fixed D-015 (test reliability, not a product defect): a statistical guard in `tests/test_fuzz.py` required at least 8 distinct rejection codes, but the count varies between runs; it now requires a margin below the observed minimum plus at least two business-rule refusals.
- Added a reproducible benchmark (`bench/bench.py`) that verifies the accounting invariants during and after every workload, and recorded results under `bench/results/`.
- Added `tools/measure.py`, `tools/gen_sbom.py`, `requirements.lock` (hashes), `sbom.cdx.json` (CycloneDX 1.5), `Dockerfile`, `deploy/docker-compose.yml`, `deploy/txe.service`, `.github/workflows/ci.yml`.
- Added the documentation set (`README.md`, `docs/`), thirteen ADRs, `DOSSIER.md`, and `tests/test_docs.py` which enforces generated-document freshness, link validity, absence of placeholders and em dashes, and absence of tool attribution.
- Enabled subprocess coverage collection in `pyproject.toml`.

## Round II (commits `54db114` to `ac3b89b`)

- Crash injection at every fault point of a full lifecycle workload (298 hits); backup and restore crash safety; power-loss simulation after every commit with six degradations of the unsynced tail.
- Real SIGKILL tests (random moments and 13 named boundaries) with recovery, verification and convergence checks.
- Real-thread concurrency tests, a deterministic interleaving explorer over 570 schedules with oracles, hypothesis ledger properties, a large seeded dataset test, command and HTTP fuzzing, journal mutation tests.
- Argument validation at the engine boundary (`argcheck.py`), atomic backup and restore, seeded synthetic credentials, generated reference documents.
- Fixed D-006 to D-011 (see `DOSSIER.md`).

## Round I (commits `c8020a2` to `f177a8d`)

- Ledger core: fixed-precision money and FX, segmented WAL with checksums, explicit state machines, event-sourced state with a hash chain, ledger operations, holds and reversals.
- Transaction processing: idempotent submission, risk policy, approvals, scheduling, expiry, payments through an outbox with simulated providers, settlement batches, reconciliation, exceptions, disputes, recovery verification, checkpoints.
- Schema version 2 (bounded overdraft limits) and the explicit migration from version 1.
- HTTP service, command line, synthetic data generator, security regression tests, stateful property tests.
- Fixed D-001 to D-005.
