# ADR 0008: State machines as data, shared by decisions, replay and documentation

Status: accepted. Applies to version 0.1.0.

## Context

Payments, batches, exceptions, disputes, periods and holds each have a lifecycle. Lifecycle bugs are the classic source of double captures and orphaned money.

## Decision

Every lifecycle is a table of `(state, trigger) -> state` in `fsm.py`. The same table is used to decide commands, to validate events during replay (an event that encodes an illegal transition is refused as corruption) and to generate `docs/generated/STATE_MACHINES.md` with Mermaid diagrams. `tools/gen_docs.py --check` fails if the committed documents differ from what the code generates.

## Consequences

- The documented machine cannot drift from the implemented one.
- Adding a state means editing one table; tests enumerate transitions.
