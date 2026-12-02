# transaction.engine

A double-entry ledger and payment transaction engine in Python with a verified, crash-safe, hash-chained journal. It runs as a library, as an HTTP/JSON service, or from a command line, with no third-party runtime dependencies.

Proprietary software, Copyright (c) 2026 AndMaverick LLC. All rights reserved. See `LICENSE` and `NOTICE.md`. Version 0.1.0. Newly developed; it has had no production use, and nothing here is evidence of production readiness beyond what the test and benchmark records state (see `docs/LIMITATIONS.md`).

## What it does

- Multi-organisation double-entry ledger. Entries must balance per currency, are immutable, and are corrected only by reversal. Accounting periods, overdraft limits, holds (reservations), restrictions, multi-currency entries with recorded FX rates.
- Transaction lifecycle with idempotent submission: transfers and payments, risk policy (limits, velocity, approval thresholds, blocked destinations), maker-checker approval, scheduling, expiry, reversal.
- Payment processing through a transactional outbox to provider adapters (simulated providers only), with unknown-outcome handling.
- Settlement batches, provider report reconciliation with tolerance matching, settlement exceptions, disputes.
- Durable journal: segmented write-ahead log, CRC per record, hash chain per event (optional HMAC), checkpoints, point-in-time restore, backup, schema migration, offline verification.
- Role-based authorisation and organisation isolation enforced in the engine; bearer tokens stored as hashes.

## Quick start

Requires Python 3.13 or newer on Linux, the only platform tested (the data directory lock uses `fcntl`, so Windows is not supported).

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e .

# create a data directory; prints a platform administrator token ONCE
TOKEN=$(txe init --data ./data)

# run the service (127.0.0.1:8080, fsync on every commit)
txe serve --data ./data &

curl -s localhost:8080/healthz
curl -s -H "Authorization: Bearer $TOKEN" localhost:8080/v1/whoami
```

The full walk-through (organisation, principals, accounts, a transfer, verification, backup) is in `docs/QUICKSTART.md` and is executed by the test suite, so it cannot drift.

## Using it as a library

```python
from txengine import Engine

engine = Engine("./data")                      # fsync="always" by default
platform = engine.authenticate(engine.bootstrap())
engine.create_org(platform, "acme", "Acme")
engine.create_principal(platform, "acme", "admin", ["org_admin"])
engine.create_principal(platform, "acme", "ops", ["operator"])
engine.open_period("admin", "acme", "2026", "2026-01-01", "2026-12-31")
# ... open accounts, post entries, submit transactions (see docs/QUICKSTART.md)
engine.close()
```

## Command line

`txe init | serve | verify | recover | checkpoint | backup | restore | migrate | audit | synth`. See `docs/OPERATIONS.md`.

## Documentation

| Document | Contents |
|---|---|
| `docs/QUICKSTART.md` | Installation and an end-to-end first session |
| `docs/ARCHITECTURE.md` | Components, commit path, recovery, diagrams |
| `docs/DATA_MODEL.md` | Entities, events, on-disk formats |
| `docs/API.md` | HTTP API guide; `docs/generated/API.md` is the generated route reference |
| `docs/DEPLOYMENT.md` | Docker, compose, process supervision, hardening |
| `docs/OPERATIONS.md` | Runbook: health, backup and restore, recovery, upgrades, capacity |
| `docs/TROUBLESHOOTING.md` | Symptoms, causes, actions |
| `docs/SECURITY.md` | Threat model, controls, verification performed |
| `docs/TESTING.md` | Test methodology, how to run, coverage |
| `docs/BENCHMARKS.md` | Measured performance with environment |
| `docs/LIMITATIONS.md` | Known gaps and unverified areas |
| `docs/DEVELOPMENT.md` | Layout, conventions, adding a command |
| `docs/adr/` | Architecture decision records |
| `docs/DEPENDENCIES.md`, `sbom.cdx.json`, `requirements.lock` | Dependencies, licences, bill of materials |
| `CHANGELOG.md`, `DOSSIER.md`, `STATUS.md` | History, technical dossier, current status |
| `docs/EVOLUTION.md` | Defect and correction index with commits and tests, design changes, open problems, compatibility check |

## Layout

```text
src/txengine/   application (measured line counts are in DOSSIER.md)
tests/          automated tests, fuzzers, crash and kill harnesses
bench/          reproducible benchmark (bench/bench.py) and recorded results
tools/          gen_docs.py (generated reference), measure.py (measurements)
docs/           documentation
Dockerfile, deploy/   container image, compose file, systemd unit (written, not run: see docs/DEPLOYMENT.md)
```
