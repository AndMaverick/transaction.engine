# ADR 0004: Segmented, checksummed write-ahead log with explicit fsync policy

Status: accepted. Applies to version 0.1.0.

## Context

Durability claims are only as good as the file format and the fsync discipline underneath them.

## Decision

The journal is a directory of segment files. A record is `magic | first seq | length | crc32 | payload`, and all events of one command share one record, so a command is atomic: durable in full or discarded in full. On open, a damaged record with no valid record after it is a torn tail and is truncated; a damaged record followed by a valid one is mid-log corruption and refuses to open; sealed segments must be intact. Policies: `always` (durable when the call returns), `batch` (fsync every N appends, acknowledged records since the last fsync can be lost on power failure), `never` (tests and synthetic data only). A failed append rolls back to the last good offset; if rollback or fsync fails the WAL is poisoned and the engine becomes read-only, because after a failed fsync the on-disk state is unknown and retrying is unsafe. Segment creation and renames fsync the containing directory.

## Consequences

- Torn writes, truncation at any byte, power loss with six kinds of unsynced tail degradation, and process kill at 13 named boundaries are covered by tests.
- `always` is the only policy with no acknowledged-commit loss window. Its cost is measured in BENCHMARKS.md.
- The data directory takes an exclusive `flock`: one writer process per directory.
