"""Regression tests for defects confirmed in the Round IV independent review (D-020 to D-024).

Each test fails on commit 3013dbc and passes after the corresponding fix. All data is synthetic.
"""
import errno

import pytest

from helpers import Env, PayEnv
from txengine.errors import IllegalTransition, ValidationError
from txengine.integrity import invariants
from txengine.money import MAX_MINOR
from txengine.wal import Hooks


# ---- D-020: a lost dispute and a reversal of the same transfer returned the money twice ----------
def lost_dispute(env):
    e = env.engine
    env.wallet("payer", fund=100_000)
    env.wallet("payee")
    t, _ = env.transfer("tx", "payer", "payee", "400.00")
    e.open_dispute(env.ops, env.org, "d1", t["id"], "fraud")
    e.advance_dispute(env.admin, env.org, "d1", "review")
    return t


def test_a_transfer_with_a_lost_dispute_cannot_also_be_reversed(env):
    """The chargeback already returned the funds; a reversal would pay the payer a second time."""
    e = env.engine
    t = lost_dispute(env)
    e.advance_dispute(env.admin, env.org, "d1", "lose")
    assert (env.bal("payer"), env.bal("payee")) == (100_000, 0)
    with pytest.raises(IllegalTransition):
        e.reverse_txn(env.admin, env.org, t["id"], "customer asked", force=True)
    assert (env.bal("payer"), env.bal("payee")) == (100_000, 0)
    assert e.get_txn(env.admin, env.org, t["id"])["state"] == "posted"
    assert invariants(e.state) == []


def test_a_transfer_with_an_open_dispute_cannot_be_reversed(env):
    """Otherwise the dispute could still be lost afterwards and the chargeback would repeat the refund."""
    e = env.engine
    t = lost_dispute(env)
    with pytest.raises(IllegalTransition):
        e.reverse_txn(env.admin, env.org, t["id"], "customer asked", force=True)
    e.advance_dispute(env.admin, env.org, "d1", "win")
    assert e.reverse_txn(env.admin, env.org, t["id"], "customer asked", force=True)["state"] == "reversed"   # a won dispute no longer blocks it
    assert (env.bal("payer"), env.bal("payee")) == (100_000, 0)


def test_a_withdrawn_dispute_does_not_block_a_reversal(env):
    e = env.engine
    t = lost_dispute(env)
    e.advance_dispute(env.admin, env.org, "d1", "withdraw")
    assert e.reverse_txn(env.admin, env.org, t["id"], "customer asked")["state"] == "reversed"
    assert env.bal("payer") == 100_000


# ---- D-021: a retried submission failed once an account it named had been closed -------------------
def test_replaying_a_submission_after_its_destination_was_closed_returns_the_original(env):
    e = env.engine
    env.wallet("a", fund=100_000)
    env.wallet("b")
    first, dup = env.transfer("k1", "a", "b", "10.00")
    assert not dup and first["state"] == "posted"
    env.transfer("k2", "b", "a", "10.00")
    e.close_account(env.admin, env.org, "b")
    again, dup = env.transfer("k1", "a", "b", "10.00")           # the client never saw the first answer and retries
    assert dup and again["id"] == first["id"] and again["state"] == "posted"


def test_replaying_a_submission_after_its_source_was_closed_returns_the_original(env):
    e = env.engine
    env.wallet("a", fund=1_000)
    env.wallet("b")
    first, _ = env.transfer("k1", "a", "b", "10.00")           # spends the whole balance, so the account can be closed
    e.close_account(env.admin, env.org, "a")
    again, dup = env.transfer("k1", "a", "b", "10.00")
    assert dup and again["id"] == first["id"]


def test_a_new_submission_naming_a_closed_account_is_still_refused(env):
    from txengine.errors import AccountRestricted
    e = env.engine
    env.wallet("a", fund=1_000)
    env.wallet("b")
    e.close_account(env.admin, env.org, "b")
    with pytest.raises(AccountRestricted):
        env.transfer("fresh", "a", "b", "1.00")


def test_a_replay_with_a_different_body_after_closure_is_still_a_conflict(env):
    from txengine.errors import IdempotencyConflict
    e = env.engine
    env.wallet("a", fund=100_000)
    env.wallet("b")
    env.transfer("k1", "a", "b", "10.00")
    env.transfer("k2", "b", "a", "10.00")
    e.close_account(env.admin, env.org, "b")
    with pytest.raises(IdempotencyConflict):
        env.transfer("k1", "a", "b", "11.00")


# ---- D-022: MAX_MINOR was documented as the ceiling for any amount but not enforced -----------------
def two_lines(amount):
    return [{"account": "bank-USD", "side": "D", "amount": amount, "currency": "USD"},
            {"account": "x", "side": "C", "amount": amount, "currency": "USD"}]


def test_entry_line_amounts_are_bounded(env):
    env.wallet("x")
    env.system_accounts()
    e = env.engine
    with pytest.raises(ValidationError):
        e.post_entry(env.admin, env.org, "over", two_lines(MAX_MINOR + 1), "2023-11-14")
    e.post_entry(env.admin, env.org, "at-limit", two_lines(MAX_MINOR), "2023-11-14")
    assert env.bal("x") == MAX_MINOR


def test_hold_amounts_are_bounded(env):
    env.wallet("x")
    with pytest.raises(ValidationError):
        env.engine.place_hold(env.ops, env.org, "h", "x", MAX_MINOR + 1, "incoming")


def test_oversized_amounts_cannot_make_the_state_unserialisable(env):
    """Without a bound a tenant could post amounts whose sum exceeds the interpreter's integer-to-text
    limit, after which head(), checkpoints and verification fail for every organisation."""
    env.wallet("x")
    env.system_accounts()
    e = env.engine
    big = 10 ** 4299
    for i in range(12):
        with pytest.raises(ValidationError):
            e.post_entry(env.admin, env.org, f"big{i}", two_lines(big), "2023-11-14")
    assert e.head()["seq"] == e.state.head_seq
    assert e.checkpoint(env.platform)
    assert e.verify(env.platform)["ok"]


def test_fee_schedules_are_bounded(env):
    from txengine.routing import validate_fee
    with pytest.raises(ValidationError):
        validate_fee({"fixed": MAX_MINOR + 1})
    with pytest.raises(ValidationError):
        validate_fee({"bps": 10 ** 40})
    assert validate_fee({"fixed": MAX_MINOR, "bps": 10_000}) == {"fixed": MAX_MINOR, "bps": 10_000}


# ---- D-023: a settlement report line without an amount raised KeyError (HTTP 500) ----------------------
def test_a_report_line_without_an_amount_is_a_validation_error(tmp_path):
    env = PayEnv(tmp_path / "d")
    e = env.engine
    env.wallet("w", fund=1_000_000)
    env.pay("p1", "w", "100.00")
    e.pump()
    bid = e.list_batches(env.admin, env.org)[0]["id"]
    e.close_batch(env.admin, env.org, bid)
    e.submit_batch(env.admin, env.org, bid)
    head = e.head()
    with pytest.raises(ValidationError):
        e.reconcile_batch(env.admin, env.org, bid, [{"line_id": "l1", "status": "settled", "date": "2023-11-14"}])
    assert e.head() == head
    e.close()


# ---- D-024: a failed automatic checkpoint turned a durable commit into an error --------------------------
class FailCheckpoint(Hooks):
    def __init__(self):
        self.armed = False

    def hit(self, point, **ctx):
        if self.armed and point == "ckpt.begin":
            raise OSError(errno.ENOSPC, "no space left on device")


def test_a_failed_automatic_checkpoint_does_not_fail_the_command_that_triggered_it(tmp_path):
    hooks = FailCheckpoint()
    env = Env(tmp_path / "d", hooks=hooks, checkpoint_every=1)
    env.wallet("a", fund=1_000)
    env.wallet("b")
    hooks.armed = True
    t, dup = env.transfer("k", "a", "b", "1.00")                # the commit is durable; only the accelerator failed
    assert not dup and t["state"] == "posted"
    assert env.engine.metrics.render().count("checkpoint_failures") >= 1
    seq = env.engine.state.head_seq
    hooks.armed = False
    again, dup = env.transfer("k", "a", "b", "1.00")
    assert dup and again["id"] == t["id"] and env.engine.state.head_seq == seq
    env = env.reopen()
    assert env.bal("b") == 100 and invariants(env.engine.state) == []
    env.engine.close()


# ---- D-025: amounts and rates accepted digits from other scripts and stored the text as sent -------------
@pytest.mark.parametrize("text", ["\u0661\u0662.\u0663\u0664", "\uff11\uff10\uff10.\uff10\uff10", "1\u0663.00"])
def test_amounts_and_rates_accept_ascii_digits_only(text):
    from txengine.money import parse_amount, parse_rate
    with pytest.raises(ValidationError):
        parse_amount(text, "USD")
    with pytest.raises(ValidationError):
        parse_rate(text)
    assert parse_amount("12.34", "USD") == 1234
