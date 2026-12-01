# Development guide

## Setup

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements.lock      # pinned pytest, hypothesis, coverage and their dependencies
pip install --no-deps -e .                              # the project, editable
pytest -o addopts="" -q                                 # full suite, about 3 to 4 minutes on two shared cores
```

`pip install -e '.[dev]'` works too but takes whatever versions are current.

## Layout

```text
src/txengine/     application; one module per concern (see ARCHITECTURE.md)
tests/            pytest suite; helpers.py (Env, PayEnv), apihelp.py (HTTP stack), crashlib.py, interleave.py, killworker.py
tests/fixtures/   a schema version 1 data directory for the migration test
bench/            bench.py and recorded results
tools/            gen_docs.py, gen_sbom.py, measure.py
docs/             hand-written documents; docs/generated is written by tools/gen_docs.py
deploy/, Dockerfile, .github/   packaging and CI
```

## Rules the code follows

1. **Decisions are pure, state changes are events.** A planner in `ledger.py`, `txn.py`, `settlement.py` or `disputes.py` reads state and returns `Draft` events. Only `State.apply` mutates state. Do not mutate state inside a planner.
2. **Every state change is journaled by the commit path** (`Engine._exec`). Never write to the WAL or call `State.apply` from anywhere else.
3. **No floats.** Money is integer minor units; fractions are `fractions.Fraction`; events are checked for floats before hashing.
4. **Validate at the boundary.** Public `Engine` methods carry `@validated(...)` (`argcheck.py`); request bodies are allow-listed in `api.py`. Only `TxError` subclasses may escape the engine.
5. **Authorise inside the engine**, using roles from ledger state. Do not add an authorisation check only in `api.py`.
6. **Replay must reproduce live state.** If a new event type or field changes projection logic, replay and live behaviour must both go through `State.apply`. The ledger property tests replay every prefix; they will fail if you break this.
7. **Schema changes need an upcaster** in `events.py`, a bump of `SCHEMA_VERSION`, and a fixture or test for the migration.
8. **No dependencies.** Standard library only at runtime (ADR 0009).
9. **No em dashes** anywhere in the tree, and no tool attribution in files or commit messages (`tests/test_docs.py` enforces both).

## Adding a command (worked outline)

1. Add the decision function (`def my_command(st, now, org, ...) -> list[Draft]`) next to the related planner. Return `[]` for an idempotent no-op.
2. Add a `_on_<event>` handler to `State` if you introduced an event type; keep it a pure function of the event and prior state and make it check what it relies on (`_need(...)`).
3. Add a transition to the relevant table in `fsm.py` if it moves a machine, and run `python tools/gen_docs.py` to regenerate the diagrams.
4. Add the `Engine` method with `@validated`, calling `self._exec(principal, "<permission>", org, plan)`; add the permission to `authz.PERMISSIONS` for the roles that may use it.
5. Add the HTTP route in `api.py` (`c.need(...)` lists required and optional fields), then `python tools/gen_docs.py`.
6. Tests: the happy path, each refusal, idempotent repeat, recovery equality (the `Env` fixtures make this short), and add the command to the fuzz command table in `tests/test_fuzz.py`.

## Checks before committing

```sh
python tools/gen_docs.py --check && python tools/gen_sbom.py --check
pytest -o addopts="" -q                        # includes tests/test_docs.py hygiene checks
coverage run -m pytest -o addopts="" -q -p no:cacheprovider && coverage combine && coverage report --precision=1
python bench/bench.py --scale small            # verifies invariants through every benchmark workload
python tools/measure.py                        # line counts, complexity, git history
```

Commit as the repository author configured for this project. Do not add co-author trailers, generator footers or session links to commit messages or files.

## Debugging notes

- `Engine(..., hooks=obj)` takes an object with `hit(point, **ctx)`; `tests/crashlib.py` uses it to raise `InjectedCrash` at named points of the WAL, store and checkpoint code. `Engine.abandon()` drops file handles without flushing, as a killed process would.
- `ManualClock` makes time deterministic; `SeededTokens` makes credentials deterministic for synthetic data only.
- A failing hypothesis test prints the falsifying example and stores it in `.hypothesis/`.
- `txe verify --data DIR` is the first thing to run on any data directory that misbehaves.
