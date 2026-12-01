"""Command line interface: txe <command>. Offline commands act directly on a data directory."""
import argparse
import json
import os
import sys

from . import __version__
from .errors import TxError


def _key(path):
    if not path:
        return None
    with open(path, "rb") as f:
        k = f.read().strip()
    if len(k) < 16:
        raise SystemExit("audit key file must contain at least 16 bytes")
    return k


def _emit(obj):
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def cmd_init(a):
    from .engine import Engine
    e = Engine(a.data, audit_key=_key(a.audit_key_file))
    try:
        token = e.bootstrap(a.admin)
    finally:
        e.close()
    print(token)
    print("Store this platform administrator token now; it cannot be shown again.", file=sys.stderr)


def cmd_serve(a):
    from .api import Service, configure_logging
    from .engine import Engine
    configure_logging()
    e = Engine(a.data, fsync=a.fsync, audit_key=_key(a.audit_key_file), checkpoint_every=a.checkpoint_every)
    Service(e, a.host, a.port).serve_forever()


def cmd_verify(a):
    from .integrity import verify
    from .store import Store
    s = Store(a.data, audit_key=_key(a.audit_key_file))
    s._check_meta(allow_old=True)
    rep = verify(s)
    _emit(rep)
    return 0 if rep["ok"] else 2


def cmd_recover(a):
    from .engine import Engine
    e = Engine(a.data, audit_key=_key(a.audit_key_file))
    try:
        _emit({"recovery": e.recovery.__dict__, "head": e.head()})
    finally:
        e.close()


def cmd_checkpoint(a):
    from .engine import Engine
    e = Engine(a.data, audit_key=_key(a.audit_key_file))
    try:
        _emit({"checkpoint": e.checkpoint()})
    finally:
        e.close()


def cmd_backup(a):
    from .engine import Engine
    e = Engine(a.data, audit_key=_key(a.audit_key_file))
    try:
        _emit(e.store.backup(a.dest, e.state))
    finally:
        e.close()


def cmd_restore(a):
    from .store import restore
    _emit(restore(a.backup, a.dest, a.until_seq, _key(a.audit_key_file)))


def cmd_migrate(a):
    from .store import migrate
    _emit(migrate(a.data, _key(a.audit_key_file)))


def cmd_audit(a):
    from .integrity import audit_trail, reconstruct_txn
    from .store import Store
    s = Store(a.data, audit_key=_key(a.audit_key_file))      # read-only: never opens the WAL for writing, takes no lock,
    s._check_meta(allow_old=True)                            # and never truncates a tail that a live writer may be appending to
    _emit(reconstruct_txn(s, a.org, a.id) if a.kind == "txn-history" else audit_trail(s, a.org, a.kind, a.id))


def cmd_synth(a):
    from .synth import build
    _emit(build(a.data, a.seed, a.orgs, a.accounts, a.transfers, a.payments, fsync="never"))


def main(argv=None):
    p = argparse.ArgumentParser(prog="txe", description="transaction.engine")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        return sp

    def data(sp):
        sp.add_argument("--data", required=True, help="data directory")
        sp.add_argument("--audit-key-file", help="file holding the HMAC key of a keyed event chain")
    sp = add("init", cmd_init, "create a data directory and print a platform administrator token")
    data(sp)
    sp.add_argument("--admin", default="platform-admin")
    sp = add("serve", cmd_serve, "run the HTTP service")
    data(sp)
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8080)
    sp.add_argument("--fsync", choices=("always", "batch", "never"), default="always")
    sp.add_argument("--checkpoint-every", type=int, default=5000, help="events between automatic checkpoints (0 disables)")
    for name, fn, h in (("verify", cmd_verify, "verify checksums, hash chain, replay and invariants (read-only)"),
                        ("recover", cmd_recover, "open the store, perform recovery and print what it did"),
                        ("checkpoint", cmd_checkpoint, "write a checkpoint"),
                        ("migrate", cmd_migrate, "upgrade the data directory to the current schema")):
        data(add(name, fn, h))
    sp = add("backup", cmd_backup, "write a verified backup into an empty directory")
    data(sp)
    sp.add_argument("--dest", required=True)
    sp = add("restore", cmd_restore, "restore a backup into an empty directory, optionally to a point in time")
    sp.add_argument("--backup", required=True)
    sp.add_argument("--dest", required=True)
    sp.add_argument("--until-seq", type=int)
    sp.add_argument("--audit-key-file")
    sp = add("audit", cmd_audit, "print the event trail of an entity")
    data(sp)
    sp.add_argument("--org", required=True)
    sp.add_argument("--kind", required=True, choices=("txn", "txn-history", "account", "entry", "batch", "dispute"))
    sp.add_argument("--id", required=True)
    sp = add("synth", cmd_synth, "generate a deterministic SYNTHETIC dataset")
    sp.add_argument("--data", required=True)
    sp.add_argument("--seed", type=int, default=1)
    sp.add_argument("--orgs", type=int, default=2)
    sp.add_argument("--accounts", type=int, default=20)
    sp.add_argument("--transfers", type=int, default=500)
    sp.add_argument("--payments", type=int, default=50)
    a = p.parse_args(argv)
    try:
        return a.fn(a) or 0
    except TxError as exc:
        print(json.dumps({"error": exc.to_dict()}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
