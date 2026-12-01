"""Closure tests: financial operations and refusal paths that the coverage measurement showed were never executed.

Every test asserts an observable outcome (a state, a balance, a refusal) and, where money could move, that the
books still balance afterwards. All data is synthetic.
"""
import pytest

from txengine import settlement
from txengine.errors import (AccountRestricted, DuplicateEntity, EngineDegraded, Forbidden, IllegalTransition, NotFound,
                             PeriodClosed, ProviderError, UnbalancedEntry, Unauthenticated, ValidationError)
from txengine.money import Money, check_minor, parse_amount, parse_rate
from txengine.providers import ReportFaults, SimulatedProvider


def books_balance(env):
    assert env.engine.check_invariants(env.platform) == []
    tot = {}
    for a in env.engine.state.accounts.values():
        tot[a.currency] = tot.get(a.currency, 0) + a.debits - a.credits
    assert all(v == 0 for v in tot.values())


def make_batch(penv, amounts, ref_prefix="d"):
    penv.wallet("cust", fund=50_000_000)
    ids = []
    for i, amt in enumerate(amounts):
        t, _ = penv.pay(f"p{i}", "cust", amt, ref=f"{ref_prefix}-{i}")
        ids.append(t["id"])
    penv.engine.pump()
    b = penv.engine.list_batches(penv.ops, penv.org)[0]
    penv.engine.close_batch(penv.ops, penv.org, b["id"])
    penv.engine.submit_batch(penv.ops, penv.org, b["id"])
    return b["id"], ids


def line(lid, ref, amount, status="settled", currency="USD", fee=0, date=None):
    return {"line_id": lid, "ref": ref, "amount": amount, "fee": fee, "currency": currency,
            "date": date or "2023-11-14", "status": status}


def item_refs(penv, bid):
    return {tid: it["ref"] for tid, it in penv.engine.state.batches[f"{penv.org}/{bid}"].items.items()}


# ------------------------------------------------------------------ settlement report kinds
def test_return_after_part_settlement_raises_an_exception_and_moves_no_money(penv):
    bid, (tid,) = make_batch(penv, ["100.00"])
    ref = item_refs(penv, bid)[tid]
    e = penv.engine
    e.reconcile_batch(penv.ops, penv.org, bid, [line("l1", ref, 4_000, "partial")])
    before = {a.id: (a.debits, a.credits) for a in e.state.accounts.values()}
    e.reconcile_batch(penv.ops, penv.org, bid, [line("l2", ref, 4_000, "returned")])
    kinds = {x["kind"] for x in e.list_exceptions(penv.ops, penv.org, bid)}
    assert "returned_after_settlement" in kinds and "partial_remainder" in kinds
    assert {a.id: (a.debits, a.credits) for a in e.state.accounts.values()} == before
    books_balance(penv)


def test_line_in_another_currency_is_an_exception_not_a_settlement(penv):
    bid, (tid,) = make_batch(penv, ["50.00"])
    ref = item_refs(penv, bid)[tid]
    penv.engine.reconcile_batch(penv.ops, penv.org, bid, [line("l1", ref, 5_000, currency="EUR")])
    xs = penv.engine.list_exceptions(penv.ops, penv.org, bid)
    assert [x["kind"] for x in xs] == ["currency_mismatch"]
    assert penv.engine.get_txn(penv.ops, penv.org, tid)["state"] == "posted"
    assert penv.bal("clearing") == 5_000                      # still waiting for its settlement
    books_balance(penv)


def test_reference_less_line_that_fits_two_items_is_ambiguous_and_never_guessed(penv):
    bid, ids = make_batch(penv, ["10.00", "10.00"])
    penv.engine.reconcile_batch(penv.ops, penv.org, bid, [line("l1", None, 1_000)])
    kinds = sorted(x["kind"] for x in penv.engine.list_exceptions(penv.ops, penv.org, bid))
    assert kinds.count("ambiguous") == 1 and kinds.count("unmatched_internal") == 2
    states = {penv.engine.get_txn(penv.ops, penv.org, t)["state"] for t in ids}
    assert states == {"posted"}                               # nothing settled by guessing
    books_balance(penv)


def test_batch_cannot_finalize_with_open_exceptions_or_before_reconciliation(penv):
    bid, (tid,) = make_batch(penv, ["20.00"])
    e = penv.engine
    with pytest.raises(IllegalTransition):
        e.finalize_batch(penv.ops, penv.org, bid)             # not reconciled yet
    e.reconcile_batch(penv.ops, penv.org, bid, [line("l1", "no-such-ref", 2_000)])
    with pytest.raises(IllegalTransition):
        e.finalize_batch(penv.ops, penv.org, bid)             # unresolved exceptions
    books_balance(penv)


def test_exception_resolution_rules(penv):
    bid, ids = make_batch(penv, ["20.00", "30.00"])
    e, o = penv.engine, penv.org
    refs = item_refs(penv, bid)
    short_tid = ids[0]
    e.reconcile_batch(penv.ops, o, bid, [line("l1", refs[short_tid], 1_000)])      # 10.00 for a 20.00 item: amount mismatch
    xs = {x["kind"]: x for x in e.list_exceptions(penv.ops, o, bid)}
    mism, unmatched = xs["amount_mismatch"], xs["unmatched_internal"]
    with pytest.raises(ValidationError):
        e.resolve_exception(penv.admin, o, mism["id"], "nonsense", "n")
    with pytest.raises(ValidationError):
        e.resolve_exception(penv.admin, o, mism["id"], "resolve", "")
    with pytest.raises(ValidationError):
        e.resolve_exception(penv.admin, o, unmatched["id"], "accept", "accept only fits amount differences")
    e.investigate_exception(penv.admin, o, mism["id"])
    e.resolve_exception(penv.admin, o, mism["id"], "accept", "write off the 10.00 shortfall")
    assert e.get_txn(penv.ops, o, short_tid)["state"] in ("settled", "partially_settled")
    # an item that never appeared in the report can be compensated (the payment is returned to the payer)
    e.resolve_exception(penv.admin, o, unmatched["id"], "compensate", "provider never reported it")
    assert e.get_txn(penv.ops, o, unmatched["txn_id"])["state"] == "compensated"
    head = e.head()
    e.resolve_exception(penv.admin, o, unmatched["id"], "requeue", "already resolved")      # resolving twice is a no-op
    assert e.head() == head
    books_balance(penv)


def test_requeue_moves_an_unreported_item_into_the_open_batch(penv):
    bid, (tid,) = make_batch(penv, ["20.00"])
    e, o = penv.engine, penv.org
    e.reconcile_batch(penv.ops, o, bid, [])
    x = e.list_exceptions(penv.ops, o, bid)[0]
    assert x["kind"] == "unmatched_internal"
    penv.pay("p-next", "cust", "5.00", ref="d-next")
    e.pump()                                                  # creates the new open batch the item will join
    e.resolve_exception(penv.admin, o, x["id"], "requeue", "send again in the next batch")
    open_batches = [b for b in e.list_batches(penv.ops, o) if b["state"] == "open"]
    assert len(open_batches) == 1 and tid in open_batches[0]["items"]
    books_balance(penv)


def test_report_validation_and_redelivery(penv):
    bid, (tid,) = make_batch(penv, ["20.00"])
    e, o = penv.engine, penv.org
    ref = item_refs(penv, bid)[tid]
    bad = [line("l1", ref, 100, status="odd"), line("l1", ref, -1), "not a line",
           {**line("l1", ref, 5), "extra": 1}, line("l1", 5, 5), line("l1", ref, 2**60),
           [line("dup", ref, 5), line("dup", ref, 5)]]
    for b in bad:
        with pytest.raises(ValidationError):
            e.reconcile_batch(penv.ops, o, bid, b if isinstance(b, list) else [b])
    with pytest.raises(ValidationError):
        e.reconcile_batch(penv.ops, o, bid, "not a list")
    b = e.state.batches[f"{o}/{bid}"]
    good = e.providers[b.provider].settlement_report(bid, settlement.batch_items_for_provider(b))
    e.reconcile_batch(penv.ops, o, bid, good)
    head = e.head()
    e.reconcile_batch(penv.ops, o, bid, good)                 # redelivery changes nothing
    assert e.head() == head
    e.finalize_batch(penv.ops, o, bid)
    e.finalize_batch(penv.ops, o, bid)                        # finalizing twice is a no-op
    with pytest.raises(IllegalTransition):
        e.reconcile_batch(penv.ops, o, bid, [line("l9", ref, 1)])
    books_balance(penv)


def test_reconcile_without_an_adapter_or_report_is_refused(penv):
    bid, _ = make_batch(penv, ["20.00"])
    del penv.engine.providers["alpha"]
    with pytest.raises(ValidationError):
        penv.engine.reconcile_batch(penv.ops, penv.org, bid)


# ------------------------------------------------------------------ provider handling in the processor
class UnknownErrorProvider(SimulatedProvider):
    """Fails every authorisation with an error whose outcome is unknown (the provider may have processed it)."""

    def authorize(self, request_id, amount, currency, destination):
        self.calls += 1
        raise ProviderError("gateway failure after submit", processed=None)


def test_unregistered_provider_is_skipped_then_routes_exhaust_and_funds_are_released(penv):
    penv.engine.providers.clear()
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    penv.engine.pump()
    t = penv.engine.get_txn(penv.ops, penv.org, t["id"])
    assert t["state"] == "failed"
    assert penv.engine.get_account(penv.admin, penv.org, "cust")["available"] == 100_000
    books_balance(penv)


def test_error_with_unknown_outcome_leaves_the_payment_authorized_and_blocks_failover(penv):
    bad = UnknownErrorProvider("alpha")
    penv.engine.providers["alpha"] = bad
    beta = penv.engine.providers["beta"]
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    r = penv.engine.pump()
    assert r["stuck"] == 1
    t = penv.engine.get_txn(penv.ops, penv.org, t["id"])
    assert t["state"] == "authorized" and beta.calls == 0 and [a["outcome"] for a in t["attempts"]] == ["unknown"]
    books_balance(penv)


def test_lookup_that_finds_the_payment_after_repeated_timeouts_captures_it_once(penv):
    alpha = SimulatedProvider("alpha", script=["timeout_after"] * 3)
    penv.engine.providers["alpha"] = alpha
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    penv.engine.pump()
    t = penv.engine.get_txn(penv.ops, penv.org, t["id"])
    assert t["state"] == "posted" and alpha.processed_count == 1 and t["provider_ref"].startswith("alpha-")
    books_balance(penv)


# ------------------------------------------------------------------ risk policy and routing
def test_velocity_amount_limit_denies_and_leaves_no_trace(penv):
    e, o = penv.engine, penv.org
    penv.wallet("cust", fund=10_000_000)
    penv.wallet("dst")
    e.set_policy(penv.admin, o, {"rules": [{"type": "velocity", "currency": "USD", "window_ms": 60_000, "max_amount": 100_000}]})
    ok, _ = penv.transfer("t1", "cust", "dst", "800.00")
    assert ok["state"] == "posted"
    seq = e.state.head_seq
    denied, _ = penv.transfer("t2", "cust", "dst", "300.00")
    assert denied["state"] == "rejected" and penv.bal("dst") == 80_000
    penv.clock.advance(61_000)                                # outside the window the same request passes
    again, _ = penv.transfer("t3", "cust", "dst", "300.00")
    assert again["state"] == "posted" and e.state.head_seq > seq
    books_balance(penv)


@pytest.mark.parametrize("policy", [
    {"rules": [{"type": "max_amount", "currency": "USD", "limit": 1}] * 51},
    {"rules": [{"type": "mystery"}]},
    {"rules": [{"type": "velocity", "currency": "USD", "window_ms": 1000}]},
    {"rules": [{"type": "approval", "currency": "USD", "above": 1, "approvals": 9}]},
    {"rules": [{"type": "blocked_destination", "countries": "US"}]},
    {"rules": [{"type": "max_amount", "currency": "USD", "limit": 5, "surprise": 1}]},
    {"rules": "nope"},
])
def test_invalid_policies_are_refused_without_effect(env, policy):
    seq = env.engine.state.head_seq
    with pytest.raises(ValidationError):
        env.engine.set_policy(env.admin, env.org, policy)
    assert env.engine.state.head_seq == seq


@pytest.mark.parametrize("cfg", [
    {"rules": [{"name": "x", "match": {"currency": ["USD"]}, "providers": ["alpha"], "customer_fee": {"bps": -1}}]},
    {"rules": [{"name": "x", "match": {"currency": ["USD"]}, "providers": ["alpha"], "customer_fee": {"surprise": 1}}]},
    {"rules": [{"name": "x", "match": {"currency": ["USD"]}, "providers": ["alpha"], "customer_fee": {"min": 9, "max": 1}}]},
    {"rules": [{"name": "x", "match": {}, "providers": ["alpha"], "customer_fee": {}, "surprise": 1}]},
    {"rules": [{"name": "x", "match": {"surprise": 1}, "providers": ["alpha"], "customer_fee": {}}]},
    {"rules": [{"name": "x", "match": {"currency": "USD"}, "providers": ["alpha"], "customer_fee": {}}]},
    {"rules": [{"name": "x", "match": {"min_amount": -1}, "providers": ["alpha"], "customer_fee": {}}]},
    {"rules": [{"name": "x", "match": {}, "providers": [], "customer_fee": {}}]},
    {"rules": [{"name": "x", "match": {}, "providers": ["a", "a"], "customer_fee": {}}]},
    {"rules": [], "provider_fees": {}, "tolerance": {"surprise": 1}},
])
def test_invalid_routing_configuration_is_refused(env, cfg):
    with pytest.raises(ValidationError):
        env.engine.set_routing(env.admin, env.org, cfg)


def test_payment_with_no_matching_route_is_refused(penv):
    penv.wallet("cust", fund=100_000)
    penv.engine.set_routing(penv.admin, penv.org, {"rules": [{"name": "big", "match": {"currency": ["USD"], "min_amount": 1_000_000,
                                                                                         "country": ["DE"]},
                                                              "providers": ["alpha"], "customer_fee": {}}],
                                                   "provider_fees": {}, "tolerance": {}, "max_attempts": 3})
    with pytest.raises(ValidationError):
        penv.pay("p1", "cust", "10.00")
    books_balance(penv)


def test_settlement_and_fx_account_configuration_is_validated(env):
    e, a, o = env.engine, env.admin, env.org
    e.open_account(a, o, "bank", "bank", "USD", "asset", allow_negative=True)
    e.open_account(a, o, "clr", "clr", "USD", "liability", allow_negative=True)
    e.open_account(a, o, "fee", "fee", "USD", "revenue", allow_negative=True)
    e.open_account(a, o, "pfe", "pfe", "USD", "expense", allow_negative=True)
    e.open_account(a, o, "wo", "wo", "USD", "expense", allow_negative=True)
    e.open_account(a, o, "strict", "strict", "USD", "liability")           # cannot go negative
    e.open_account(a, o, "cap", "cap", "USD", "liability")
    good = {"USD": {"clearing": "clr", "bank": "bank", "fee_revenue": "fee", "provider_fee_expense": "pfe", "writeoff": "wo"}}
    for bad in ({"USD": {**good["USD"], "clearing": "strict"}},      # may not go negative
                {"USD": {**good["USD"], "bank": "clr"}},              # wrong account type for the role
                {"USD": {**good["USD"], "writeoff": "clr"}},          # write-off must be revenue or expense
                {"USD": {**good["USD"], "clearing": "missing"}}):
        with pytest.raises(ValidationError):
            e.set_settlement_accounts(a, o, bad)
    e.set_settlement_accounts(a, o, good)
    head = e.head()
    e.set_settlement_accounts(a, o, good)                              # same value again: no new version
    assert e.head() == head
    with pytest.raises(ValidationError):
        e.set_fx_accounts(a, o, {"USD": "strict"})
    with pytest.raises(ValidationError):
        e.set_fx_accounts(a, o, {"USD": "missing"})


# ------------------------------------------------------------------ engine and ledger refusal paths
def test_hold_expiry_releases_reserved_funds_and_holds_are_readable(env):
    e, a, o = env.engine, env.admin, env.org
    env.wallet("w1", fund=100_000)
    now = env.clock.now_ms()
    e.place_hold(env.ops, o, "h1", "w1", 40_000, "reserve", now + 1_000)
    assert e.get_account(a, o, "w1")["available"] == 60_000
    assert e.get_hold(env.ops, o, "h1")["state"] == "active"
    env.clock.advance(5_000)
    assert e.expire_due() == 1
    assert e.get_hold(env.ops, o, "h1")["state"] == "expired" and e.get_account(a, o, "w1")["available"] == 100_000
    with pytest.raises(NotFound):
        e.get_hold(env.ops, o, "nope")
    books_balance(env)


def test_transaction_owned_hold_cannot_be_released_by_hand(penv):
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "10.00")
    with pytest.raises(ValidationError):
        penv.engine.release_hold(penv.ops, penv.org, t["hold_id"])
    books_balance(penv)


def test_identity_refusals(env):
    e, p = env.engine, env.platform
    with pytest.raises(Forbidden):
        e.bootstrap("second-admin")
    with pytest.raises(NotFound):
        e.create_principal(p, "no-such-org", "x1", ["operator"])
    with pytest.raises(NotFound):
        e.revoke_token(p, "k-doesnotexist")
    with pytest.raises(NotFound):
        e.issue_token(p, "ghost")
    with pytest.raises(Unauthenticated):
        e.principal_info("ghost")
    with pytest.raises(ValidationError):
        e.create_principal(p, None, "x2", ["operator"])                  # org roles need an organisation
    with pytest.raises(Forbidden):
        e.create_principal(env.admin, None, "x3", ["platform_admin"])    # only platform administrators create them


def test_ledger_refusals_and_idempotent_repeats(env):
    e, a, o = env.engine, env.admin, env.org
    e.open_account(a, o, "x", "X", "USD", "liability")
    e.open_account(a, o, "x", "X", "USD", "liability")                    # identical repeat: no-op
    with pytest.raises(DuplicateEntity):
        e.open_account(a, o, "x", "X renamed", "USD", "liability")
    e.close_account(a, o, "x")
    with pytest.raises(ValidationError):
        e.open_account(a, o, "child", "C", "USD", "liability", parent="x")   # parent closed
    with pytest.raises(AccountRestricted):
        e.place_hold(env.ops, o, "h", "x", 1)
    e.open_period(a, o, "2023", "2023-01-01", "2023-12-31")               # identical repeat
    with pytest.raises(DuplicateEntity):
        e.open_period(a, o, "2023", "2023-01-01", "2023-06-30")
    e.record_fx_rate(a, o, "r1", "USD", "EUR", "0.9")
    e.record_fx_rate(a, o, "r1", "USD", "EUR", "0.9")
    with pytest.raises(DuplicateEntity):
        e.record_fx_rate(a, o, "r1", "USD", "EUR", "0.8")
    with pytest.raises(ValidationError):
        e.record_fx_rate(a, o, "r2", "USD", "EUR", "0.9", valid_from_ms=-1)
    with pytest.raises(ValidationError):
        e.record_fx_rate(a, o, "r2", "USD", "EUR", "0.9", source="")
    env.wallet("y", fund=1_000)
    env.wallet("z")
    with pytest.raises(ValidationError):
        e.post_entry(a, o, "bad-kind", [{"account": "y", "side": "D", "amount": 1, "currency": "USD"},
                                        {"account": "z", "side": "C", "amount": 1, "currency": "USD"}], "2023-11-14", kind="chargeback")
    with pytest.raises(ValidationError):
        e.post_entry(a, o, "bad-line", [{"account": "y", "side": "D", "amount": 1, "currency": "USD", "extra": 1},
                                        {"account": "z", "side": "C", "amount": 1, "currency": "USD"}], "2023-11-14")
    with pytest.raises(UnbalancedEntry):
        e.post_entry(a, o, "unbal", [{"account": "y", "side": "D", "amount": 2, "currency": "USD"},
                                     {"account": "z", "side": "C", "amount": 1, "currency": "USD"}], "2023-11-14")
    with pytest.raises(NotFound):
        e.reverse_entry(a, o, "no-such-entry", "rev", "2023-11-14", "x")
    with pytest.raises(NotFound):
        e.get_entry(a, o, "no-such-entry")
    with pytest.raises(PeriodClosed):
        e.post_entry(a, o, "wrong-year", [{"account": "y", "side": "D", "amount": 1, "currency": "USD"},
                                          {"account": "z", "side": "C", "amount": 1, "currency": "USD"}], "2031-01-01")
    books_balance(env)


def test_transaction_request_validation(penv):
    penv.wallet("cust", fund=1_000_000)
    penv.wallet("dst")
    penv.engine.open_account(penv.admin, penv.org, "asset1", "asset", "USD", "asset", allow_negative=True)
    penv.engine.open_account(penv.admin, penv.org, "closed", "closed", "USD", "liability")
    penv.engine.close_account(penv.admin, penv.org, "closed")
    penv.engine.open_account(penv.admin, penv.org, "closed-src", "closed", "USD", "liability")
    penv.engine.close_account(penv.admin, penv.org, "closed-src")
    base = {"kind": "transfer", "src": "cust", "dst": "dst", "amount": "1.00", "currency": "USD"}
    cases = [({**base, "src": "closed-src"}, AccountRestricted), ({**base, "dst": "closed"}, AccountRestricted),
             ({**base, "memo": "x" * 301}, ValidationError), ({**base, "fx_rate_id": "r"}, ValidationError),
             ({**base, "surprise": 1}, ValidationError), ({**base, "kind": "swap"}, ValidationError),
             ({**base, "currency": "EUR"}, ValidationError), ({**base, "amount": "0"}, ValidationError),
             ({"kind": "payment", "src": "asset1", "amount": "1.00", "currency": "USD",
               "destination": {"country": "US", "reference": "r"}}, ValidationError),
             ({"kind": "payment", "src": "cust", "amount": "1.00", "currency": "USD",
               "destination": {"country": 5, "reference": "r"}}, ValidationError),
             ({"kind": "payment", "src": "cust", "amount": "1.00", "currency": "USD",
               "destination": {"country": "US", "reference": "r", "tags": ["x"] * 9}}, ValidationError)]
    seq = penv.engine.state.head_seq
    for i, (req, exc) in enumerate(cases):
        with pytest.raises(exc):
            penv.engine.submit(penv.ops, penv.org, f"v{i}", req)
    assert penv.engine.state.head_seq == seq                    # no refused request left any trace
    books_balance(penv)


def test_payment_state_guards(penv):
    penv.wallet("cust", fund=1_000_000)
    penv.wallet("dst")
    tr, _ = penv.transfer("t1", "cust", "dst", "5.00")
    from txengine import txn as txnmod
    st, now = penv.engine.state, penv.engine._now()
    assert txnmod.capture_payment(st, now, penv.org, tr["id"], "ref") == []      # capturing something already posted is a no-op
    with pytest.raises(IllegalTransition):
        txnmod.fail_payment(st, now, penv.org, tr["id"], "fail", "x")
    pend, _ = penv.pay("p1", "cust", "5.00")
    with pytest.raises(IllegalTransition):
        txnmod.compensate(st, now, penv.org, pend["id"], "not posted yet")       # authorised, not posted
    books_balance(penv)


def test_fx_transfer_with_inverse_rate_and_missing_clearing_accounts(env):
    e, a, o = env.engine, env.admin, env.org
    env.wallet("usd", "USD", fund=100_000)
    env.wallet("eur", "EUR")
    e.record_fx_rate(a, o, "eurusd", "EUR", "USD", "1.25")
    with pytest.raises(ValidationError):
        env.transfer("fx1", "usd", "eur", "10.00", fx_rate_id="eurusd")                      # clearing accounts not configured
    with pytest.raises(ValidationError):
        env.transfer("fx0", "usd", "eur", "10.00")                                           # cross-currency needs a rate
    e.open_account(a, o, "fx-usd", "fx", "USD", "liability", allow_negative=True)
    e.open_account(a, o, "fx-eur", "fx", "EUR", "liability", allow_negative=True)
    e.set_fx_accounts(a, o, {"USD": "fx-usd", "EUR": "fx-eur"})
    t, _ = e.submit(env.ops, o, "fx2", {"kind": "transfer", "src": "usd", "dst": "eur", "amount": "10.00", "currency": "USD",
                                         "fx_rate_id": "eurusd"})
    assert t["state"] == "posted" and env.bal("eur") == 800                                  # 10.00 USD at 1 EUR = 1.25 USD
    for lines, fx, exc in (([("usd", "D", 100, "USD"), ("fx-usd", "C", 100, "USD"), ("fx-eur", "D", 80, "EUR"), ("eur", "C", 80, "EUR")], "nope", NotFound),
                           ([("usd", "D", 100, "USD"), ("fx-usd", "C", 100, "USD"), ("fx-eur", "D", 80, "EUR"), ("eur", "C", 80, "EUR")], None, ValidationError)):
        with pytest.raises(exc):
            e.post_entry(a, o, "xe", [{"account": ac, "side": sd, "amount": am, "currency": cc} for ac, sd, am, cc in lines],
                         "2023-11-14", fx_rate_id=fx)
    e.record_fx_rate(a, o, "gbpusd", "GBP", "USD", "1.30")
    with pytest.raises(ValidationError):
        e.post_entry(a, o, "xe2", [{"account": ac, "side": sd, "amount": am, "currency": cc} for ac, sd, am, cc in
                                   [("usd", "D", 100, "USD"), ("fx-usd", "C", 100, "USD"), ("fx-eur", "D", 80, "EUR"), ("eur", "C", 80, "EUR")]],
                     "2023-11-14", fx_rate_id="gbpusd")                                      # rate does not cover these currencies
    books_balance(env)


# ------------------------------------------------------------------ arithmetic
def test_money_edges():
    assert parse_amount("-1.50", "USD", allow_negative=True) == -150
    with pytest.raises(ValidationError):
        parse_amount("-1.50", "USD")
    with pytest.raises(ValidationError):
        check_minor(10**19)
    with pytest.raises(ValidationError):
        check_minor(True)
    m = Money.of("10.00", "USD")
    assert m.to("EUR", __import__("fractions").Fraction(9, 10)) == Money.of("9.00", "EUR")
    parts = m.allocate([1, 1, 1])
    assert sum(p.minor for p in parts) == 1000 and [p.minor for p in parts] == [334, 333, 333]
    with pytest.raises(ValidationError):
        parse_rate("0")
    with pytest.raises(ValidationError):
        Money.of("1.00", "USD") + Money.of("1.00", "EUR")
