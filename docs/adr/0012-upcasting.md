# ADR 0012: Schema evolution by upcasting; the journal is never rewritten

Status: accepted. Applies to version 0.1.0.

## Context

Old journals must remain verifiable after the event schema changes.

## Decision

`events.SCHEMA_VERSION` is stored in `meta.json` and in every event. Old events keep their stored bytes and hashes and are upgraded in memory by registered upcasters after hash verification. The one upcaster today converts schema 1 `account_opened` (boolean `allow_negative`) to schema 2 (`overdraft_limit`). `txe migrate` verifies the chain, replays, writes a checkpoint and updates `meta.json`. A directory written by a newer version is refused.

## Consequences

- The hash chain stays valid across versions.
- Upcasters accumulate over time. A fixture journal in `tests/fixtures/v1_data` exercises the only existing migration.
