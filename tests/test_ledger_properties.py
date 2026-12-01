"""Stateless hypothesis properties of the ledger invariants.

(The stateful machine in test_properties.py explores long interleaved histories; these
properties each pin one invariant and are cheap enough to run with many examples.)
"""
import os
import shutil
import tempfile

from hypothesis import HealthCheck, given, settings, strategies as st

from helpers import Env
from txengine.errors import InsufficientFunds, TxError, UnbalancedEntry
from txengine.integrity import invariants
from txengine.state import State
from txengine.store import Store

SET = dict(max_examples=int(os.environ.get("PROP_EXAMPLES", "100")), deadline=None, suppress_health_check=list(HealthCheck))
NAMES = ["a", "b", "c", "d"]


class Sandbox:
    """A throw-away engine in a temp directory, removed on exit."""

    def __enter__(self):
        self.root = tempfile.mkdtemp(prefix="txe-prop-")
        self.env = Env(self.root + "/d")
        return self.env

    def __exit__(self, *exc):
        try:
            self.env.engine.close()
        finally:
            shutil.rmtree(self.root, ignore_errors=True)


def wal_bytes(env):
    out = b""
    for _, path in env.engine.store.wal.segments():
        with open(path, "rb") as f:
            out += f.read()
    return out


@st.composite
def balanced_entry(draw):
    """Debit lines and credit lines over the same accounts, adjusted so the totals agree exactly."""
    n_d, n_c = draw(st.integers(1, 3)), draw(st.integers(1, 3))
    debits = [(draw(st.sampled_from(NAMES)), draw(st.integers(1, 10**6))) for _ in range(n_d)]
    credits = [(draw(st.sampled_from(NAMES)), draw(st.integers(1, 10**6))) for _ in range(n_c)]
    diff = sum(a for _, a in debits) - sum(a for _, a in credits)
    if diff > 0:
        credits.append((draw(st.sampled_from(NAMES)), diff))
    elif diff < 0:
        debits.append((draw(st.sampled_from(NAMES)), -diff))
    return ([{"account": a, "side": "D", "amount": m, "currency": "USD"} for a, m in debits] +
            [{"account": a, "side": "C", "amount": m, "currency": "USD"} for a, m in credits])


def open_free_accounts(env):
    for n in NAMES:
        env.engine.open_account(env.admin, env.org, n, n, "USD", "asset", allow_negative=True)


@settings(**SET)
@given(entries=st.lists(balanced_entry(), min_size=1, max_size=12))
def test_every_balanced_journal_stays_balanced_and_reconciles(entries):
    with Sandbox() as env:
        open_free_accounts(env)
        e = env.engine
        for i, lines in enumerate(entries):
            e.post_entry(env.admin, env.org, f"e{i}", lines, "2023-11-14", "synthetic")
        tb = e.trial_balance(env.admin, env.org, "2023-12-31")
        assert tb["balanced"] and tb["totals"]["USD"]["debits"] == tb["totals"]["USD"]["credits"]
        assert invariants(e.state) == []
        for n in NAMES:                                              # each cached balance equals a recomputation from the entries
            d = sum(ln["amount"] for en in e.state.entries.values() for ln in en.lines if ln["account"] == n and ln["side"] == "D")
            c = sum(ln["amount"] for en in e.state.entries.values() for ln in en.lines if ln["account"] == n and ln["side"] == "C")
            assert e.get_account(env.admin, env.org, n)["balance"] == d - c


@settings(**SET)
@given(lines=balanced_entry(), bump=st.integers(1, 10**6), pos=st.integers(0, 10))
def test_any_unbalanced_variant_is_rejected_without_a_trace(lines, bump, pos):
    with Sandbox() as env:
        open_free_accounts(env)
        before, journal = env.engine.head(), wal_bytes(env)
        lines[pos % len(lines)]["amount"] += bump
        try:
            env.engine.post_entry(env.admin, env.org, "bad", lines, "2023-11-14")
            raise AssertionError("unbalanced entry accepted")
        except UnbalancedEntry:
            pass
        assert env.engine.head() == before and wal_bytes(env) == journal


@settings(**SET)
@given(ops=st.lists(st.tuples(st.sampled_from(NAMES[:3]), st.sampled_from(NAMES[:3]), st.integers(1, 30_000)), min_size=1, max_size=25))
def test_no_account_without_an_overdraft_limit_ever_goes_negative(ops):
    with Sandbox() as env:
        for n in NAMES[:3]:
            env.wallet(n, fund=20_000)
        total = 60_000
        for i, (s, d, minor) in enumerate(ops):
            if s == d:
                continue
            t, _ = env.transfer(f"t{i}", s, d, f"{minor // 100}.{minor % 100:02d}")
            assert t["state"] in ("posted", "failed")
            assert all(env.bal(n) >= 0 for n in NAMES[:3])
            assert sum(env.bal(n) for n in NAMES[:3]) == total       # funds are neither created nor destroyed


@settings(**SET)
@given(keys=st.lists(st.tuples(st.sampled_from(["k1", "k2", "k3"]), st.sampled_from(["1.00", "2.00"])), min_size=1, max_size=15))
def test_resubmission_never_adds_a_second_effect(keys):
    with Sandbox() as env:
        env.wallet("a", fund=100_000)
        env.wallet("b")
        first = {}
        for key, amount in keys:
            head = env.engine.head()
            try:
                t, dup = env.engine.submit(env.ops, env.org, key, {"kind": "transfer", "src": "a", "dst": "b", "amount": amount, "currency": "USD"})
            except TxError as exc:
                assert exc.code == "idempotency_key_reuse" and first[key] != amount and env.engine.head() == head
                continue
            if key in first:
                assert dup and first[key] == amount and env.engine.head() == head
            else:
                assert not dup
                first[key] = amount
        moved = sum(int(float(a) * 100) for a in first.values())
        assert env.bal("b") == moved and env.bal("a") == 100_000 - moved


@settings(**SET)
@given(entries=st.lists(balanced_entry(), min_size=2, max_size=8), pick=st.data())
def test_reversal_preserves_history_and_nets_to_zero(entries, pick):
    with Sandbox() as env:
        open_free_accounts(env)
        e = env.engine
        for i, lines in enumerate(entries):
            e.post_entry(env.admin, env.org, f"e{i}", lines, "2023-11-14")
        i = pick.draw(st.integers(0, len(entries) - 1))
        before_entry = e.get_entry(env.admin, env.org, f"e{i}")
        balances = {n: e.get_account(env.admin, env.org, n)["balance"] for n in NAMES}
        journal = wal_bytes(env)
        rev = e.reverse_entry(env.admin, env.org, f"e{i}", "rev", "2023-11-15", "synthetic reversal")
        after_entry = e.get_entry(env.admin, env.org, f"e{i}")
        assert {k: v for k, v in after_entry.items() if k != "reversed_by"} == {k: v for k, v in before_entry.items() if k != "reversed_by"}
        assert after_entry["reversed_by"] == "rev" and rev["reverses"] == f"e{i}"
        assert wal_bytes(env).startswith(journal) and len(wal_bytes(env)) > len(journal)       # append-only journal
        net = {n: 0 for n in NAMES}
        for ln in before_entry["lines"]:
            net[ln["account"]] += ln["amount"] if ln["side"] == "D" else -ln["amount"]
        for n in NAMES:                                             # the reversal exactly cancels the original
            assert e.get_account(env.admin, env.org, n)["balance"] == balances[n] - net[n]
        assert invariants(e.state) == []


@settings(**SET)
@given(entries=st.lists(balanced_entry(), min_size=2, max_size=10), data=st.data())
def test_replay_reproduces_live_state_and_every_historical_prefix(entries, data):
    with Sandbox() as env:
        open_free_accounts(env)
        e = env.engine
        for i, lines in enumerate(entries):
            e.post_entry(env.admin, env.org, f"e{i}", lines, "2023-11-14")
        assert e.store.rebuild_state().digest() == e.state.digest()
        seq = data.draw(st.integers(0, e.state.head_seq))
        prefix = State()
        for ev in e.store.iter_events(1):
            if ev["seq"] > seq:
                break
            prefix.apply(ev)
        expected = {a.id: a.balance for a in prefix.accounts.values() if a.org == env.org}
        assert e.state_at(env.platform, env.org, seq)["balances"] == expected
        if expected:
            n = data.draw(st.sampled_from(sorted(expected)))
            assert e.balance_as_of(env.admin, env.org, n, seq=seq) == expected[n]
        e.close()
        again = Env(env.engine.store.path)                          # a restart reproduces the very same state
        assert again.engine.state.digest() == e.state.digest()
        again.engine.close()


@settings(**SET)
@given(ops=st.lists(st.tuples(st.sampled_from(["pay", "xfer", "hold", "reverse"]), st.integers(1, 20_000)), min_size=1, max_size=18))
def test_journal_is_strictly_append_only_across_any_command_sequence(ops):
    with Sandbox() as env:
        env.wallet("a", fund=100_000)
        env.wallet("b")
        e, prev = env.engine, wal_bytes(env)
        for i, (kind, minor) in enumerate(ops):
            amount = f"{minor // 100}.{minor % 100:02d}"
            try:
                if kind == "xfer":
                    env.transfer(f"x{i}", "a", "b", amount)
                elif kind == "hold":
                    e.place_hold(env.ops, env.org, f"h{i}", "a", minor)
                elif kind == "reverse":
                    posted = [t for t in e.state.txns.values() if t.state == "posted"]
                    if posted:
                        e.reverse_txn(env.admin, env.org, posted[-1].id, "synthetic")
                else:
                    env.transfer(f"y{i}", "b", "a", amount)
            except (TxError,):
                pass
            cur = wal_bytes(env)
            assert cur.startswith(prev), "an existing journal byte changed"
            prev = cur
        assert invariants(e.state) == []
