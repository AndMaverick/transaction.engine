"""The invariant checker must be shown to FAIL when the books are wrong.

A verifier that has only ever returned "ok" proves nothing. Each test builds a realistic workload, takes an independent
copy of the resulting state, damages it in exactly one way and requires `integrity.invariants` to name the damage.
The undamaged copy must report nothing, so a detection cannot be a false alarm.
"""
import json

import pytest

from txengine.integrity import invariants
from txengine.state import State


@pytest.fixture
def world(penv):
    """Transfers, a reversal, a dispute, a settled payment batch, an authorised payment awaiting delivery, a closed period."""
    e = penv.engine
    penv.wallet("a", fund=5_000_000)
    penv.wallet("b")
    t1, _ = penv.transfer("t1", "a", "b", "100.00")
    t2, _ = penv.transfer("t2", "a", "b", "50.00")
    e.reverse_txn(penv.admin, penv.org, t2["id"], "customer request")
    e.open_dispute(penv.ops, penv.org, "d1", t1["id"], "not received")
    penv.pay("p1", "a", "40.00", ref="r1")
    e.pump()
    b = e.list_batches(penv.ops, penv.org)[0]
    e.close_batch(penv.ops, penv.org, b["id"])
    e.submit_batch(penv.ops, penv.org, b["id"])
    e.reconcile_batch(penv.ops, penv.org, b["id"])
    e.finalize_batch(penv.ops, penv.org, b["id"])
    penv.pay("p2", "a", "10.00", ref="r2")                     # authorised, still in the outbox
    e.close_period(penv.admin, penv.org, "2023")
    penv.t1, penv.t2, penv.batch = t1["id"], t2["id"], b["id"]
    return penv


def copy_state(st: State) -> State:
    return State.from_snapshot(json.loads(json.dumps(st.snapshot())))


def damaged(world, mutate):
    st = copy_state(world.engine.state)
    mutate(st, world)
    return invariants(st)


def test_the_undamaged_workload_is_clean(world):
    assert invariants(copy_state(world.engine.state)) == []
    assert world.engine.check_invariants(world.platform) == []
    assert world.engine.verify(world.platform)["ok"]


def acct(st, org, name):
    return st.accounts[f"{org}/{name}"]


def _entry_line_amount(st, w):
    next(x for x in st.entries.values() if x.id.startswith("fund-")).lines[0]["amount"] += 1


def _entry_bad_side(st, w):
    next(x for x in st.entries.values() if x.id.startswith("fund-")).lines[0]["side"] = "X"


def _mirror_broken(st, w):
    rev = next(x for x in st.entries.values() if x.reverses)
    rev.lines[0]["amount"] += 1


def _txn(st, w, tid):
    return st.txns[f"{w.org}/{tid}"]


def _authorized(st, w):
    return next(t for t in st.txns.values() if t.state == "authorized")


def _period_tb(st, w):
    p = next(p for p in st.periods.values() if p.state == "closed")
    p.trial_balance = {**(p.trial_balance or {}), "USD": [1, 1]}


MUTATIONS = [
    ("entry no longer balances", _entry_line_amount, "unbalanced"),
    ("entry line with an invalid side", _entry_bad_side, "invalid line"),
    ("cached debits differ from the entries", lambda st, w: setattr(acct(st, w.org, "a"), "debits", acct(st, w.org, "a").debits + 1),
     "cached balance differs"),
    ("cached credits differ from the entries", lambda st, w: setattr(acct(st, w.org, "b"), "credits", acct(st, w.org, "b").credits + 7),
     "cached balance differs"),
    ("running currency totals differ", lambda st, w: st.totals["USD"].__setitem__(0, st.totals["USD"][0] + 1), "running totals differ"),
    ("totals for a currency with no accounts", lambda st, w: st.totals.__setitem__("JPY", [0, 0]), "totals without accounts"),
    ("balance below the overdraft limit", lambda st, w: setattr(acct(st, w.org, "b"), "debits", acct(st, w.org, "b").debits + 10**9),
     "below its overdraft limit"),
    ("reserved total differs from active holds", lambda st, w: setattr(acct(st, w.org, "a"), "reserved", acct(st, w.org, "a").reserved + 5),
     "hold totals differ"),
    ("incoming total differs from active holds", lambda st, w: setattr(acct(st, w.org, "a"), "incoming", 3), "hold totals differ"),
    ("negative reserved total", lambda st, w: setattr(acct(st, w.org, "b"), "reserved", -1), "negative hold total"),
    ("dangling reversal link", lambda st, w: st.reversals.__setitem__(f"{w.org}/ghost", f"{w.org}/ghost-rev"), "dangling"),
    ("reversal does not mirror the original", _mirror_broken, "does not mirror"),
    ("closed period digest altered", lambda st, w: setattr(next(p for p in st.periods.values() if p.state == "closed"), "digest", "0" * 64),
     "closed balances no longer match"),
    ("closed period trial balance altered", _period_tb, "closed balances no longer match"),
    ("idempotency record removed", lambda st, w: st.idem[w.org].pop("t1"), "missing idempotency record"),
    ("posted transaction without an entry", lambda st, w: setattr(_txn(st, w, w.t1), "entry_ids", []), "without a ledger entry"),
    ("reversed transaction without reversing entries", lambda st, w: st.reversals.clear(), "reversed without reversing entries"),
    ("authorised transaction without a hold", lambda st, w: setattr(_authorized(st, w), "hold_id", None), "authorized without an active hold"),
    ("batch item settled beyond its amount",
     lambda st, w: next(iter(st.batches.values())).items.__getitem__(next(iter(next(iter(st.batches.values())).items))).__setitem__("settled", 10**12),
     "settled more than its amount"),
    ("pending outbox message already fully acknowledged",
     lambda st, w: setattr(st.outbox[next(iter(st.pending_outbox))], "acked", list(st.outbox[next(iter(st.pending_outbox))].consumers)),
     "pending but fully acknowledged"),
]


@pytest.mark.parametrize("name,mutate,expected", MUTATIONS, ids=[m[0] for m in MUTATIONS])
def test_each_kind_of_damage_is_detected(world, name, mutate, expected):
    errs = damaged(world, mutate)
    assert any(expected in e for e in errs), (name, errs)


def test_a_live_engine_whose_memory_drifted_from_the_journal_fails_verification(world):
    e = world.engine
    assert e.verify(world.platform)["ok"]
    acct(e.state, world.org, "a").debits += 1                  # corrupt memory only; the journal is untouched
    errs = e.check_invariants(world.platform)
    assert errs and any("cached balance differs" in x for x in errs)
    rep = e.verify(world.platform)
    assert not rep["ok"] and any("live state differs" in x or "cached balance" in x for x in rep["errors"])
    acct(e.state, world.org, "a").debits -= 1


def test_audit_trails_cover_every_entity_kind_and_agree_with_the_state_machine(world):
    e, o = world.engine, world.org
    trail = e.audit_trail(world.admin, o, "txn", world.t1)
    assert trail and all(x["hash"] for x in trail) and [x["seq"] for x in trail] == sorted(x["seq"] for x in trail)
    assert e.audit_trail(world.admin, o, "account", "a")
    assert e.audit_trail(world.admin, o, "entry", f"e-{world.t2}")
    assert e.audit_trail(world.admin, o, "batch", world.batch)
    assert e.audit_trail(world.admin, o, "dispute", "d1")
    assert e.audit_trail(world.admin, o, "txn", "no-such-id") == []
    h = e.reconstruct_txn(world.admin, o, world.t2)
    assert h["final_state"] == "reversed" == e.get_txn(world.admin, o, world.t2)["state"]
    assert [x["trigger"] for x in h["history"]][-1] == "reverse"
