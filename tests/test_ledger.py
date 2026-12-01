import pytest

from txengine.errors import (AccountRestricted, ConcurrencyConflict, DuplicateEntity, Forbidden, InsufficientFunds,
                             NotFound, PeriodClosed, UnbalancedEntry, ValidationError)


def L(account, side, amount, ccy="USD"):
    return {"account": account, "side": side, "amount": amount, "currency": ccy}


def post(env, eid, lines, date="2023-11-14", **kw):
    return env.engine.post_entry(env.admin, env.org, eid, lines, date, **kw)


def test_unbalanced_entries_are_rejected_and_leave_no_trace(env):
    env.wallet("a")
    env.system_accounts()
    before = env.engine.head()
    with pytest.raises(UnbalancedEntry):
        post(env, "e1", [L("a", "C", 100), L("bank-USD", "D", 99)])
    assert env.engine.head() == before


def test_entry_validation(env):
    env.wallet("a")
    env.wallet("b")
    for bad in ([L("a", "D", 100)], [L("a", "D", 0), L("b", "C", 0)], [L("a", "D", -5), L("b", "C", -5)],
                [L("a", "X", 5), L("b", "C", 5)], [{"account": "a", "side": "D", "amount": 1.5, "currency": "USD"}, L("b", "C", 1)],
                [L("a", "D", 5, "EUR"), L("b", "C", 5, "EUR")], "nope"):
        with pytest.raises((ValidationError, UnbalancedEntry)):
            post(env, "bad", bad)
    with pytest.raises(NotFound):
        post(env, "bad", [L("a", "D", 5), L("ghost", "C", 5)])


def test_overdraft_forbidden_unless_account_allows_it(env):
    env.wallet("a", fund=1000)
    env.wallet("b")
    env.wallet("neg", limit_negative=True)
    t, _ = env.transfer("k1", "a", "b", "10.01")
    assert t["state"] == "failed" and "insufficient" in t["reason"] and env.bal("a") == 1000 and env.bal("b") == 0
    with pytest.raises(InsufficientFunds):
        post(env, "direct", [L("a", "D", 1001), L("b", "C", 1001)])
    env.transfer("k2", "neg", "b", "5.00")
    assert env.bal("neg") == -500 and env.bal("b") == 500


def test_period_rules(env):
    env.wallet("a", fund=500)
    env.wallet("b")
    with pytest.raises(PeriodClosed):
        post(env, "x", [L("a", "D", 1), L("b", "C", 1)], date="2024-01-01")        # no period covers it
    env.engine.open_period(env.admin, env.org, "2024", "2024-01-01", "2024-12-31")
    with pytest.raises(ValidationError):
        env.engine.open_period(env.admin, env.org, "overlap", "2024-06-01", "2025-01-01")
    with pytest.raises(ValidationError):
        env.engine.close_period(env.admin, env.org, "2024")                         # earlier period still open
    post(env, "p1", [L("a", "D", 100), L("b", "C", 100)])
    closed = env.engine.close_period(env.admin, env.org, "2023")
    assert closed["state"] == "closed" and closed["trial_balance"]["USD"]["debits"] == closed["trial_balance"]["USD"]["credits"]
    with pytest.raises(PeriodClosed):
        post(env, "p2", [L("a", "D", 100), L("b", "C", 100)])                       # back-posting into closed period
    post(env, "p3", [L("a", "D", 100), L("b", "C", 100)], date="2024-02-01")
    assert env.engine.close_period(env.admin, env.org, "2023")["state"] == "closed"  # idempotent


def test_reversal_creates_a_new_entry_and_preserves_history(env):
    env.wallet("a", fund=1000)
    env.wallet("b")
    post(env, "move", [L("a", "D", 400), L("b", "C", 400)])
    original = env.engine.get_entry(env.admin, env.org, "move")
    rev = env.engine.reverse_entry(env.admin, env.org, "move", "rev1", "2023-11-14", "customer error")
    assert env.bal("a") == 1000 and env.bal("b") == 0
    assert rev["kind"] == "reversal" and rev["reverses"] == "move"
    again = env.engine.get_entry(env.admin, env.org, "move")
    assert again.pop("reversed_by") == "rev1" and original.pop("reversed_by") is None
    assert again == original                                    # the original entry is untouched
    with pytest.raises(DuplicateEntity):
        env.engine.reverse_entry(env.admin, env.org, "move", "rev2", "2023-11-14", "again")
    with pytest.raises(ValidationError):
        env.engine.reverse_entry(env.admin, env.org, "rev1", "rev3", "2023-11-14", "reversal of reversal")
    assert env.engine.reverse_entry(env.admin, env.org, "move", "rev1", "2023-11-14", "customer error")["id"] == "rev1"  # idempotent


def test_reversal_respects_funds_unless_forced_by_admin(env):
    env.wallet("a", fund=1000)
    env.wallet("b")
    post(env, "move", [L("a", "D", 400), L("b", "C", 400)])
    env.transfer("spend", "b", "a", "3.50")
    with pytest.raises(InsufficientFunds):
        env.engine.reverse_entry(env.admin, env.org, "move", "rev", "2023-11-14", "x")
    rev = env.engine.reverse_entry(env.admin, env.org, "move", "rev", "2023-11-14", "x", force=True)
    assert rev["forced"] is True and env.bal("b") == -350


def test_entry_idempotency_by_id(env):
    env.wallet("a", fund=1000)
    env.wallet("b")
    lines = [L("a", "D", 100), L("b", "C", 100)]
    post(env, "same", lines)
    head = env.engine.head()
    post(env, "same", lines)
    assert env.engine.head() == head
    with pytest.raises(DuplicateEntity):
        post(env, "same", [L("a", "D", 101), L("b", "C", 101)])


def test_account_hierarchy_rollup_and_leaf_only_posting(env):
    e = env.engine
    e.open_account(env.admin, env.org, "group", "Group", "USD", "liability")
    e.open_account(env.admin, env.org, "g1", "G1", "USD", "liability", parent="group")
    e.open_account(env.admin, env.org, "g2", "G2", "USD", "liability", parent="group")
    env.fund("g1", 700)
    env.fund("g2", 300)
    assert e.rollup(env.admin, env.org, "group")["USD"]["balance"] == 1000
    with pytest.raises(ValidationError):
        env.fund("group", 10)                                  # parents never take postings
    env.wallet("leaf", fund=5)
    with pytest.raises(ValidationError):
        e.open_account(env.admin, env.org, "child", "c", "USD", "liability", parent="leaf")   # parent already has postings
    with pytest.raises(ValidationError):
        e.close_account(env.admin, env.org, "group")


def test_restrictions_block_postings(env):
    env.wallet("a", fund=1000)
    env.wallet("b")
    env.engine.restrict_account(env.admin, env.org, "a", ["no_debit"])
    with pytest.raises(AccountRestricted):
        post(env, "r1", [L("a", "D", 1), L("b", "C", 1)])
    env.engine.restrict_account(env.admin, env.org, "a", ["frozen"])
    with pytest.raises(AccountRestricted):
        env.fund("a", 5)
    env.engine.restrict_account(env.admin, env.org, "a", [])
    env.fund("a", 5)


def test_close_account_requires_zero_balance(env):
    env.wallet("a", fund=10)
    with pytest.raises(ValidationError):
        env.engine.close_account(env.admin, env.org, "a")
    env.wallet("b")
    env.engine.close_account(env.admin, env.org, "b")
    with pytest.raises(AccountRestricted):
        env.fund("b", 1)


def test_holds_reduce_available_but_not_balance(env):
    e = env.engine
    env.wallet("a", fund=1000)
    h = e.place_hold(env.ops, env.org, "h1", "a", 600)
    acct = e.get_account(env.ops, env.org, "a")
    assert acct["balance"] == 1000 and acct["available"] == 400 and h["state"] == "active"
    with pytest.raises(InsufficientFunds):
        e.place_hold(env.ops, env.org, "h2", "a", 401)
    env.wallet("b")
    t, _ = env.transfer("k", "a", "b", "4.01")                          # needs 401 but only 400 is available
    assert t["state"] == "failed"
    e.place_hold(env.ops, env.org, "inc", "a", 50, kind="incoming")
    assert e.get_account(env.ops, env.org, "a")["pending"] == 50
    e.release_hold(env.ops, env.org, "h1")
    assert e.get_account(env.ops, env.org, "a")["available"] == 1000
    assert e.place_hold(env.ops, env.org, "inc", "a", 50, kind="incoming")["id"] == "inc"      # idempotent by id
    with pytest.raises(DuplicateEntity):
        e.place_hold(env.ops, env.org, "inc", "a", 51, kind="incoming")


def test_fx_entry_must_cite_matching_rate(env):
    e = env.engine
    env.wallet("usd", fund=100000)
    env.wallet("eur", ccy="EUR")
    e.open_account(env.admin, env.org, "fx-usd", "fx", "USD", "equity", allow_negative=True)
    e.open_account(env.admin, env.org, "fx-eur", "fx", "EUR", "equity", allow_negative=True)
    e.record_fx_rate(env.admin, env.org, "r1", "USD", "EUR", "0.9100")
    good = [L("usd", "D", 10000), L("fx-usd", "C", 10000), L("fx-eur", "D", 9100, "EUR"), L("eur", "C", 9100, "EUR")]
    with pytest.raises(ValidationError):
        post(env, "fx0", good)                                             # no rate cited
    with pytest.raises(ValidationError):
        post(env, "fx1", [*good[:2], L("fx-eur", "D", 9101, "EUR"), L("eur", "C", 9101, "EUR")], fx_rate_id="r1", kind="standard")
    post(env, "fx2", good, fx_rate_id="r1")
    assert env.bal("eur") == 9100 and env.bal("usd") == 90000
    # multi-currency money is conserved per currency
    tb = e.trial_balance(env.admin, env.org, "2023-12-31")
    assert tb["balanced"]


def test_cross_currency_transfer_through_fx_clearing(env):
    e = env.engine
    env.wallet("usd", fund=100000)
    env.wallet("eur", ccy="EUR")
    e.open_account(env.admin, env.org, "fx-usd", "fx", "USD", "equity", allow_negative=True)
    e.open_account(env.admin, env.org, "fx-eur", "fx", "EUR", "equity", allow_negative=True)
    e.set_fx_accounts(env.admin, env.org, {"USD": "fx-usd", "EUR": "fx-eur"})
    e.record_fx_rate(env.admin, env.org, "r1", "USD", "EUR", "0.9100")
    t, _ = env.transfer("x1", "usd", "eur", "100.00", fx_rate_id="r1")
    assert t["state"] == "posted" and env.bal("eur") == 9100
    # inverse quote direction
    e.record_fx_rate(env.admin, env.org, "r2", "EUR", "USD", "1.0989")
    t, _ = e.submit(env.ops, env.org, "x2", {"kind": "transfer", "src": "eur", "dst": "usd", "amount": "50.00", "currency": "EUR", "fx_rate_id": "r2"})
    assert t["state"] == "posted"
    with pytest.raises(ValidationError):
        env.transfer("x3", "usd", "eur", "1.00")                            # missing rate


def test_balance_as_of_reconstructs_history(env):
    e = env.engine
    env.wallet("a")
    env.wallet("b")
    env.fund("a", 1000)
    post(env, "m1", [L("a", "D", 100), L("b", "C", 100)], date="2023-03-01")
    seq_after_m1 = e.head()["seq"]
    post(env, "m2", [L("a", "D", 200), L("b", "C", 200)], date="2023-06-01")
    post(env, "m3", [L("a", "D", 50), L("b", "C", 50)], date="2023-04-01")      # back-dated within the open period
    assert e.balance_as_of(env.admin, env.org, "b", date="2023-02-01") == 0
    assert e.balance_as_of(env.admin, env.org, "b", date="2023-03-15") == 100
    assert e.balance_as_of(env.admin, env.org, "b", date="2023-04-15") == 150
    assert e.balance_as_of(env.admin, env.org, "b", date="2023-12-31") == 350
    assert e.balance_as_of(env.admin, env.org, "b", seq=seq_after_m1) == 100
    assert e.balance_as_of(env.admin, env.org, "a") == env.bal("a")


def test_optimistic_concurrency_on_accounts_and_restriction_changes(env):
    e = env.engine
    env.wallet("a", fund=1000)
    env.wallet("b")
    ver = e.get_account(env.admin, env.org, "a")["version"]
    post(env, "m1", [L("a", "D", 10), L("b", "C", 10)], expected_versions={"a": ver})
    with pytest.raises(ConcurrencyConflict):
        post(env, "m2", [L("a", "D", 10), L("b", "C", 10)], expected_versions={"a": ver})
    with pytest.raises(ConcurrencyConflict):
        e.restrict_account(env.admin, env.org, "a", ["frozen"], expected_version=ver)


def test_roles_gate_ledger_operations(env):
    e = env.engine
    env.wallet("a", fund=100)
    with pytest.raises(Forbidden):
        e.open_account(env.ops, env.org, "z", "z", "USD", "liability")
    with pytest.raises(Forbidden):
        e.post_entry(env.ops, env.org, "p", [L("a", "D", 1), L("a", "C", 1)], "2023-11-14")
    with pytest.raises(Forbidden):
        e.place_hold(env.aud, env.org, "h", "a", 1)
    with pytest.raises(Forbidden):
        e.submit(env.aud, env.org, "k", {"kind": "transfer", "src": "a", "dst": "a", "amount": "1.00", "currency": "USD"})


@pytest.mark.parametrize("value", ["acct\n", "acct ", "a/b", "", "x" * 65, "\nacct", "ac\x00ct", "é"])
def test_identifier_validation_is_anchored_strictly(env, value):
    """Regression D-001: a trailing newline used to satisfy a `$`-anchored identifier pattern."""
    with pytest.raises(ValidationError):
        env.engine.open_account(env.admin, env.org, value, "n", "USD", "liability")


def test_dates_are_anchored_strictly(env):
    env.wallet("a")
    env.wallet("b")
    with pytest.raises(ValidationError):
        post(env, "d1", [L("a", "D", 1), L("b", "C", 1)], date="2023-11-14\n")
