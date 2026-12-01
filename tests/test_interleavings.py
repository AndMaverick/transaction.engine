"""Exhaustive command-level interleavings of small multi-client scenarios, each checked against an oracle."""
import shutil

import pytest

import interleave as il
from helpers import Env, PayEnv
from txengine.errors import TxError


def common_checks(env):
    e = env.engine
    errs = e.check_invariants(env.platform)
    assert errs == [], errs
    for a in e.state.accounts.values():
        if a.overdraft_limit is not None:
            assert a.balance >= -a.overdraft_limit and a.available >= -a.overdraft_limit


def request(src, dst, amount):
    return {"kind": "transfer", "src": src, "dst": dst, "amount": amount, "currency": "USD"}


@pytest.fixture
def base(tmp_path):
    def make(setup, cls=Env):
        d = str(tmp_path / "base")
        env = cls(d)
        setup(env)
        env.engine.close()
        return d
    return make


def test_double_spend_and_reversal_race_all_schedules(tmp_path, base):
    """Three clients race for 100.00. Oracle: a serial model executed in schedule order."""
    def setup(env):
        env.wallet("w0", fund=10_000)
        for i in (1, 2, 3):
            env.wallet(f"w{i}")
    d = base(setup)
    sub = lambda key, dst, amt: (lambda env: env.engine.submit(env.ops, env.org, key, request("w0", dst, amt))[0]["state"])
    from txengine.txn import txn_id_for
    rev = lambda key: (lambda env: env.engine.reverse_txn(env.admin, env.org, txn_id_for(env.org, key), "race")["state"])
    clients = [[sub("a", "w1", "80.00"), rev("a")], [sub("b", "w2", "80.00"), rev("b")], [sub("c", "w3", "50.00")]]
    amounts = {"a": 8000, "b": 8000, "c": 5000}
    dest = {"a": "w1", "b": "w2", "c": "w3"}

    def final(env, trace, sched):
        model = {"w0": 10_000, "w1": 0, "w2": 0, "w3": 0}
        state = {}
        for c, step, _ in trace:                        # replay the schedule on a plain dictionary model
            key = "abc"[c]
            if step == 0:
                if model["w0"] >= amounts[key]:
                    model["w0"] -= amounts[key]
                    model[dest[key]] += amounts[key]
                    state[key] = "posted"
                else:
                    state[key] = "failed"
            elif state.get(key) == "posted":
                model["w0"] += amounts[key]
                model[dest[key]] -= amounts[key]
                state[key] = "reversed"
        for w, v in model.items():
            assert env.bal(w) == v, (sched, w)
        for key, s in state.items():
            assert env.engine.get_txn(env.ops, env.org, txn_id_for(env.org, key))["state"] == s

    n, distinct = il.explore(d, str(tmp_path / "work"), Env, clients, common_checks, final, il.all_schedules([2, 2, 1]))
    assert n == 30 and distinct >= 10      # 5!/(2!2!1!) schedules, many different histories


def test_same_key_retry_storm_first_writer_defines_the_transaction(tmp_path, base):
    def setup(env):
        env.wallet("w0", fund=10_000)
        env.wallet("w1")
    d = base(setup)

    def sub(key, amount):
        return lambda env: env.engine.submit(env.ops, env.org, key, request("w0", "w1", amount))[1]

    clients = [[sub("k", "10.00")], [sub("k", "10.00")], [sub("k", "20.00")], [sub("j", "5.00")], [sub("k", "10.00"), sub("j", "5.00")]]

    def final(env, trace, sched):
        first_k_amount = None
        for c, step, out in trace:
            if c in (0, 1, 2, 4) and step == 0:
                amt = {0: 1000, 1: 1000, 2: 2000, 4: 1000}[c]
                if first_k_amount is None:
                    first_k_amount = amt
                    assert out == ("ok", False), (sched, c, out)
                elif amt == first_k_amount:
                    assert out == ("ok", True), (sched, c, out)          # an exact repeat is a duplicate, not a second effect
                else:
                    assert out == ("err", "idempotency_key_reuse"), (sched, c, out)
        keys = sorted(t.idem_key for t in env.engine.state.txns.values())
        assert keys == ["j", "k"]
        assert env.bal("w1") == first_k_amount + 500 and env.bal("w0") == 10_000 - first_k_amount - 500

    n, _ = il.explore(d, str(tmp_path / "work"), Env, clients, common_checks, final, il.all_schedules([1, 1, 1, 1, 2]))
    assert n == 360                                             # 6!/2! distinct merges of the six steps


def test_dual_control_approval_race_all_schedules(tmp_path, base):
    def setup(env):
        env.wallet("w0", fund=1_000_000)
        env.wallet("w1")
        env.engine.set_policy(env.admin, env.org, {"rules": [{"type": "approval", "currency": "USD", "above": 100_000, "approvals": 2}]})
    d = base(setup)
    from txengine.txn import txn_id_for
    tid = txn_id_for("acme", "big")
    clients = [
        [lambda env: env.engine.submit(env.ops, env.org, "big", request("w0", "w1", "5000.00"))[0]["state"]],
        [lambda env: env.engine.approve("appr", env.org, tid)["state"]],
        [lambda env: env.engine.approve("appr2", env.org, tid)["state"]],
        [lambda env: env.engine.cancel(env.ops, env.org, tid)["state"]],
        [lambda env: env.engine.reject("appr2", env.org, tid, "no")["state"]],
    ]

    def final(env, trace, sched):
        order = {c: i for i, (c, _, _) in enumerate(trace)}
        outs = {c: o for c, _, o in trace}
        state = env.engine.get_txn(env.ops, env.org, tid)["state"] if outs[0][0] == "ok" else None
        assert state in ("pending_approval", "posted", "cancelled", "rejected")
        moved = env.bal("w1")
        assert moved == (500_000 if state == "posted" else 0)         # money moves if and only if the transfer posted
        assert env.bal("w0") + moved == 1_000_000
        if state == "posted":
            t = env.engine.state.txns[f"acme/{tid}"]
            assert sorted(t.approvals) == ["appr", "appr2"]
            assert outs[1][0] == "ok" and outs[2][0] == "ok"
            assert not (order[3] < order[2] and outs[3][0] == "ok")    # a cancel that won cannot be followed by a post
        for c in (1, 2, 3, 4):
            if order[c] < order[0]:
                assert outs[c][0] == "err"                           # nothing to act on before the submission exists

    n, _ = il.explore(d, str(tmp_path / "work"), Env, clients, common_checks, final, il.all_schedules([1, 1, 1, 1, 1]))
    assert n == 120


def test_payment_hold_race_with_spending_expiry_and_pump(tmp_path, base):
    """A payment reserves funds; a competing transfer must never spend what is reserved."""
    def setup(env):
        env.wallet("cust", fund=10_000)
        env.wallet("other")
    d = base(setup, PayEnv)

    def pay(env):
        return env.engine.submit(env.ops, env.org, "p", {"kind": "payment", "src": "cust", "amount": "60.00", "currency": "USD",
                                                          "destination": {"country": "US", "reference": "r"}, "expires_ms": env.clock.now_ms() + 5_000})[0]["state"]

    clients = [
        [pay, lambda env: env.engine.pump()],
        [lambda env: env.engine.submit(env.ops, env.org, "spend", request("cust", "other", "70.00"))[0]["state"]],
        [lambda env: (env.clock.advance(10_000), env.engine.expire_due())[1]],
        [lambda env: env.engine.pump()],
    ]

    def final(env, trace, sched):
        env.engine.pump()
        common_checks(env)
        cust = env.bal("cust")
        txns = {t.idem_key: t for t in env.engine.state.txns.values()}
        paid = "p" in txns and txns["p"].state == "posted"
        spent = "spend" in txns and txns["spend"].state == "posted"
        assert not (paid and spent), (sched, "10.00 per 100.00 cannot cover both 60.00+fee and 70.00")
        expected = 10_000 - (txns["p"].amount + txns["p"].fee if paid else 0) - (7_000 if spent else 0)
        assert cust == expected, (sched, cust, expected)
        if "p" in txns:
            assert txns["p"].state in ("posted", "failed", "expired"), (sched, txns["p"].state)

    n, _ = il.explore(d, str(tmp_path / "work"), PayEnv, clients, common_checks, final, il.all_schedules([2, 1, 1, 1]))
    assert n == 60
