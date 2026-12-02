# API guide

`generated/API.md` is the route-by-route reference, generated from the code (50 routes, required and optional body fields, engine call, success codes); `generated/ERRORS.md` lists every error code; `generated/PERMISSIONS.md` the role table. This guide covers the conventions and the flows. The same operations exist as methods on `txengine.Engine`, which is the primary API; the HTTP service is a thin layer over it.

## Conventions

- Base path `/v1`. JSON request and response bodies, `Content-Type: application/json` required when a body is present. Bodies over 1 MiB, non-JSON, JSON with floats or duplicate keys, unknown fields and chunked request bodies are refused with 422. Framing must be unambiguous: one `Content-Length` of ASCII digits and no `Transfer-Encoding` of any kind; any other framing, duplicate `Content-Length` or malformed header line is refused with 422 and the connection is closed (`Connection: close`).
- Authentication: `Authorization: Bearer <id>.<secret>`. `/healthz` and `/readyz` are public. Everything else requires a valid token. After 20 failed authentications within 60 seconds an address receives 429 until the window passes.
- Authorisation and organisation separation are decided inside the engine. A token belonging to organisation A that names organisation B receives the same 404 as a nonexistent organisation.
- Amounts: transactions use decimal strings (`"25.50"`); journal entry lines, holds and fee configuration use integer minor units.
- Every response carries `X-Request-Id` (echoes a valid inbound one, otherwise generated), `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.
- Errors: `{"error": {"code": "...", "message": "...", "detail": {...}}}`. 401 adds `WWW-Authenticate: Bearer`. 5xx bodies never contain internals; they carry the request id for log correlation.
- Lists accept `limit` (1 to 1000, default 100).

## Idempotency

`POST /v1/orgs/{org}/transactions` requires an `Idempotency-Key` header (unique per organisation). The same key with the same body returns the original transaction with HTTP 200 and `"duplicate": true` and writes nothing. The same key with a different body is refused with 409 `idempotency_key_reuse`. Concurrent requests with one key produce exactly one effect (tested with 16 racing threads). Journal entries, holds and other creations are idempotent on their own ids in the same way: repeating an identical request is a no-op, repeating with different content is `duplicate_entity`.

Optimistic concurrency: accounts, transactions and configuration carry a `version`; commands that accept `expected_version` fail with 409 `version_conflict` if the record changed since it was read.

## Roles

| Role | Can |
|---|---|
| `platform_admin` | create organisations, principals and tokens, checkpoint, verify, pump, metrics. Cannot post to any ledger. |
| `org_admin` | accounts, periods, FX rates, configuration, adjustments, forced entries, reversals, settlement operations and resolution, disputes, tokens within the organisation |
| `operator` | submit and cancel transactions, holds, settlement operations, open disputes |
| `approver` | approve and reject pending transactions |
| `auditor` | read everything including audit trails and the event feed |

The exact permission table is in `generated/PERMISSIONS.md`.

## Flows

### Ledger

1. `POST /v1/orgs/{org}/periods`: no entry can be dated outside an open period.
2. `POST /v1/orgs/{org}/accounts` with `type` one of `asset`, `liability`, `equity`, `revenue`, `expense`. `overdraft_limit` is minor units below zero; omit for zero.
3. `POST /v1/orgs/{org}/entries` with balanced `lines` per currency. An unbalanced entry is refused with `unbalanced_entry` and leaves no trace. `force` (org admin only) bypasses the account balance checks; the entry is marked `forced` in the journal.
4. `POST /v1/orgs/{org}/entries/{id}/reverse` creates the compensating entry. Entries are never edited or deleted.
5. Reads: account, balance as of a date or journal sequence, rollup over child accounts, trial balance, entries.

### Transfers and payments

`POST /v1/orgs/{org}/transactions` with `Idempotency-Key`:

```json
{"kind": "transfer", "src": "alice", "dst": "bob", "amount": "25.50", "currency": "USD", "memo": "optional"}
```

```json
{"kind": "payment", "src": "alice", "amount": "40.00", "currency": "USD",
 "destination": {"country": "US", "reference": "acct-123"}}
```

A transfer posts atomically (or is held for approval, rejected by policy, or fails). A payment reserves funds with a hold and enqueues work for the provider; the background worker (or `POST /v1/admin/pump`) performs it. Poll `GET .../transactions/{id}` for `state`. Possible states are in `generated/STATE_MACHINES.md`.

Configuration is set with `PUT /v1/orgs/{org}/config/{section}` for `policy`, `routing`, `settlement` and `fx`. Example policy and routing bodies:

```json
{"rules": [{"type": "max_amount", "currency": "USD", "limit": 5000000},
           {"type": "approval", "currency": "USD", "above": 1000000, "approvals": 1}]}
```

```json
{"rules": [{"name": "usd", "match": {"currency": ["USD"]}, "providers": ["alpha", "beta"],
            "customer_fee": {"bps": 50, "fixed": 10, "min": 10, "max": 5000}}],
 "provider_fees": {"alpha": {"bps": 30, "fixed": 5}, "beta": {"bps": 40}},
 "tolerance": {"abs": 1, "bps": 0, "date_days": 2}, "max_attempts": 3}
```

Provider names refer to adapters registered in the engine. The service started by `txe serve` registers none, so payments need a deployment that constructs `Engine(..., providers={...})` itself (see LIMITATIONS.md). Transfers need no provider.

### Settlement and reconciliation

Batches are created automatically as payments are captured. `POST .../batches/{id}/close`, `/submit`, `/reconcile` (with optional `lines`, the provider report; without it the registered adapter's report is used) and `/finalize` move a batch through its states. `GET .../batches/{id}/report` returns expected, settled and fee totals, item states, exceptions and `ledger_agrees`. Exceptions are investigated and resolved (`resolve` with `action` one of `resolve`, `accept`, `compensate` or `requeue`, and a `note`; `accept` posts the settlement and write-off entries for an amount difference, `compensate` posts a compensating entry, `requeue` returns the item to a new batch).

### Disputes

`POST .../disputes` reserves the disputed amount on the payee; `POST .../disputes/{id}/advance` with a `trigger` moves it through its machine. Winning for the payee releases the reserve; losing captures it and posts a chargeback returning funds to the payer.

### Audit and operations

`GET .../audit/{kind}/{id}` (kinds `txn`, `txn-history`, `account`, `entry`, `batch`, `dispute`), `GET .../events?after=<seq>&limit=` (verified, hash-chained feed for one organisation), `GET .../state-at?seq=` (balances as of a journal sequence). `POST /v1/admin/verify`, `/v1/admin/checkpoint`, `/v1/admin/pump`; `GET /metrics` (Prometheus text, platform admin only); `GET /readyz` returns 503 if the engine is degraded or the worker has stalled.
