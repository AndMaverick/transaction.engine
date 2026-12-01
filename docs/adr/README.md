# Architecture decision records

Each record states a decision that shapes the code, why it was taken and what it costs. They describe the implementation as it is in version 0.1.0; none describes planned work.

| ADR | Decision |
|---|---|
| [0001](0001-event-sourced-journal.md) | Event-sourced journal as the only source of truth |
| [0002](0002-integer-minor-units.md) | Integer minor units, exact rational arithmetic, no floats |
| [0003](0003-single-commit-lock.md) | One commit lock: serializable commits |
| [0004](0004-segmented-wal.md) | Segmented, checksummed write-ahead log with explicit fsync policy |
| [0005](0005-hash-chain.md) | Hash-chained events with an optional keyed chain |
| [0006](0006-apply-then-persist.md) | Apply to state first, then persist; rebuild from the journal on failure |
| [0007](0007-checkpoints.md) | Checkpoints are an accelerator, never a source of truth |
| [0008](0008-state-machines-as-data.md) | State machines as data shared by decisions, replay and documentation |
| [0009](0009-stdlib-only.md) | Standard library only at runtime |
| [0010](0010-authorisation-in-engine.md) | Authorisation enforced in the engine |
| [0011](0011-outbox.md) | Transactional outbox, at-least-once delivery, idempotent consumers |
| [0012](0012-upcasting.md) | Schema evolution by upcasting; the journal is never rewritten |
| [0013](0013-atomic-files.md) | Atomic file replacement and staged directory publish |
