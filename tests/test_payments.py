import pytest

from txengine.errors import Forbidden, IllegalTransition, ValidationError
from txengine.providers import ProviderResult, SimulatedProvider


def balances(env):
    return {a["id"]: a["balance"] for a in env.engine.list_accounts(env.admin, env.org)}


def total_by_ccy(env):
    """Signed (debit positive) sum over all accounts: must be zero for every currency."""
    tot = {}
    for a in env.engine.state.accounts.values():
        tot[a.currency] = tot.get(a.currency, 0) + a.debits - a.credits
    return tot


def test_payment_happy_path_authorise_capture_settle(penv):
    e = penv.engine
    penv.wallet("cust", fund=1_000_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    assert t["state"] == "authorized" and t["fee"] == 60          # 0.5% of 100.00 = 50 + fixed 10
    acct = e.get_account(penv.admin, penv.org, "cust")
    assert acct["balance"] == 1_000_000 and acct["available"] == 1_000_000 - 10_060       # funds reserved, not yet debited
    assert e.outbox_stats()["pending"] == 1
    e.pump()
    t = e.get_txn(penv.ops, penv.org, t["id"])
    assert t["state"] == "posted" and t["hold_id"] is None and t["provider_ref"].startswith("alpha-")
    assert penv.bal("cust") == 1_000_000 - 10_060 and penv.bal("clearing") == 10_000 and penv.bal("fee-rev") == 60
    batches = e.list_batches(penv.ops, penv.org)
    assert len(batches) == 1 and batches[0]["items"][t["id"]]["amount"] == 10_000
    b = batches[0]
    e.close_batch(penv.ops, penv.org, b["id"])
    e.submit_batch(penv.ops, penv.org, b["id"])
    e.reconcile_batch(penv.ops, penv.org, b["id"])
    rep = e.reconciliation_report(penv.ops, penv.org, b["id"])
    assert rep["state"] == "reconciled" and rep["settled_total"] == 10_000 and rep["ledger_agrees"] and rep["open_exceptions"] == 0
    e.finalize_batch(penv.ops, penv.org, b["id"])
    assert e.get_txn(penv.ops, penv.org, t["id"])["state"] == "settled"
    assert penv.bal("clearing") == 0
    assert penv.bal("prov-fee") == 35                                # alpha: 0.3% of 100.00 = 30 + 5 fixed
    assert all(v == 0 for v in total_by_ccy(penv).values())


def test_provider_decline_releases_the_hold(penv):
    penv.engine.providers["alpha"] = SimulatedProvider("alpha", script=["decline"])
    penv.wallet("cust", fund=50_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    penv.engine.pump()
    t = penv.engine.get_txn(penv.ops, penv.org, t["id"])
    assert t["state"] == "failed" and "declined" in t["reason"]
    acct = penv.engine.get_account(penv.admin, penv.org, "cust")
    assert acct["balance"] == 50_000 and acct["available"] == 50_000
    assert penv.engine.list_batches(penv.ops, penv.org) == []


def test_insufficient_funds_for_amount_plus_fee_fails_without_effect(penv):
    penv.wallet("cust", fund=10_030)
    t, _ = penv.pay("p1", "cust", "100.00")
    assert t["state"] == "failed" and penv.bal("cust") == 10_030


def test_timeout_after_processing_retries_idempotently_without_double_payment(penv):
    alpha = SimulatedProvider("alpha", script=["timeout_after", "timeout_after"])
    penv.engine.providers["alpha"] = alpha
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    penv.engine.pump()
    t = penv.engine.get_txn(penv.ops, penv.org, t["id"])
    assert t["state"] == "posted"
    assert alpha.processed_count == 1 and alpha.calls == 3             # three calls, one real effect
    assert [a["outcome"] for a in t["attempts"]] == ["unknown", "unknown"]
    assert penv.bal("clearing") == 10_000


def test_failover_to_next_provider_only_when_definitely_not_processed(penv):
    penv.engine.providers["alpha"] = SimulatedProvider("alpha", script=["error_before"])
    beta = penv.engine.providers["beta"]
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    penv.engine.pump()
    t = penv.engine.get_txn(penv.ops, penv.org, t["id"])
    assert t["state"] == "posted" and t["provider_ref"].startswith("beta-") and beta.processed_count == 1
    assert penv.engine.list_batches(penv.ops, penv.org)[0]["provider"] == "beta"


def test_unknown_outcome_never_fails_over_and_blocks_expiry(penv):
    alpha = SimulatedProvider("alpha", script=["timeout_before"] * 50)
    alpha.lookup_down = True
    penv.engine.providers["alpha"] = alpha
    beta = penv.engine.providers["beta"]
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00", expires_ms=penv.clock.now_ms() + 1000)
    r = penv.engine.pump()
    assert r["stuck"] == 1
    t2 = penv.engine.get_txn(penv.ops, penv.org, t["id"])
    assert t2["state"] == "authorized" and beta.calls == 0             # no failover while the outcome is unknown
    penv.clock.advance(5000)
    assert penv.engine.expire_due() == 0                               # releasing funds could double pay
    assert penv.engine.get_txn(penv.ops, penv.org, t["id"])["state"] == "authorized"
    alpha._script.clear()
    alpha.lookup_down = False
    penv.engine.pump()
    assert penv.engine.get_txn(penv.ops, penv.org, t["id"])["state"] == "posted"


def test_lookup_resolves_unknown_when_provider_has_no_record(penv):
    alpha = SimulatedProvider("alpha", script=["timeout_before"] * 3)
    penv.engine.providers["alpha"] = alpha
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    penv.engine.pump()
    t = penv.engine.get_txn(penv.ops, penv.org, t["id"])
    assert t["state"] == "posted" and t["provider_ref"].startswith("beta-")   # lookup proved alpha never processed it
    assert alpha.processed_count == 0


def test_all_routes_exhausted_fails_and_releases_funds(penv):
    penv.engine.providers["alpha"] = SimulatedProvider("alpha", script=["error_before"])
    penv.engine.providers["beta"] = SimulatedProvider("beta", script=["error_before"])
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    penv.engine.pump()
    assert penv.engine.get_txn(penv.ops, penv.org, t["id"])["state"] == "failed"
    assert penv.engine.get_account(penv.admin, penv.org, "cust")["available"] == 100_000


def test_outbox_redelivery_after_lost_ack_is_harmless(penv):
    e = penv.engine
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    alpha = e.providers["alpha"]
    from txengine import processor
    real_ack = processor._ack
    processor._ack = lambda *a, **k: None                  # simulate a crash between effect and acknowledgement
    try:
        e.pump()
    finally:
        processor._ack = real_ack
    assert e.outbox_stats()["pending"] >= 1
    e.pump()                                               # redelivery
    e.pump()
    assert alpha.processed_count == 1 and penv.bal("clearing") == 10_000
    assert len(e.list_batches(penv.ops, penv.org)[0]["items"]) == 1
    assert e.outbox_stats()["pending"] == 0


def test_payment_validation(penv):
    penv.wallet("cust", fund=100_000)
    with pytest.raises(ValidationError):
        penv.engine.submit(penv.ops, penv.org, "k", {"kind": "payment", "src": "cust", "amount": "1.00", "currency": "USD"})
    with pytest.raises(ValidationError):
        penv.engine.submit(penv.ops, penv.org, "k", {"kind": "payment", "src": "cust", "amount": "1.00", "currency": "USD",
                                                       "destination": {"reference": ""}})
    penv.engine.open_account(penv.admin, penv.org, "eurw", "e", "EUR", "liability")
    with pytest.raises(ValidationError):                    # no settlement accounts for EUR
        penv.engine.submit(penv.ops, penv.org, "k", {"kind": "payment", "src": "eurw", "amount": "1.00", "currency": "EUR",
                                                       "destination": {"reference": "x"}})


def test_payment_policy_blocks_destination(penv):
    penv.wallet("cust", fund=100_000)
    penv.engine.set_policy(penv.admin, penv.org, {"rules": [{"type": "blocked_destination", "countries": ["XX"]}]})
    t, _ = penv.engine.submit(penv.ops, penv.org, "k", {"kind": "payment", "src": "cust", "amount": "1.00", "currency": "USD",
                                                          "destination": {"country": "XX", "reference": "r"}})
    assert t["state"] == "rejected" and penv.bal("cust") == 100_000


def test_reversing_a_captured_payment_before_batching_closes(penv):
    e = penv.engine
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "100.00")
    e.pump()
    e.reverse_txn(penv.admin, penv.org, t["id"], "customer cancelled")
    assert penv.bal("cust") == 100_000 and penv.bal("clearing") == 0 and penv.bal("fee-rev") == 0
    b = e.list_batches(penv.ops, penv.org)[0]
    assert b["items"][t["id"]]["state"] == "reversed"
    p2, _ = penv.pay("p2", "cust", "10.00")
    e.pump()
    b = e.list_batches(penv.ops, penv.org)[0]
    e.close_batch(penv.ops, penv.org, b["id"])
    e.submit_batch(penv.ops, penv.org, b["id"])
    with pytest.raises(IllegalTransition):                   # now with the provider: no ledger-only reversal
        e.reverse_txn(penv.admin, penv.org, p2["id"], "too late")
