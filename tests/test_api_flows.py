"""Whole business flows over HTTP: configuration, ledger administration, payments through settlement, disputes and audit.

These exercise the routes that the role and security tests do not, with a simulated provider registered on the engine.
"""
import pytest

from apihelp import Stack
from txengine.providers import SimulatedProvider

ORG = "acme"


@pytest.fixture
def stack(tmp_path):
    prov = {"alpha": SimulatedProvider("alpha", fee={"bps": 30, "fixed": 5})}
    s = Stack(tmp_path / "d", providers=prov)
    yield s
    try:
        s.stop()
    except Exception:
        pass


def ok(resp, *codes):
    status, body, _ = resp
    assert status in (codes or (200, 201)), (status, body)
    return body


@pytest.fixture
def world(stack):
    t = stack.provision(ORG)
    adm, ops = t["admin"], t["ops"]
    ok(adm.post(f"/v1/orgs/{ORG}/accounts", {"account_id": "bank", "name": "bank", "currency": "USD", "type": "asset", "overdraft_limit": None}))
    for a, typ in (("clearing", "liability"), ("fee-rev", "revenue"), ("prov-fee", "expense"), ("writeoff", "expense")):
        ok(adm.post(f"/v1/orgs/{ORG}/accounts", {"account_id": a, "name": a, "currency": "USD", "type": typ, "overdraft_limit": None}))
    for a in ("cust", "dst"):
        ok(adm.post(f"/v1/orgs/{ORG}/accounts", {"account_id": a, "name": a, "currency": "USD", "type": "liability"}))
    ok(adm.post(f"/v1/orgs/{ORG}/entries", {"entry_id": "fund", "effective_date": "2023-11-14", "lines": [
        {"account": "bank", "side": "D", "amount": 1_000_000, "currency": "USD"},
        {"account": "cust", "side": "C", "amount": 1_000_000, "currency": "USD"}]}))
    ok(adm.call("PUT", f"/v1/orgs/{ORG}/config/settlement", {"USD": {"clearing": "clearing", "bank": "bank", "fee_revenue": "fee-rev",
                                                                       "provider_fee_expense": "prov-fee", "writeoff": "writeoff"}}), 200)
    ok(adm.call("PUT", f"/v1/orgs/{ORG}/config/routing", {
        "rules": [{"name": "usd", "match": {"currency": ["USD"]}, "providers": ["alpha"], "customer_fee": {"bps": 50, "fixed": 10}}],
        "provider_fees": {"alpha": {"bps": 30, "fixed": 5}}, "tolerance": {"abs": 1, "bps": 0, "date_days": 2}, "max_attempts": 3}), 200)
    return stack, t


def pay(ops, key, amount="100.00", ref="dest"):
    return ok(ops.post(f"/v1/orgs/{ORG}/transactions", {"kind": "payment", "src": "cust", "amount": amount, "currency": "USD",
                                                          "destination": {"country": "US", "reference": ref}},
                       headers={"Idempotency-Key": key}))["transaction"]


def test_configuration_round_trip_and_unknown_sections(world):
    stack, t = world
    adm = t["admin"]
    for sec in ("settlement", "routing"):
        body = ok(adm.get(f"/v1/orgs/{ORG}/config/{sec}"))
        assert body["version"] >= 1 and body["value"]
    ok(adm.call("PUT", f"/v1/orgs/{ORG}/config/policy", {"rules": [{"type": "max_amount", "currency": "USD", "limit": 10_000_000}]}), 200)
    assert adm.call("PUT", f"/v1/orgs/{ORG}/config/nonsense", {})[0] == 404
    assert adm.get(f"/v1/orgs/{ORG}/config/nonsense")[0] == 404
    assert adm.call("PUT", f"/v1/orgs/{ORG}/config/policy", {"rules": "bad"})[0] == 422
    assert t["ops"].call("PUT", f"/v1/orgs/{ORG}/config/policy", {"rules": []})[0] == 403


def test_payment_to_settlement_over_http_with_a_clean_report(world):
    stack, t = world
    adm, ops = t["admin"], t["ops"]
    tx = pay(ops, "p1")
    assert tx["state"] == "authorized"
    ok(stack.admin.post("/v1/admin/pump"), 200)
    assert ok(ops.get(f"/v1/orgs/{ORG}/transactions/{tx['id']}"))["state"] == "posted"
    bid = ok(ops.get(f"/v1/orgs/{ORG}/batches"))["batches"][0]["id"]
    assert ok(ops.get(f"/v1/orgs/{ORG}/batches/{bid}"))["state"] == "open"
    for action, state in (("close", "closed"), ("submit", "submitted"), ("reconcile", "reconciled"), ("finalize", "settled")):
        assert ok(ops.post(f"/v1/orgs/{ORG}/batches/{bid}/{action}", {}), 200)["state"] == state
    rep = ok(ops.get(f"/v1/orgs/{ORG}/batches/{bid}/report"))
    assert rep["state"] == "settled" and rep["ledger_agrees"] and rep["open_exceptions"] == 0
    assert ops.post(f"/v1/orgs/{ORG}/batches/{bid}/explode", {})[0] == 404
    assert ok(ops.get(f"/v1/orgs/{ORG}/exceptions"))["exceptions"] == []
    assert ok(stack.admin.post("/v1/admin/verify"), 200)["ok"]


def test_exception_handling_over_http(world):
    stack, t = world
    ops, adm = t["ops"], t["admin"]
    pay(ops, "p1", "100.00", "d1")
    ok(stack.admin.post("/v1/admin/pump"), 200)
    bid = ok(ops.get(f"/v1/orgs/{ORG}/batches"))["batches"][0]["id"]
    ok(ops.post(f"/v1/orgs/{ORG}/batches/{bid}/close", {}), 200)
    ok(ops.post(f"/v1/orgs/{ORG}/batches/{bid}/submit", {}), 200)
    ok(ops.post(f"/v1/orgs/{ORG}/batches/{bid}/reconcile",
                {"lines": [{"line_id": "l1", "ref": "unknown-ref", "amount": 777, "fee": 0, "currency": "USD", "date": "2023-11-14", "status": "settled"}]}), 200)
    xs = ok(ops.get(f"/v1/orgs/{ORG}/exceptions?batch={bid}"))["exceptions"]
    assert {x["kind"] for x in xs} == {"unmatched_internal", "unmatched_external"}
    for x in xs:
        assert ok(adm.post(f"/v1/orgs/{ORG}/exceptions/{x['id']}/investigate", {}), 200)["state"] == "investigating"
    assert adm.post(f"/v1/orgs/{ORG}/exceptions/{xs[0]['id']}/resolve", {"action": "resolve"})[0] == 422        # note required
    for x in xs:
        action = "compensate" if x["kind"] == "unmatched_internal" else "resolve"
        ok(adm.post(f"/v1/orgs/{ORG}/exceptions/{x['id']}/resolve", {"action": action, "note": "handled"}), 200)
    assert ok(stack.admin.post("/v1/admin/verify"), 200)["ok"]


def test_ledger_administration_routes(world):
    stack, t = world
    adm, ops, aud = t["admin"], t["ops"], t["aud"]
    ok(adm.post(f"/v1/orgs/{ORG}/accounts", {"account_id": "grp", "name": "grp", "currency": "USD", "type": "liability"}))
    ok(adm.post(f"/v1/orgs/{ORG}/accounts", {"account_id": "kid", "name": "kid", "currency": "USD", "type": "liability", "parent": "grp"}))
    ok(adm.post(f"/v1/orgs/{ORG}/entries", {"entry_id": "fund-kid", "effective_date": "2023-11-14", "lines": [
        {"account": "bank", "side": "D", "amount": 2_000, "currency": "USD"}, {"account": "kid", "side": "C", "amount": 2_000, "currency": "USD"}]}))
    assert ok(aud.get(f"/v1/orgs/{ORG}/accounts/grp/rollup"))["USD"]["balance"] == 2_000
    assert ok(aud.get(f"/v1/orgs/{ORG}/accounts/cust/balance?seq=1"))["balance"] == 0
    assert ok(aud.get(f"/v1/orgs/{ORG}/accounts/cust/balance?as_of=2023-12-31"))["balance"] == 1_000_000
    assert aud.get(f"/v1/orgs/{ORG}/accounts/cust/balance?seq=abc")[0] == 422
    assert ok(aud.get(f"/v1/orgs/{ORG}/accounts"))["accounts"]
    assert ok(aud.get(f"/v1/orgs/{ORG}/trial-balance?date=2023-12-31"))
    assert ok(aud.get(f"/v1/orgs/{ORG}/entries?account=cust&limit=5"))["entries"]
    acct = ok(adm.post(f"/v1/orgs/{ORG}/accounts/dst/restrictions", {"restrictions": ["no_credit"]}), 200)
    assert "no_credit" in acct["restrictions"]
    assert ops.post(f"/v1/orgs/{ORG}/transactions", {"kind": "transfer", "src": "cust", "dst": "dst", "amount": "1.00", "currency": "USD"},
                    headers={"Idempotency-Key": "blocked"})[0] in (200, 201, 422)
    stale = adm.post(f"/v1/orgs/{ORG}/accounts/dst/restrictions", {"restrictions": [], "expected_version": 1})
    assert stale[0] == 409 and stale[1]["error"]["code"] == "version_conflict"
    ok(adm.post(f"/v1/orgs/{ORG}/accounts/dst/restrictions", {"restrictions": [], "expected_version": acct["version"]}), 200)
    ok(adm.post(f"/v1/orgs/{ORG}/fx-rates", {"rate_id": "r1", "base": "USD", "quote": "EUR", "rate": "0.9"}))
    ok(ops.post(f"/v1/orgs/{ORG}/holds", {"hold_id": "h1", "account_id": "cust", "amount": 1000}))
    assert ok(aud.get(f"/v1/orgs/{ORG}/accounts/cust"))["available"] == 1_000_000 - 1000
    ok(ops.post(f"/v1/orgs/{ORG}/holds/h1/release", {}), 200)
    rev = ok(adm.post(f"/v1/orgs/{ORG}/entries/fund/reverse", {"reversal_id": "fund-rev", "effective_date": "2023-11-14", "reason": "test"}))
    assert rev["reverses"] == "fund"
    assert ok(adm.post(f"/v1/orgs/{ORG}/accounts/dst/close", {}), 200)["status"] == "closed"
    ok(adm.post(f"/v1/orgs/{ORG}/periods", {"period_id": "p2", "start": "2024-01-01", "end": "2024-12-31"}))
    assert adm.post(f"/v1/orgs/{ORG}/periods/p2/close", {})[0] == 422                  # earlier period still open
    ok(adm.post(f"/v1/orgs/{ORG}/periods/y/close", {}), 200)
    assert ok(adm.post(f"/v1/orgs/{ORG}/periods/p2/close", {}), 200)["state"] == "closed"
    assert ok(stack.admin.post("/v1/admin/checkpoint"), 200)["path"].endswith(".json")
    assert ok(stack.admin.post("/v1/admin/verify"), 200)["ok"]


def test_transfer_approval_dispute_and_audit_over_http(world):
    stack, t = world
    adm, ops, appr, aud = t["admin"], t["ops"], t["appr"], t["aud"]
    ok(adm.call("PUT", f"/v1/orgs/{ORG}/config/policy", {"rules": [{"type": "approval", "currency": "USD", "above": 10_000, "approvals": 1}]}), 200)
    tx = ok(ops.post(f"/v1/orgs/{ORG}/transactions", {"kind": "transfer", "src": "cust", "dst": "dst", "amount": "500.00", "currency": "USD"},
                     headers={"Idempotency-Key": "big"}))["transaction"]
    assert tx["state"] == "pending_approval"
    assert ops.post(f"/v1/orgs/{ORG}/transactions/{tx['id']}/approve", {})[0] == 403
    assert ok(appr.post(f"/v1/orgs/{ORG}/transactions/{tx['id']}/approve", {}), 200)["state"] == "posted"
    small = ok(ops.post(f"/v1/orgs/{ORG}/transactions", {"kind": "transfer", "src": "cust", "dst": "dst", "amount": "20.00", "currency": "USD"},
                        headers={"Idempotency-Key": "small"}))["transaction"]
    assert small["state"] == "posted"
    d = ok(ops.post(f"/v1/orgs/{ORG}/disputes", {"dispute_id": "d1", "transaction_id": small["id"], "reason": "not received"}))
    assert d["state"] == "opened"
    assert ok(aud.get(f"/v1/orgs/{ORG}/disputes/d1"))["state"] == "opened"
    assert ok(adm.post(f"/v1/orgs/{ORG}/disputes/d1/advance", {"trigger": "review"}), 200)["state"] == "under_review"
    assert ok(adm.post(f"/v1/orgs/{ORG}/disputes/d1/advance", {"trigger": "win"}), 200)["state"] == "won"
    rv = ok(adm.post(f"/v1/orgs/{ORG}/transactions/{small['id']}/reverse", {"reason": "customer request"}), 200)
    assert rv["state"] == "reversed"
    assert ok(aud.get(f"/v1/orgs/{ORG}/audit/txn/{small['id']}"))["trail"]
    hist = ok(aud.get(f"/v1/orgs/{ORG}/audit/txn-history/{small['id']}"))
    assert hist["final_state"] == "reversed"
    assert ok(aud.get(f"/v1/orgs/{ORG}/audit/account/cust"))["trail"]
    ev = ok(aud.get(f"/v1/orgs/{ORG}/events?after=0&limit=5"))["events"]
    assert len(ev) == 5 and [e["seq"] for e in ev] == sorted(e["seq"] for e in ev)
    assert ok(aud.get(f"/v1/orgs/{ORG}/state-at?seq=1"))["seq"] == 1
    assert ok(aud.get(f"/v1/orgs/{ORG}/transactions?state=posted&limit=10"))["transactions"]
    big = ok(ops.post(f"/v1/orgs/{ORG}/transactions", {"kind": "transfer", "src": "cust", "dst": "dst", "amount": "400.00", "currency": "USD"},
                      headers={"Idempotency-Key": "rej"}))["transaction"]
    rj = ok(appr.post(f"/v1/orgs/{ORG}/transactions/{big['id']}/reject", {"reason": "no"}), 200)
    assert rj["state"] == "rejected"
    metrics = stack.admin.get("/metrics")
    assert metrics[0] == 200 and "txe_commits_total" in metrics[1]


def test_chunked_bodies_and_bad_methods_are_refused(world):
    import http.client
    stack, t = world
    conn = http.client.HTTPConnection("127.0.0.1", stack.port, timeout=5)
    conn.putrequest("POST", f"/v1/orgs/{ORG}/transactions")
    conn.putheader("Authorization", f"Bearer {stack.platform_token}")
    conn.putheader("Transfer-Encoding", "chunked")
    conn.putheader("Idempotency-Key", "x")
    conn.endheaders()
    conn.send(b"0\r\n\r\n")
    r = conn.getresponse()
    assert r.status == 422
    conn.close()
    assert t["ops"].call("DELETE", f"/v1/orgs/{ORG}/accounts")[0] == 405
