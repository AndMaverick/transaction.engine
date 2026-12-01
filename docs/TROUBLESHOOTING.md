# Troubleshooting

Each entry is a symptom, the cause in this implementation, and the action. Error codes are listed in `generated/ERRORS.md`.

| Symptom | Cause | Action |
|---|---|---|
| `conflict: data directory is in use by another process` on `serve` or any CLI command that opens the store | Another process holds the exclusive lock (`LOCK` file, `flock`). Often the service itself when you run `txe backup`, `checkpoint`, `recover`, `migrate` or `init`. | Stop the other process, or use a read-only command (`txe verify`, `txe audit` do not take the lock). A crashed process releases the lock automatically; the `LOCK` file itself is harmless. |
| `migration_required` (HTTP 503 or CLI exit 1) | The directory was written by an older schema. | Back up, then `txe migrate --data DIR`. |
| `corruption: data directory was written by a newer schema version` | Older software opening newer data. | Run the newer release. Never edit `meta.json`. |
| `corruption: WAL corruption before valid records (not a torn tail)` on open | A damaged record in the middle of the journal. Not caused by a crash during append, which only affects the tail. | Do not delete segments. Run `txe verify --data DIR` for the offset, restore the last good backup, optionally `txe restore --until-seq` to the last good sequence on a copy, and investigate the storage. |
| `corruption: sealed WAL segment is damaged` | A non-final segment fails its checksums. | Same as above. |
| `corruption` and hash-chain failure with a keyed journal | Wrong or missing `--audit-key-file`. | Supply the key used at `init`. |
| `txe verify` exit 2, `errors` mention `torn tail` only as a warning | A crash left a partial final record. | Harmless: opening the store truncates it (`txe recover` reports `truncated_bytes`). |
| `/readyz` returns 503, `degraded` is a string | A journal write or fsync failed (`wal_error`), or the state could not be rebuilt. The engine is read-only. | Read the logs for the OS error (disk full, I/O error), fix the cause, restart the service. Recovery then replays the journal; acknowledged commits are intact. |
| `/readyz` returns 503, `degraded` false | The background worker stalled (no tick for over 5 s). | Check logs for `worker error`; restart. |
| HTTP 401 `unauthenticated` | Missing, malformed, unknown, revoked or expired token, or a disabled principal. | Check the `Authorization: Bearer <id>.<secret>` header; issue a new token. |
| HTTP 429 `rate_limited` | 20 failed authentications within 60 s from this address. | Wait for the window; fix the credential; check for a misbehaving client. |
| HTTP 404 on an organisation you know exists | The token belongs to a different organisation (indistinguishable from a missing one by design) or the id has the wrong case (organisation ids are lower case). | Use a token of the right organisation. |
| HTTP 403 `forbidden`, `detail.action` names the permission | The role lacks it. Platform administrators cannot post to ledgers; org admins cannot place holds or submit transactions; operators cannot approve. | See `generated/PERMISSIONS.md`. |
| HTTP 409 `idempotency_key_reuse` | The same `Idempotency-Key` with a different body. | Use a new key for a new request; resend the exact original body to retry. |
| HTTP 409 `version_conflict` | `expected_version` is stale. | Re-read the record and retry. |
| HTTP 422 `period_not_open` | No open period covers the effective date, or it is closed. | Open a period (`POST .../periods`). |
| HTTP 422 `insufficient_funds` | Available balance (balance minus reserved holds plus overdraft limit) is too small. For payments the fee counts. | Check `available` on the account. |
| Payment stays `authorized` | The outbox has not been delivered, or the provider outcome is unknown (timeouts). While unknown, funds stay reserved and the payment does not expire or fail over, to avoid paying twice. | `POST /v1/admin/pump`; watch `txe_provider_unknown_outcomes_total`; once the provider answers, the next pump resolves it. Providers must be registered on the engine: `txe serve` registers none (see `LIMITATIONS.md`). |
| Payment `failed` with `all providers exhausted` | Every routed provider is missing from the engine or answered "not processed". | Register the adapters named in the routing configuration. |
| `validation_error` "unexpected or missing fields" | The body has a field the route does not accept (unknown fields are refused) or lacks a required one. | Compare with `generated/API.md`. |
| Reconciliation shows exceptions | The provider report differs from expectation: amount mismatch, missing, duplicate, unmatched or ambiguous lines. | `GET .../batches/{id}/report`, `GET .../exceptions?batch=ID`, then investigate and resolve each; a batch cannot be finalized with open exceptions. |
| Slow restart | Large journal with no recent checkpoint. | Lower `--checkpoint-every`, and checkpoint before planned restarts. |
| High memory use | The entire state is in memory (about 2.7 KB per event measured). | Plan capacity from the journal size; there is no eviction in this version. |
| `Idempotency-Key header is required` | `POST .../transactions` without the header. | Add it. |
| Quickstart or tests fail with `Address already in use` | The fixed port is taken. | Set `PORT` to a free port. |
