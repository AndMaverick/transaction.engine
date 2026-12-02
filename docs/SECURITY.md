# Security model

Scope: the engine, its HTTP service and its data directory. This document records what was designed, what was verified and by which test, and what was not done. It is not a security certification: no independent review or penetration test has been performed.

## Assets

1. Integrity of the ledger and the journal (no money created or destroyed, no silent edit of history).
2. Confidentiality of one organisation's data from another's.
3. Credentials (bearer tokens).
4. Availability of the service to legitimate callers.

## Trust boundaries and assumptions

- The data directory is trusted for confidentiality. Nothing in it is encrypted. Anyone who can read it can read all ledgers; anyone who can write it can attempt to alter the journal (see integrity below).
- The service speaks plain HTTP. It must be reached over a trusted network or behind a TLS-terminating proxy; bearer tokens are otherwise sent in clear.
- Callers are authenticated principals with a role. The engine does not trust any role, organisation or actor claimed by a caller; roles are read from ledger state.
- Providers are simulated. No real provider credentials or networks are handled.

## Threats and controls

| Threat | Control | Verified by |
|---|---|---|
| Unauthenticated access | Every `/v1` route and `/metrics` need a token; unknown, malformed, revoked, expired and disabled-principal tokens are refused | `test_security`: missing, malformed, unknown, revoked, expired, disabled |
| Token theft from the journal or backups | Only SHA-256 of the secret is journaled; comparison is constant time; secrets never appear in the journal | `test_secrets_are_not_stored_in_the_journal` |
| Credential guessing | Secret is 32 bytes from `secrets.token_urlsafe`; failed authentications are throttled per client address (20 per 60 s window, then 429) | `test_failed_authentication_is_throttled` |
| Privilege escalation | Permission table in the engine; platform administrator has no ledger permission; org admins cannot create platform principals or act across organisations | role matrix over HTTP; escalation attempts; platform admin cannot move money |
| Cross-organisation access | Per-organisation id namespaces; foreign organisation reported as not found (no existence oracle); cross-org token revocation refused | `test_cross_organisation_access_over_http_is_a_404_everywhere`, id collision test, cross-org revocation test; scale test checks isolation on 43,600 events |
| Replay or duplicate submission | Idempotency keys with body fingerprinting; one effect under 16-thread race | idempotency attack tests, concurrency tests |
| Double spend | Single commit lock; funds checked against available balance net of holds in the same atomic step | double-spend race test (exactly one winner), interleaving explorer |
| Malformed or hostile input | Strict JSON (no floats, NaN, duplicate keys), body size cap, field allow-lists, per-argument validation at the engine boundary, `\Z` anchored patterns | `test_input_hardening`, HTTP fuzz, engine command fuzz (38 commands, hostile arguments), argument validation (D-009, D-001) |
| Information leak in errors | Internal errors become `internal_error` with a request id only | `test_error_responses_never_leak_internals` |
| Tampering with the journal | CRC per record; hash chain per event; replay and invariant verification on open (`txe verify` offline) | journal mutation tests (every field of every event, drop, reorder, duplicate), bit-flip sweep |
| Forged journal by someone who can write files | Optional HMAC chain (`--audit-key-file`): without the key a consistent chain cannot be produced | keyed-chain tests in `test_recovery` |
| Concurrent writers corrupting the journal | Exclusive `flock` on the data directory | `test_second_process_on_same_directory_is_refused`; D-005 covers lock release on a failed open |
| Crash or power loss mid-write | Atomic record framing, torn tail truncation, directory fsyncs, poisoned WAL after fsync failure | crash injection (298 fault points), power-loss simulation, SIGKILL tests |
| Half-built backups or restores | Staged directory then rename; manifest checksums; full replay before publish | crash tests of backup and restore (D-010) |

## Integrity guarantees and their limit

- Detected: any edit, removal from the middle, duplication or reordering of journal records; any bit damage; a checkpoint that does not belong to the journal.
- Not detected by the engine alone: deletion of the last records of the journal. The chain proves the history it contains is consistent; it cannot prove that nothing newer existed. Store the head hash (`txe recover` prints it; `GET /readyz` prints `head_seq`; `Engine.head()` returns `{seq, hash, digest}`) somewhere the engine cannot write to if tail deletion matters.
- Without an audit key the chain detects accidental and naive tampering but not a deliberate rewrite that recomputes hashes.

## Operational hardening expected of the deployer

- Terminate TLS in front of the service; bind it to a private interface (`--host`), default is 127.0.0.1.
- Restrict the data directory to the service account (the engine creates files with mode 0600 for segments; check your umask for the rest). Encrypt the volume if data at rest must be encrypted.
- Treat the platform administrator token as a root credential: store it once, issue organisation tokens with TTLs, revoke on departure.
- Back up regularly and verify backups with `txe restore` into a scratch directory.
- Put request-rate limiting in the proxy; the built-in throttle covers failed authentication only.

## Verification performed

- Automated tests listed above, all passing at the recorded checkpoint (see `TESTING.md` for counts).
- Fuzzing of engine commands, HTTP requests, parsers and the WAL scanner (hypothesis).
- Round IV independent review (`REVIEW.md`): bandit (0 high, 0 medium, 3 low, simulation-only PRNG), ruff, mypy and pip-audit (no known vulnerabilities in `requirements.lock`) were run; HTTP framing and several financial defects were found and fixed.
- One independent code review (Round IV); no penetration test, no formal verification, no TLS or slow-client testing.

## Reporting

Report suspected vulnerabilities privately to AndMaverick LLC.
