import pytest
from hypothesis import given, strategies as st

from txengine.errors import IllegalTransition, ValidationError
from txengine.providers import ReportFaults, SimulatedProvider
from txengine.reconcile import match, within_tolerance


def zero_sum(env):
    tot = {}
    for a in env.engine.state.accounts.values():
        tot[a.currency] = tot.get(a.currency, 0) + a.debits - a.credits
    return all(v == 0 for v in tot.values())


def batch_with(penv, amounts, faults=None):
    """Create captured payments and return (batch id, txn ids by amount string)."""
    if faults:
        penv.engine.providers["alpha"].report_faults = faults
    penv.wallet("cust", fund=10_000_000)
    ids = []
    for i, amt in enumerate(amounts):
        t, _ = penv.pay(f"p{i}", "cust", amt, ref=f"dest-{i}")
        ids.append(t["id"])
    penv.engine.pump()
    b = penv.engine.list_batches(penv.ops, penv.org)[0]
    penv.engine.close_batch(penv.ops, penv.org, b["id"])
    penv.engine.submit_batch(penv.ops, penv.org, b["id"])
    return b["id"], ids


def refs(penv, ids):
    return [penv.engine.get_txn(penv.ops, penv.org, i)["provider_ref"] for i in ids]


def test_clean_batch_reconciles_with_zero_exceptions(penv):
    bid, ids = batch_with(penv, ["10.00", "20.00", "30.00"])
    penv.engine.reconcile_batch(penv.ops, penv.org, bid)
    penv.engine.finalize_batch(penv.ops, penv.org, bid)
    rep = penv.engine.reconciliation_report(penv.ops, penv.org, bid)
    assert rep["state"] == "settled" and rep["item_states"] == {"settled": 3} and rep["ledger_agrees"] and zero_sum(penv)


def test_report_application_is_idempotent(penv):
    bid, ids = batch_with(penv, ["10.00"])
    e = penv.engine
    b = e.get_batch(penv.ops, penv.org, bid)
    from txengine import settlement
    lines = e.providers["alpha"].settlement_report(bid, settlement.batch_items_for_provider(penv.engine.state.batches[f"{penv.org}/{bid}"]))
    e.reconcile_batch(penv.ops, penv.org, bid, lines)
    head = e.head()
    e.reconcile_batch(penv.ops, penv.org, bid, lines)           # same report delivered twice
    assert e.head() == head


def test_missing_line_becomes_unmatched_internal_and_can_be_compensated(penv):
    bid, ids = batch_with(penv, ["10.00", "20.00"])
    e = penv.engine
    drop = refs(penv, ids)[0]
    e.providers["alpha"].report_faults = ReportFaults(drop_refs={drop})
    e.reconcile_batch(penv.ops, penv.org, bid)
    exc = e.list_exceptions(penv.ops, penv.org, bid)
    assert [x["kind"] for x in exc] == ["unmatched_internal"] and exc[0]["txn_id"] == ids[0]
    with pytest.raises(IllegalTransition):
        e.finalize_batch(penv.ops, penv.org, bid)               # unresolved exception blocks finalisation
    e.investigate_exception(penv.admin, penv.org, exc[0]["id"])
    cust_before = penv.bal("cust")
    e.resolve_exception(penv.admin, penv.org, exc[0]["id"], "compensate", "provider confirmed it never received it")
    assert e.get_txn(penv.ops, penv.org, ids[0])["state"] == "compensated"
    assert penv.bal("cust") == cust_before + 1000 + 15          # amount and fee returned
    e.finalize_batch(penv.ops, penv.org, bid)
    assert zero_sum(penv)


def test_missing_line_can_be_requeued_into_the_next_batch(penv):
    bid, ids = batch_with(penv, ["10.00"])
    e = penv.engine
    e.providers["alpha"].report_faults = ReportFaults(drop_refs=set(refs(penv, ids)))
    e.reconcile_batch(penv.ops, penv.org, bid)
    x = e.list_exceptions(penv.ops, penv.org)[0]
    e.resolve_exception(penv.admin, penv.org, x["id"], "requeue", "resubmit tomorrow")
    e.finalize_batch(penv.ops, penv.org, bid)
    nb = [b for b in e.list_batches(penv.ops, penv.org) if b["id"] != bid][0]
    assert nb["state"] == "open" and ids[0] in nb["items"]


def test_partial_settlement_then_remainder_in_a_later_report(penv):
    bid, ids = batch_with(penv, ["100.00"])
    e = penv.engine
    ref = refs(penv, ids)[0]
    e.providers["alpha"].report_faults = ReportFaults(partial={ref: 6_000})
    e.reconcile_batch(penv.ops, penv.org, bid)
    t = e.get_txn(penv.ops, penv.org, ids[0])
    assert t["state"] == "partially_settled" and t["settled_amount"] == 6_000
    x = e.list_exceptions(penv.ops, penv.org)[0]
    assert x["kind"] == "partial_remainder" and x["expected"] == 4_000
    assert penv.bal("clearing") == 4_000
    later = [{"line_id": "late-1", "ref": ref, "amount": 4_000, "fee": 12, "currency": "USD", "date": "2023-11-14", "status": "settled"}]
    e.reconcile_batch(penv.ops, penv.org, bid, later)
    assert e.get_txn(penv.ops, penv.org, ids[0])["state"] == "settled" and penv.bal("clearing") == 0
    assert e.list_exceptions(penv.ops, penv.org)[0]["state"] == "resolved"
    e.finalize_batch(penv.ops, penv.org, bid)
    assert zero_sum(penv)


def test_partial_remainder_can_be_written_off(penv):
    bid, ids = batch_with(penv, ["100.00"])
    e = penv.engine
    e.providers["alpha"].report_faults = ReportFaults(partial={refs(penv, ids)[0]: 6_000})
    e.reconcile_batch(penv.ops, penv.org, bid)
    x = e.list_exceptions(penv.ops, penv.org)[0]
    e.resolve_exception(penv.admin, penv.org, x["id"], "accept", "remainder forgiven")
    assert e.get_txn(penv.ops, penv.org, ids[0])["state"] == "settled"
    assert penv.bal("clearing") == 0 and penv.bal("writeoff") == -4_000      # expense account credited (gain)
    e.finalize_batch(penv.ops, penv.org, bid)
    assert zero_sum(penv)


def test_short_payment_beyond_tolerance_is_an_exception_and_accept_books_difference(penv):
    bid, ids = batch_with(penv, ["50.00"])
    e = penv.engine
    e.providers["alpha"].report_faults = ReportFaults(short={refs(penv, ids)[0]: 4_990})
    e.reconcile_batch(penv.ops, penv.org, bid)
    x = e.list_exceptions(penv.ops, penv.org)[0]
    assert x["kind"] == "amount_mismatch" and x["expected"] == 5000 and x["actual"] == 4990
    assert e.get_txn(penv.ops, penv.org, ids[0])["state"] == "posted"        # nothing moved yet
    e.resolve_exception(penv.admin, penv.org, x["id"], "accept", "provider rounding policy")
    assert e.get_txn(penv.ops, penv.org, ids[0])["state"] == "settled" and zero_sum(penv)
    assert penv.bal("clearing") == 0


def test_difference_within_tolerance_settles_cleanly_with_rounding_booked(penv):
    bid, ids = batch_with(penv, ["50.00"])
    e = penv.engine
    e.providers["alpha"].report_faults = ReportFaults(short={refs(penv, ids)[0]: 4_999})     # off by one minor unit
    e.reconcile_batch(penv.ops, penv.org, bid)
    assert e.list_exceptions(penv.ops, penv.org) == []
    assert e.get_txn(penv.ops, penv.org, ids[0])["state"] == "settled" and penv.bal("writeoff") == -1 and zero_sum(penv)


def test_over_settlement_and_fee_mismatch_are_flagged(penv):
    bid, ids = batch_with(penv, ["50.00", "60.00"])
    e = penv.engine
    r = refs(penv, ids)
    e.providers["alpha"].report_faults = ReportFaults(short={r[0]: 5_100}, fee_delta={r[1]: 400})
    e.reconcile_batch(penv.ops, penv.org, bid)
    kinds = sorted(x["kind"] for x in e.list_exceptions(penv.ops, penv.org))
    assert kinds == ["fee_mismatch", "over_settlement"]
    assert e.get_txn(penv.ops, penv.org, ids[1])["state"] == "settled"        # cash moved, fee flagged for review


def test_returned_item_is_compensated_automatically(penv):
    bid, ids = batch_with(penv, ["50.00"])
    e = penv.engine
    e.providers["alpha"].report_faults = ReportFaults(returned={refs(penv, ids)[0]})
    before = penv.bal("cust")
    e.reconcile_batch(penv.ops, penv.org, bid)
    assert e.get_txn(penv.ops, penv.org, ids[0])["state"] == "compensated"
    assert penv.bal("cust") == before + 5_000 + 35               # amount plus the 0.5% + 10 fee that was charged
    assert penv.bal("clearing") == 0 and zero_sum(penv)
    e.finalize_batch(penv.ops, penv.org, bid)


def test_unknown_duplicate_and_reference_less_lines(penv):
    bid, ids = batch_with(penv, ["10.00", "20.00", "30.00"])
    e = penv.engine
    r = refs(penv, ids)
    e.providers["alpha"].report_faults = ReportFaults(strip_refs={r[0]}, duplicate_refs={r[1]}, unknown_lines=[(777, "USD")])
    e.reconcile_batch(penv.ops, penv.org, bid)
    kinds = sorted(x["kind"] for x in e.list_exceptions(penv.ops, penv.org))
    assert kinds == ["duplicate_external", "unmatched_external"]
    assert [e.get_txn(penv.ops, penv.org, i)["state"] for i in ids] == ["settled"] * 3     # stripped ref matched by amount+date
    assert penv.bal("clearing") == 0 and zero_sum(penv)


def test_matcher_flags_ambiguity_instead_of_guessing():
    items = {"t1": {"ref": "a", "outstanding": 1000, "date": "2023-11-14", "currency": "USD"},
             "t2": {"ref": "b", "outstanding": 1000, "date": "2023-11-14", "currency": "USD"}}
    lines = [{"line_id": "l1", "ref": None, "amount": 1000, "date": "2023-11-14", "currency": "USD"}]
    res = match(items, lines, {"abs": 0, "bps": 0, "date_days": 1})
    assert res.pairs == [] and len(res.ambiguous) == 1 and sorted(res.unmatched_items) == ["t1", "t2"]


def test_matcher_prefers_exact_reference_over_amount():
    items = {"t1": {"ref": "a", "outstanding": 1000, "date": "2023-11-14", "currency": "USD"},
             "t2": {"ref": "b", "outstanding": 1000, "date": "2023-11-14", "currency": "USD"}}
    lines = [{"line_id": "l1", "ref": "b", "amount": 1000, "date": "2023-11-14", "currency": "USD"},
             {"line_id": "l2", "ref": "a", "amount": 1000, "date": "2023-11-14", "currency": "USD"}]
    res = match(items, lines, {"abs": 0, "bps": 0, "date_days": 0})
    assert sorted((p[0], p[1]["line_id"]) for p in res.pairs) == [("t1", "l2"), ("t2", "l1")]


@given(st.lists(st.integers(min_value=1, max_value=10**6), min_size=1, max_size=25, unique=True), st.integers(min_value=0, max_value=3))
def test_matcher_property_each_item_and_line_used_at_most_once(amounts, tol):
    items = {f"t{i}": {"ref": f"r{i}", "outstanding": a, "date": "2023-11-14", "currency": "USD"} for i, a in enumerate(amounts)}
    lines = [{"line_id": f"l{i}", "ref": None if i % 2 else f"r{i}", "amount": a + (i % (tol + 1)), "date": "2023-11-15", "currency": "USD"}
             for i, a in enumerate(amounts)]
    res = match(items, lines, {"abs": tol, "bps": 0, "date_days": 1})
    used_items = [p[0] for p in res.pairs]
    used_lines = [p[1]["line_id"] for p in res.pairs]
    assert len(set(used_items)) == len(used_items) and len(set(used_lines)) == len(used_lines)
    accounted = len(res.pairs) + len(res.unmatched_lines) + len(res.duplicates) + len(res.ambiguous)
    assert accounted == len(lines)
    for tid, ln, how in res.pairs:
        assert within_tolerance(items[tid]["outstanding"], ln["amount"], {"abs": tol, "bps": 0})


def test_report_line_validation(penv):
    bid, ids = batch_with(penv, ["10.00"])
    bad = [[{"line_id": "x", "ref": "r", "amount": 1.5, "fee": 0, "currency": "USD", "date": "2023-11-14", "status": "settled"}],
           [{"line_id": "x", "ref": "r", "amount": 1, "fee": 0, "currency": "USD", "date": "bad", "status": "settled"}],
           [{"line_id": "x", "ref": "r", "amount": 1, "fee": 0, "currency": "USD", "date": "2023-11-14", "status": "weird"}],
           [{"line_id": "x", "ref": "r", "amount": 1, "currency": "USD", "date": "2023-11-14", "status": "settled", "extra": 1}],
           "nope"]
    for lines in bad:
        with pytest.raises(ValidationError):
            penv.engine.reconcile_batch(penv.ops, penv.org, bid, lines)


def test_batch_lifecycle_guards(penv):
    e = penv.engine
    penv.wallet("cust", fund=100_000)
    penv.pay("p", "cust", "1.00")
    e.pump()
    b = e.list_batches(penv.ops, penv.org)[0]
    with pytest.raises(IllegalTransition):
        e.submit_batch(penv.ops, penv.org, b["id"])              # must close first
    with pytest.raises(IllegalTransition):
        e.reconcile_batch(penv.ops, penv.org, b["id"], [])       # not submitted
    assert e.tick_batches(max_items=1) == 1 and e.tick_batches(max_items=1) == 0
