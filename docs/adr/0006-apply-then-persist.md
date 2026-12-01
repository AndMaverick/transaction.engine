# ADR 0006: Apply to state first, then persist; rebuild from the journal on failure

Status: accepted. Applies to version 0.1.0.

## Context

A command may be valid when decided and still fail while being applied or written.

## Decision

`Engine._append` seals the events, applies them to in-memory state, then writes the single WAL record. If apply raises, nothing has been written, so an event that cannot be applied never reaches the journal. If applying or writing fails after state was touched, state is rebuilt from the journal before the error propagates, so memory never stays ahead of disk. An `OSError` from the write path becomes `EngineDegraded` (read-only until restart).

## Consequences

- A rejected or failed command leaves state exactly as before; fuzzing asserts this for 38 commands with hostile arguments.
- A failed commit costs a rebuild whose duration is the recovery time of ADR 0007. On a large journal without checkpoints that is a visible pause.
- If the rebuild itself fails the engine marks itself degraded and unreadable instead of serving possibly wrong data.
