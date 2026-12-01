"""Crash-injection harness shared by the crash, power-loss and kill tests.

A workload is a list of operations. Each operation is retry-safe by design (the
engine's commands are idempotent), so the recovery protocol is the one a real
client follows: after an unacknowledged failure, reopen and repeat the command.
"""
import os
import shutil

from helpers import PayEnv
from txengine import Engine
from txengine.clock import ManualClock
from txengine.providers import SimulatedProvider
from txengine.wal import Hooks, InjectedCrash

START = 1_700_000_000_000
STRIDE = 10_000
ORG = "acme"
ADMIN, OPS, APPR, AUD, PLATFORM = "admin", "ops", "appr", "aud", "platform-admin"
SEGMENT_BYTES = 4096                 # tiny segments so that rolls happen many times inside one workload


def make_providers():
    return {"alpha": SimulatedProvider("alpha", fee={"bps": 30, "fixed": 5}), "beta": SimulatedProvider("beta", fee={"bps": 40})}


def build_base(path):
    """A clean data directory with organisation, principals, accounts, policy and routing configured."""
    env = PayEnv(path, fsync="never")
    for w, amt in (("w0", 500_000), ("w1", 100_000), ("w2", 100_000), ("w3", 100_000)):
        env.wallet(w, fund=amt)
    env.engine.set_policy(ADMIN, ORG, {"rules": [{"type": "approval", "currency": "USD", "above": 100_000, "approvals": 1}]})
    env.engine.close()


class Ctx:
    def __init__(self, engine, clock):
        self.e, self.clock = engine, clock

    def tr(self, key, src, dst, amount, **extra):
        return self.e.submit(OPS, ORG, key, {"kind": "transfer", "src": src, "dst": dst, "amount": amount, "currency": "USD", **extra})

    def pay(self, key, src, amount):
        return self.e.submit(OPS, ORG, key, {"kind": "payment", "src": src, "amount": amount, "currency": "USD",
                                             "destination": {"country": "US", "reference": "synthetic-" + key}})

    def open_batches(self):
        return sorted(b.id for b in self.e.state.batches.values() if b.state == "open")

    def batches_in(self, state):
        return sorted(b.id for b in self.e.state.batches.values() if b.state == state)


def _settle(c, state, fn):
    for bid in c.batches_in(state):
        fn(OPS, ORG, bid)


def workload(with_payments: bool = True):
    """The deterministic command script. Digest equality between crashed and crash-free runs is asserted on it."""
    ops = [
        lambda c: c.tr("t1", "w0", "w1", "10.00"),
        lambda c: c.tr("t1", "w0", "w1", "10.00"),                                   # duplicate submission
        lambda c: c.tr("t2", "w1", "w2", "5.00"),
        lambda c: c.tr("t3", "w0", "w2", "1500.00"),                                 # needs approval
        lambda c: c.e.approve(APPR, ORG, _tid("t3")),
        lambda c: c.e.place_hold(OPS, ORG, "h1", "w1", 300),
        lambda c: c.tr("t4", "w1", "w3", "2.00", scheduled_for_ms=c.clock.now_ms() + 4000),
        lambda c: (c.clock.advance(5000), c.e.run_scheduled()),
        lambda c: c.e.reverse_txn(ADMIN, ORG, _tid("t1"), "customer request"),
        lambda c: c.e.checkpoint(),
        lambda c: c.tr("t5", "w2", "w3", "7.00", scheduled_for_ms=c.clock.now_ms() + 60_000, expires_ms=c.clock.now_ms() + 1_000),
        lambda c: (c.clock.advance(2000), c.e.expire_due()),
        lambda c: c.e.open_dispute(OPS, ORG, "d1", _tid("t2"), "synthetic dispute"),
        lambda c: _advance(c, "d1", "opened", "review"),
        lambda c: _advance(c, "d1", "under_review", "lose"),
        lambda c: c.e.release_hold(OPS, ORG, "h1"),
        lambda c: c.e.post_entry(ADMIN, ORG, "adj1", [{"account": "w3", "side": "D", "amount": 50, "currency": "USD"},
                                                      {"account": "w2", "side": "C", "amount": 50, "currency": "USD"}],
                                 "2023-11-15", "synthetic adjustment"),
        lambda c: c.e.reverse_entry(ADMIN, ORG, "adj1", "adj1-rev", "2023-11-16", "synthetic correction"),
        lambda c: c.e.open_account(ADMIN, ORG, "w9", "extra wallet", "USD", "liability"),
        lambda c: c.e.restrict_account(ADMIN, ORG, "w9", ["no_debit"]),
    ]
    if with_payments:
        ops += [
            lambda c: c.pay("p1", "w2", "20.00"),
            lambda c: c.e.pump(),
            lambda c: c.pay("p2", "w3", "30.00"),
            lambda c: c.e.pump(),
            lambda c: c.e.tick_batches(max_items=1),
            lambda c: _settle(c, "closed", c.e.submit_batch),
            lambda c: _settle(c, "submitted", c.e.reconcile_batch),
            lambda c: _settle(c, "reconciled", c.e.finalize_batch),
        ]
    ops += [
        lambda c: c.e.checkpoint(),
        lambda c: c.tr("t6", "w3", "w0", "1.00"),
        lambda c: c.e.close_period(ADMIN, ORG, "2023"),
    ]
    return ops


def _advance(c, dispute_id, from_state, trigger):
    """State transitions are not idempotent by design (a repeat is a 409); a retrying client reads the state first."""
    if c.e.get_dispute(ADMIN, ORG, dispute_id)["state"] == from_state:
        c.e.advance_dispute(ADMIN, ORG, dispute_id, trigger)


def _tid(key):
    from txengine.txn import txn_id_for
    return txn_id_for(ORG, key)


class Recorder(Hooks):
    """Counts every hook hit and records the durable boundary (and its state digest) after each commit."""

    def __init__(self):
        self.hits = []                  # (point, durable head at that moment)
        self.engine = None
        self.boundary = 0
        self.digests = {}

    def prime(self, engine):
        self.engine = engine
        self.boundary = engine.state.head_seq
        self.digests[self.boundary] = engine.state.digest()

    def hit(self, point, **ctx):
        if point == "wal.append.written":          # the whole record is in the file from here on
            self.boundary = self.engine.state.head_seq
            self.digests[self.boundary] = self.engine.state.digest()
        self.hits.append((point, self.boundary))


class CrashAt(Hooks):
    def __init__(self, n):
        self.n, self.count = n, 0

    def hit(self, point, **ctx):
        self.count += 1
        if self.count == self.n:
            self.point = point
            raise InjectedCrash(f"crash at hit {self.n}: {point}")


def open_engine(path, clock, providers, hooks=None, fsync="always", **kw):
    return Engine(path, clock=clock, providers=providers, fsync=fsync, segment_bytes=SEGMENT_BYTES, hooks=hooks, **kw)


def run_ops(engine, clock, ops, start=0, progress=None):
    """Run ops[start:]; `progress[0]` always holds the index of the operation in flight."""
    c = Ctx(engine, clock)
    progress = progress if progress is not None else [start]
    for i in range(start, len(ops)):
        progress[0] = i
        clock.set(START + (i + 1) * STRIDE)
        ops[i](c)
    progress[0] = len(ops)


def copy_base(base, dest):
    shutil.copytree(base, dest)
    lock = os.path.join(dest, "LOCK")
    if os.path.exists(lock):
        os.unlink(lock)
