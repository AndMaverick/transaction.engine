import pytest

from txengine.errors import Forbidden, IllegalTransition, InsufficientFunds, ValidationError


def setup(env, payee_balance=0):
    env.wallet("payer", fund=100_000)
    env.wallet("payee", fund=payee_balance) if payee_balance else env.wallet("payee")
    t, _ = env.transfer("tx", "payer", "payee", "400.00")
    return t


def test_dispute_won_releases_reserve_and_leaves_funds(env):
    e = env.engine
    t = setup(env)
    d = e.open_dispute(env.ops, env.org, "d1", t["id"], "item not received")
    assert d["state"] == "opened" and d["amount"] == 40_000
    assert e.get_account(env.ops, env.org, "payee")["available"] == 0          # reserved while disputed
    for trig in ("request_evidence", "submit_evidence", "win"):
        d = e.advance_dispute(env.admin, env.org, "d1", trig)
    assert d["state"] == "won"
    assert e.get_account(env.ops, env.org, "payee")["available"] == 40_000 and env.bal("payer") == 60_000


def test_dispute_lost_posts_a_chargeback_without_editing_history(env):
    e = env.engine
    t = setup(env)
    original = e.get_entry(env.admin, env.org, f"e-{t['id']}")
    e.open_dispute(env.ops, env.org, "d1", t["id"], "fraud")
    e.advance_dispute(env.admin, env.org, "d1", "review")
    d = e.advance_dispute(env.admin, env.org, "d1", "lose")
    assert d["state"] == "lost" and d["outcome_entry"] == "cb-d1"
    assert env.bal("payer") == 100_000 and env.bal("payee") == 0
    assert e.get_entry(env.admin, env.org, f"e-{t['id']}")["lines"] == original["lines"]
    assert e.get_account(env.ops, env.org, "payee")["available"] == 0 and e.state.holds[f"{env.org}/h-d1"].state == "captured"
    with pytest.raises(IllegalTransition):
        e.advance_dispute(env.admin, env.org, "d1", "win")                    # terminal


def test_chargeback_fails_when_payee_spent_the_funds_unless_forced(env):
    e = env.engine
    t = setup(env)
    env.wallet("elsewhere")
    env.transfer("spend", "payee", "elsewhere", "400.00")                    # spends everything before the dispute
    e.open_dispute(env.ops, env.org, "d1", t["id"], "late")
    e.advance_dispute(env.admin, env.org, "d1", "review")
    with pytest.raises(InsufficientFunds):
        e.advance_dispute(env.admin, env.org, "d1", "lose")
    d = e.advance_dispute(env.admin, env.org, "d1", "lose", force=True)
    assert d["state"] == "lost" and env.bal("payee") == -40_000


def test_one_active_dispute_per_transaction_and_withdrawal_releases(env):
    e = env.engine
    t = setup(env, payee_balance=1000)
    e.open_dispute(env.ops, env.org, "d1", t["id"], "r", amount=10_000)
    with pytest.raises(IllegalTransition):
        e.open_dispute(env.ops, env.org, "d2", t["id"], "again")
    assert e.open_dispute(env.ops, env.org, "d1", t["id"], "r", amount=10_000)["id"] == "d1"        # idempotent
    e.advance_dispute(env.admin, env.org, "d1", "withdraw")
    assert e.get_account(env.ops, env.org, "payee")["available"] == 41_000
    e.open_dispute(env.ops, env.org, "d2", t["id"], "new reason")
    with pytest.raises(ValidationError):
        e.open_dispute(env.ops, env.org, "d3", t["id"], "r", amount=0)


def test_only_posted_same_currency_transfers_can_be_disputed_and_roles_apply(env):
    e = env.engine
    env.wallet("payer", fund=1000)
    env.wallet("payee")
    t, _ = env.transfer("big", "payer", "payee", "500.00")                   # fails: insufficient funds
    assert t["state"] == "failed"
    with pytest.raises(IllegalTransition):
        e.open_dispute(env.ops, env.org, "d1", t["id"], "r")
    t2, _ = env.transfer("ok", "payer", "payee", "1.00")
    with pytest.raises(Forbidden):
        e.open_dispute(env.aud, env.org, "d1", t2["id"], "r")
    e.open_dispute(env.ops, env.org, "d1", t2["id"], "r")
    with pytest.raises(Forbidden):
        e.advance_dispute(env.ops, env.org, "d1", "lose")                    # only administrators decide outcomes
