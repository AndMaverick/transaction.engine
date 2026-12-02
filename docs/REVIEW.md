# Independent engineering review (Round IV)

## Scope and method

Reviewer: an agent that did not build this repository. Assignment from `ROUND4.md` section 4: financial correctness and HTTP security; no new financial features, payment integrations or storage changes. The implementation was read as unfamiliar software (`api.py`, `engine.py`, `ledger.py`, `txn.py`, `state.py`, `store.py`, `wal.py`, `integrity.py`, `settlement.py`, `disputes.py`, `routing.py`, `risk.py`, `reconcile.py`, `money.py`, `authz.py`, `cli.py`) and attacked with raw-socket HTTP probes, library-level probes and a 32-thread idempotency and 40-thread double-spend probe. Each defect below was reproduced before any change; a failing regression test was written first (11 of 13 library tests and 34 of 38 framing tests failed on the baseline), then the smallest fix was made.

## Baseline commit

`3013dbc`. Existing suite on the baseline: 423 passed in 185 s (load average 3 to 4 on 2 shared CPUs).

## Confirmed defects and their correction

| Id | Severity | Cause and evidence | Fixed in | Regression tests |
|---|---|---|---|---|
| D-016 | high | Ambiguous request framing. A request with both `Content-Length` and `Transfer-Encoding` was framed by Content-Length and the encoding ignored; with two `Content-Length` headers the first won; an unsupported `Transfer-Encoding` with a `Content-Length` was accepted. The standard-library header parser also stops at the first malformed line (for example `Content-Length : 2`) and silently drops every later header, so a `Transfer-Encoding` behind it was invisible. Probe: `{}` plus an embedded `GET /healthz` was answered with two responses (422 then 200). Behind a proxy that frames differently this is request smuggling. | `196b43c` | `tests/test_http_framing.py` (21 ambiguous-framing cases, 4 routing-order cases) |
| D-017 | high | A request refused before its body was read (401, 404, 405, wrong Content-Type, any GET, DELETE or HEAD carrying a body) left the body in the socket; on a persistent connection it was parsed as the next request. Probe: an unauthenticated POST whose body was an authenticated `GET /v1/whoami` produced 401 then a 200 for the smuggled request. | `196b43c` | `tests/test_http_framing.py` (8 cases, large body, keep-alive preserved) |
| D-018 | medium | `Content-Length` was checked with `str.isdigit()`, which accepts non-ASCII digits (`int()` then raised) and a header of more than 4,300 digits (`int()` limit): HTTP 500 and a logged traceback instead of a client error. | `196b43c` | framing cases `content-length-unicode-digit`, `content-length-thousands-of-digits` |
| D-019 | low | A request target such as `http://[/` or more than 20 query fields raised `ValueError` from `urlsplit` or `parse_qs`: HTTP 500. | `196b43c` | `test_malformed_request_targets_are_client_errors_not_server_errors` |
| D-020 | high | Financial: a posted transfer whose dispute was lost (chargeback already returned the funds) could still be reversed, refunding the payer twice. Probe: payer 100,000, transfer 40,000, dispute lost (payer 100,000), reversal (payer 140,000, payee -40,000). Same for a reversal while the dispute was still open. The ledger stayed balanced, so the invariant checker did not flag it. | `bcda20b` | `test_review_round4.py` dispute tests (3) |
| D-021 | medium | Idempotency: a retry of an accepted submission re-ran the account-open checks first, so after the destination or source account was closed the retry returned `account_restricted` instead of the original transaction (and a changed body returned that error instead of `idempotency_key_reuse`). | `bcda20b` | 4 replay tests |
| D-022 | high | `MAX_MINOR` (10^18) was documented as the ceiling for any amount but was enforced only on the HTTP transfer path. Entry lines, holds and fee schedule fields were unbounded, so an organisation administrator could post twelve entries of 10^4299; the sum exceeded the interpreter's integer to text limit and `head()`, checkpoints and `verify` failed for the whole engine (with `--checkpoint-every` set, every later command then reported failure after committing). | `bcda20b` | 4 tests including the 12-entry poison pill |
| D-023 | low | A settlement report line without `amount` raised `KeyError` (HTTP 500). | `bcda20b` | `test_a_report_line_without_an_amount_is_a_validation_error` |
| D-024 | medium | An automatic checkpoint that failed (disk full) after a durable commit propagated out of the command, so a committed command was reported as failed. A failed checkpoint is now counted (`checkpoint_failures`), logged, and retried after another `checkpoint_every` events. | `bcda20b` | `test_a_failed_automatic_checkpoint_does_not_fail_the_command_that_triggered_it` |
| D-025 | low | `\d` in the amount, rate and date patterns matched digits of other scripts; the rate text was journalled as sent. | `ba4ee20` | `test_amounts_and_rates_accept_ascii_digits_only` |

HTTP status for framing errors stays 422 with `validation_error` (the existing contract); the connection is closed and `Connection: close` is sent.

## Examined and found sound (evidence in the probes and existing tests)

- Conservation per currency, unbalanced entries, reversal mirroring, period close, FX entries: `apply` re-checks every entry independently of the planner; `integrity.invariants` agrees after every probe.
- Idempotency under concurrency: 32 threads, one key, mixed bodies: 1 new, 5 duplicates, 26 `idempotency_key_reuse`, one transaction. Double spend: 40 threads spending 100.00 from 1,000.00: 9 posted, 31 failed, balances exact, invariants empty.
- Tenant isolation: every lookup is keyed `org/id`; a foreign organisation answers 404; `events`, `audit` and `state-at` filter by organisation. No cross-tenant path found.
- Token handling: SHA-256 of the secret only, constant-time comparison, revoked, expired and disabled principals refused.
- Error leakage: unhandled errors return a request id only.
- Largest functions by decision points (`integrity.invariants` 62, `txn.normalise` 43, `reconcile.match` 30, `routing.validate_routing` 29, `settlement.apply_report` 25) were read for correctness. No defect was found in them beyond those above, and no refactor was made because none showed a demonstrable improvement.

## Findings not changed (documented)

| Id | Severity | Finding |
|---|---|---|
| F-1 | medium | `Engine.events`, `audit_trail`, `state_at` and `reconstruct_txn` scan the whole journal while holding the single commit lock, reachable by any `audit.read` principal. Cost grows with the journal; commits stall meanwhile. Known (`LIMITATIONS.md`); not measured here; fixing it needs a read path outside the lock, which is a storage change out of scope. |
| F-2 | low | The failed-authentication throttle is keyed by the TCP peer. Behind the recommended reverse proxy every client shares one key, so failures from one caller can lock out all callers for the window. Limit at the proxy and keep the throttle for direct exposure. |
| F-3 | low | Unauthenticated `/readyz` reports the global `head_seq`, which discloses overall write volume. |
| F-4 | low | Derived identifiers (`e-t-<hash>`, `h-t-<hash>`) are computable from an organisation and idempotency key; a privileged principal of the same organisation can pre-create a colliding entry or hold and make that key fail with 409. |
| F-5 | low | Thread per connection with no connection cap (known limitation). |
| F-6 | low | If an fsync fails after the record was written, the client sees 503 although the record may exist in the journal (outcome unknown); an idempotent retry returns the original. |

## Quality gates

| Gate | Result |
|---|---|
| Full suite (coverage run) | 479 passed, 0 failed, 438.8 s, load average 4 to 5 on 2 shared CPUs (423 baseline plus 56 new) |
| Coverage (coverage.py, branch, one full run) | 4,212 statements, 102 missed (97.6 percent); 1,370 branches, 88 partial; combined 97 percent; `docs/coverage-report.txt` |
| bandit 1.9.4 (`-r src`) | 0 high, 0 medium, 3 low (B311 `random.Random` in the simulated provider and synthetic data generator, never used for tokens, which use `secrets`) |
| ruff 0.16.9 | `src` has 25 findings under its default plus selected rules (unused imports and variables, style); none is a defect (the loop-variable warning in `processor.py` is a lambda called immediately). Not enforced and not changed. |
| mypy 2.3.1 | 64 errors in 9 files, nearly all `State` attributes created with `setattr`; the code base is not annotated and mypy is not a gate here. Not fixed. |
| pip-audit 2.x on `requirements.lock` | No known vulnerabilities (network available). The lock holds development tools only; runtime has no third-party dependencies. |
| Secret scan | No private keys, tokens, `.env` or database files tracked. |
| Quick start, documentation links, generated docs | `tests/test_quickstart.py` and `tests/test_docs.py` passed in the full run and again after the documentation edits. |

## Unexecuted checks

Docker image build, compose file, systemd unit and the GitHub Actions workflow (no container daemon or runner): inspected only, not validated. Benchmarks were not rerun (the commit path is unchanged; only request framing and four validation points changed), so benchmark figures are those of Round III. The extended kill test (`KILL_COUNT`), the thorough Hypothesis profile, the 4,000-example engine fuzz and the exhaustive bit-flip sweep were not rerun. No multi-process, TLS or slow-client test was performed.

## Accepted architectural limitations

Single node and single writer; whole state in memory; one commit lock; no TLS or encryption at rest; journal tail deletion undetectable without an external head hash; simulated providers only. See `LIMITATIONS.md`.
