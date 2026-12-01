# Data model

The field-by-field definition of every entity and the list of journal event types are generated from the code in `generated/STATE_MODEL.md`. This document explains how the pieces relate and what is stored where.

## Principle

There is one durable fact: the journal of events. Everything else (accounts with balances, transactions, holds, batches) is an in-memory projection built by `State.apply`, plus indexes that are never stored. Checkpoints are snapshots of the projection and carry no authority of their own.

## Entities and relationships

```mermaid
erDiagram
    ORG ||--o{ PRINCIPAL : employs
    PRINCIPAL ||--o{ TOKEN : holds
    ORG ||--o{ ACCOUNT : owns
    ORG ||--o{ PERIOD : defines
    ORG ||--o{ FXRATE : records
    ACCOUNT ||--o{ ACCOUNT : "parent of"
    ENTRY ||--|{ LINE : "has (balanced per currency)"
    LINE }o--|| ACCOUNT : "debits or credits"
    ENTRY ||--o| ENTRY : "reversed by"
    ACCOUNT ||--o{ HOLD : reserves
    ORG ||--o{ TXN : submits
    TXN ||--o| HOLD : "authorised by"
    TXN ||--o{ ENTRY : "posts"
    TXN ||--o{ OUTBOX_MESSAGE : "enqueues"
    TXN }o--o| BATCH_ITEM : "collected as"
    BATCH ||--|{ BATCH_ITEM : contains
    BATCH ||--o{ SETTLEMENT_EXCEPTION : raises
    TXN ||--o{ DISPUTE : "disputed by"
```

All identifiers are scoped to an organisation: the storage key is `org/id`, so the same id in two organisations never collides and an id cannot be used to reach another organisation.

## Identifiers and values

| Kind | Rule |
|---|---|
| Id | `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$` (no trailing newline accepted; defect D-001) |
| Organisation id | lower case: `^[a-z0-9][a-z0-9_-]{0,47}$` |
| Money | integer minor units; currency has a fixed exponent (`money.py`); decimal strings at the API |
| Dates | `YYYY-MM-DD` effective dates; timestamps are integer milliseconds |
| Idempotency key | per organisation; the transaction id is derived from `(org, key)` |

## Accounts and balances

`Account` holds cumulative `debits` and `credits` in minor units. The balance of a debit-normal account (asset, expense) is `debits - credits`; of a credit-normal account (liability, equity, revenue) is `credits - debits`. `reserved` and `incoming` are the totals of active holds; the available balance is the balance minus `reserved`. `overdraft_limit` is the number of minor units the account may go below zero (`null` means unlimited). Cached figures are verified against the entries by `integrity.invariants`.

## Entries

An `Entry` is a list of lines `{account, side D|C, amount, currency}` that nets to zero per currency, an effective date inside an open period, a kind (`standard`, `adjustment`, `fx`, `reversal`, `transfer`, `payment`, `settlement`, `chargeback`, `writeoff`; direct posting accepts only `standard` and `adjustment`) and optional links to a transaction and FX rate. It is never modified. A reversal is a new entry with each line's side flipped and a link to the original; a second reversal of the same entry is refused. Both `ledger.post_entry` (decision) and `State._on_entry_posted` (replay) refuse an unbalanced entry.

## Events

```json
{"seq": 42, "ts": 1700000000000, "v": 2, "type": "entry_posted", "org": "acme",
 "actor": "acme-admin", "data": {"entry_id": "fund-1", "lines": [], "effective_date": "2026-03-01"},
 "prev": "<hash of event 41>", "hash": "<hash over everything else plus prev>"}
```

- `seq` increases by exactly one; `ts` never moves backwards (the engine clamps to the last timestamp); `prev` must equal the previous event's hash.
- `actor` is the authenticated principal, or `system`/`bootstrap` for internal commands.
- Events of one command share one WAL record.
- Canonical encoding: sorted keys, no whitespace, ASCII only, no floats.

## Configuration

Per-organisation configuration is journaled as `config_set` events and versioned: sections are `policy` (risk rules), `routing` (rules, provider fees, tolerance, attempts), `settlement` (clearing, bank, fee, expense and write-off accounts per currency) and `fx` (clearing accounts per currency). Each is validated on write.

## On-disk formats

Described in `ARCHITECTURE.md` (WAL record, segment names, checkpoint file). Backups add `MANIFEST.json` with the head sequence, head hash, state digest and a SHA-256 for each copied WAL file.

| Item | Format version | Where |
|---|---|---|
| Data directory | `txengine-data-1`, schema 2 | `meta.json` |
| Event schema | 2 (upcasters from 1) | each event's `v` |
| Checkpoint | 1 | `checkpoint.format` |
| Backup | `txengine-backup-1` | `MANIFEST.json` |
