"""Real-thread concurrency tests.

The engine serialises every command behind one commit lock, so the claim to verify
is: any concurrent history is equivalent to a serial execution in journal order, no
constraint can be violated by racing callers, and readers never observe a torn state.
"""
import threading

import pytest

import crashlib as cl
from txengine import Engine
from txengine.clock import ManualClock
from txengine.errors import ConcurrencyConflict, InsufficientFunds, TxError
from helpers import Env

THREADS = 8


def run_threads(fns):
    """Start all callables behind a barrier; re-raise the first unexpected exception."""
    barrier, errors = threading.Barrier(len(fns)), []

    def wrap(fn):
        def go():
            try:
                barrier.wait(timeout=30)
                fn()
            except BaseException as exc:      # noqa: BLE001 - surfaced to the test thread below
                errors.append(exc)
        return go
    ts = [threading.Thread(target=wrap(f)) for f in fns]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=120)
    assert not [t for t in ts if t.is_alive()], "deadlock: a thread did not finish"
    if errors:
        raise errors[0]


def wallets_env(tmp_path, n=6, fund=20_000, **kw):
    env = Env(tmp_path / "d", **kw)
    for i in range(n):
        env.wallet(f"w{i}", fund=fund)
    return env


def test_concurrent_transfers_are_linearizable_in_journal_order(tmp_path):
    """Run racing writers, then replay the committed order serially on a fresh engine: the hash chain must be identical."""
    env = wallets_env(tmp_path)
    base_copy = tmp_path / "base"
    env.engine.close()
    import shutil
    shutil.copytree(tmp_path / "d", base_copy, ignore=shutil.ignore_patterns("LOCK"))
    env = Env(tmp_path / "d")
    e, requests = env.engine, {}

    def worker(tid):
        def go():
            import random
            rng = random.Random(tid)
            for n in range(120):
                a, b = rng.sample(range(6), 2)
                key = f"t{tid}-{n}" if rng.random() > 0.15 else f"shared-{rng.randrange(5)}"
                minor = rng.randrange(1, 9000) if key.startswith("t") else 777 + int(key[-1]) * 0
                src, dst = (f"w{a}", f"w{b}") if key.startswith("t") else ("w0", "w1")
                req = {"kind": "transfer", "src": src, "dst": dst, "amount": f"{minor // 100}.{minor % 100:02d}", "currency": "USD"}
                requests.setdefault(key, req)
                try:
                    e.submit(env.ops, env.org, key, req)
                except TxError:
                    pass
        return go

    run_threads([worker(t) for t in range(THREADS)])
    assert e.check_invariants(env.platform) == [] and e.verify(env.platform)["ok"]
    total = sum(a.balance for a in e.state.accounts.values() if a.id.startswith("w"))
    assert total == 6 * 20_000
    assert all(a.balance >= 0 for a in e.state.accounts.values() if a.id.startswith("w"))
    head = e.head()
    order = [ev["data"]["idem_key"] for ev in e.store.iter_events(1) if ev["type"] == "txn_submitted"]
    assert len(order) == len(set(order)) == len(requests) or len(order) <= len(requests)
    e.close()
    # serial replay in commit order on an identical starting directory
    serial = Env(base_copy)
    for key in order:
        serial.engine.submit(serial.ops, serial.org, key, requests[key])
    assert serial.engine.head() == head, "concurrent history is not equal to its serial order"
    serial.engine.close()
    again = Env(tmp_path / "d")                       # and recovery reproduces the live state
    assert again.engine.head() == head
    again.engine.close()


@pytest.mark.parametrize("round_", range(12))
def test_double_spend_race_has_exactly_one_winner(tmp_path, round_):
    env = wallets_env(tmp_path, n=THREADS + 1, fund=0)
    e = env.engine
    env.fund("w0", 10_000)
    results = []

    def spender(i):
        def go():
            t, _ = e.submit(env.ops, env.org, f"spend-{i}", {"kind": "transfer", "src": "w0", "dst": f"w{i + 1}", "amount": "100.00",
                                                              "currency": "USD"})
            results.append(t["state"])
        return go

    run_threads([spender(i) for i in range(THREADS)])
    assert results.count("posted") == 1 and results.count("failed") == THREADS - 1
    assert env.bal("w0") == 0 and e.check_invariants(env.platform) == []
    e.close()


@pytest.mark.parametrize("round_", range(8))
def test_same_idempotency_key_from_many_threads_has_one_effect(tmp_path, round_):
    env = wallets_env(tmp_path, n=2)
    e = env.engine
    seen = []

    def submit():
        v, dup = e.submit(env.ops, env.org, "one-key", {"kind": "transfer", "src": "w0", "dst": "w1", "amount": "50.00", "currency": "USD"})
        seen.append((v["id"], dup))

    run_threads([submit] * 16)
    assert len({i for i, _ in seen}) == 1
    assert sum(1 for _, d in seen if not d) == 1 and sum(1 for _, d in seen if d) == 15
    assert env.bal("w0") == 20_000 - 5_000 and env.bal("w1") == 20_000 + 5_000
    assert len([t for t in e.state.txns.values()]) == 1
    e.close()


def test_optimistic_concurrency_admits_exactly_one_writer_per_version(tmp_path):
    env = wallets_env(tmp_path, n=1)
    e = env.engine
    for round_ in range(10):
        v = e.get_account(env.admin, env.org, "w0")["version"]
        wins, losses = [], []
        flags = [["frozen"], ["no_debit"], ["no_credit"], ["frozen", "no_debit"]]   # all differ from the current empty set

        def attempt(i):
            def go():
                try:
                    e.restrict_account(env.admin, env.org, "w0", flags[i % 4], expected_version=v)
                    wins.append(i)
                except ConcurrencyConflict:
                    losses.append(i)
            return go

        run_threads([attempt(i) for i in range(6)])
        assert len(wins) == 1 and len(losses) == 5, (round_, wins, losses)
        # unfreeze for the next round
        e.restrict_account(env.admin, env.org, "w0", [])
    e.close()


def test_holds_never_reserve_more_than_the_available_balance(tmp_path):
    env = wallets_env(tmp_path, n=1, fund=1_000)
    e = env.engine
    ok = []

    def placer(i):
        def go():
            for n in range(10):
                try:
                    e.place_hold(env.ops, env.org, f"h{i}-{n}", "w0", 70)
                    ok.append(1)
                except InsufficientFunds:
                    pass
        return go

    run_threads([placer(i) for i in range(THREADS)])
    a = e.get_account(env.admin, env.org, "w0")
    assert len(ok) == 1_000 // 70 and a["reserved"] == 70 * len(ok) and a["available"] >= 0
    assert e.check_invariants(env.platform) == []
    e.close()


def test_readers_always_see_a_balanced_conserved_snapshot_while_writers_run(tmp_path):
    env = wallets_env(tmp_path, n=4, fund=50_000)
    e, stop, violations = env.engine, threading.Event(), []

    def writer(seed):
        def go():
            import random
            rng = random.Random(seed)
            for n in range(150):
                a, b = rng.sample(range(4), 2)
                try:
                    e.submit(env.ops, env.org, f"w{seed}-{n}", {"kind": "transfer", "src": f"w{a}", "dst": f"w{b}",
                                                                 "amount": f"{rng.randrange(1, 300)}.00", "currency": "USD"})
                except TxError:
                    pass
        return go

    def reader():
        while not stop.is_set():
            accts = e.list_accounts(env.admin, env.org)
            wallet_sum = sum(a["balance"] for a in accts if a["id"].startswith("w"))
            if wallet_sum != 4 * 50_000:
                violations.append(("sum", wallet_sum))
            tb = e.trial_balance(env.admin, env.org, "2023-12-31")
            if not tb["balanced"]:
                violations.append(("trial balance", tb))
            if any(a["balance"] < 0 for a in accts if a["id"].startswith("w")):
                violations.append(("negative", accts))

    readers = [threading.Thread(target=reader) for _ in range(3)]
    for r in readers:
        r.start()
    try:
        run_threads([writer(s) for s in range(4)])
    finally:
        stop.set()
        for r in readers:
            r.join(timeout=30)
    assert violations == []
    e.close()


def test_threads_driving_payments_pump_and_settlement_together_stay_consistent(tmp_path):
    from helpers import PayEnv
    env = PayEnv(tmp_path / "d")
    e = env.engine
    env.wallet("cust", fund=5_000_000)

    def payer(tid):
        def go():
            for n in range(25):
                try:
                    env.pay(f"pay-{tid}-{n}", "cust", f"{1 + n}.00", ref=f"d{tid}")
                except TxError:
                    pass
        return go

    def background():
        for _ in range(30):
            e.pump()
            e.run_scheduled()
            e.tick_batches(max_items=7)

    run_threads([payer(t) for t in range(4)] + [background, background])
    e.pump()
    assert e.check_invariants(env.platform) == [] and e.verify(env.platform)["ok"]
    states = {t.state for t in e.state.txns.values()}
    assert states <= {"posted", "failed", "authorized"}
    assert not any(t.state == "authorized" for t in e.state.txns.values())          # pump drove every payment to an outcome
    digest = e.state.digest()
    e.close()
    again = PayEnv(tmp_path / "d")
    assert again.engine.state.digest() == digest
    again.engine.close()
