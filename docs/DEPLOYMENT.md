# Deployment

transaction.engine is one process owning one data directory. There is no clustering, replication or failover in this version; high availability, if required, is an operational concern outside the software (see `LIMITATIONS.md`).

## What was and was not verified

| Artefact | Status |
|---|---|
| `pip install -e .` and `txe serve` on Linux, Python 3.13 | Run and tested (the quick start is executed by `tests/test_quickstart.py`). |
| `Dockerfile`, `deploy/docker-compose.yml` | Written, **never built or run**: the development environment has no container runtime. The CI workflow builds the image and probes it, which would be their first verification. |
| `deploy/txe.service` (systemd) | Written, **not run**. |
| `.github/workflows/ci.yml` | Written, **not run** on a CI runner. Its commands are the ones recorded in `TESTING.md`. |

## Topology

```mermaid
flowchart LR
    client["API clients"] -->|HTTPS| proxy["TLS-terminating reverse proxy<br/>(rate limiting, access control)"]
    proxy -->|HTTP, private network| txe["txe serve<br/>one process"]
    txe --> disk[("data directory<br/>wal/ checkpoints/ meta.json")]
    txe -.->|JSON logs| logs["log collection"]
    mon["monitoring"] -->|"/readyz, /metrics"| txe
    backup["backup job<br/>(service stopped, or volume snapshot)"] --> disk
```

The service itself speaks plain HTTP and has no TLS, no per-address rate limiting beyond failed-authentication throttling, and no per-route access control other than the role table. Do not expose it directly.

## Docker

```sh
docker build -t transaction-engine:0.1.0 .
docker volume create txdata
docker run --rm -v txdata:/data transaction-engine:0.1.0 init --data /data      # prints the platform token once
docker run -d --name txe -p 127.0.0.1:8080:8080 -v txdata:/data transaction-engine:0.1.0
docker stop -t 30 txe                                                             # SIGTERM: drain, checkpoint, close
```

The image runs as uid 10001, declares `/data` as a volume, exposes 8080 and has a `HEALTHCHECK` on `/readyz`. Compose equivalent: `deploy/docker-compose.yml` (loopback publish, read-only root filesystem, all capabilities dropped, 30 s grace period). Use a named volume or a bind mount on a local filesystem with working `fsync`; network filesystems and some overlay setups weaken durability and were not tested.

## systemd

`deploy/txe.service` runs the service as user `txe` with a private state directory, `ProtectSystem=strict` and a 30 s stop timeout. Install the wheel into a virtual environment under `/opt/txe`, create the user, run `txe init --data /var/lib/txe` once as that user, then enable the unit.

## Configuration

There are no configuration files or environment variables; behaviour is set by command-line flags (`txe serve --help`). Business configuration (policy, routing, settlement accounts, FX accounts) is stored in the ledger itself through the API and journaled with versions.

Payment processing needs provider adapters. The `txe serve` command registers none: only the library entry point `Engine(path, providers={name: adapter})` can, and the only adapters in this repository are the simulated ones in `providers.py`. A deployment that must route payments therefore embeds the engine in its own process (a few lines around `Service(engine, host, port).serve_forever()`) and supplies adapters implementing `authorize`, `lookup` and `settlement_report`. Transfers, the ledger, holds, disputes bookkeeping and reconciliation from supplied report lines need no adapter.

## Storage and sizing

- Fast local storage with honest `fsync`. The measured cost of an fsync on the benchmark machine is in `BENCHMARKS.md`; the machine was a virtual machine, so measure your own.
- Memory about 2.7 KB per journal event plus about 20 MB of interpreter baseline (measured, `BENCHMARKS.md`).
- Disk about 550 bytes of WAL per event plus checkpoints (a checkpoint is a full state snapshot; three are kept).

## Pre-production checklist

1. TLS in front; service bound to loopback or a private interface.
2. Platform token stored in a secret manager; organisation tokens with TTLs.
3. `--fsync always`; `--checkpoint-every` chosen from the recovery time you can tolerate.
4. `/readyz` and `/metrics` scraped and alerted (`OPERATIONS.md`).
5. A scheduled stop-backup-verify cycle or volume snapshots, and a restore rehearsal.
6. `txe verify` on a schedule; head hash recorded outside the host.
7. Resource limits sized from the journal growth rate.
