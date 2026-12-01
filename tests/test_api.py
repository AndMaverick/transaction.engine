import io
import json
import logging
import os
import threading

import pytest

from apihelp import Client, Stack
from txengine.api import JsonFormatter, log


@pytest.fixture
def stack(tmp_path):
    s = Stack(tmp_path / "d")
    yield s
    try:
        s.stop()
    except Exception:
        pass


def fund(c_admin, org, acct, amount, entry):
    bank = "bank"
    return c_admin.post(f"/v1/orgs/{org}/entries", {"entry_id": entry, "effective_date": "2023-11-14", "lines": [
        {"account": bank, "side": "D", "amount": amount, "currency": "USD"}, {"account": acct, "side": "C", "amount": amount, "currency": "USD"}]})


def make_accounts(stack, org="acme"):
    t = stack.provision(org)
    for aid, typ, od in (("bank", "asset", None), ("a", "liability", 0), ("b", "liability", 0)):
        s, body, _ = t["admin"].post(f"/v1/orgs/{org}/accounts", {"account_id": aid, "name": aid, "currency": "USD", "type": typ,
                                                                    "overdraft_limit": od})
        assert s == 201, body
    assert fund(t["admin"], org, "a", 100_000, "f1")[0] == 201
    return t


def test_health_ready_and_metrics(stack):
    c = Client(stack.port)
    assert c.get("/healthz")[:2] == (200, {"status": "ok"})
    s, body, _ = c.get("/readyz")
    assert s == 200 and body["ready"] is True
    assert c.get("/metrics")[0] == 401
    s, text, _ = stack.admin.get("/metrics")
    assert s == 200 and "txe_commits_total" in text and "txe_head_seq" in text


def test_end_to_end_transfer_over_http(stack):
    t = make_accounts(stack)
    s, body, _ = t["ops"].post("/v1/orgs/acme/transactions", {"kind": "transfer", "src": "a", "dst": "b", "amount": "12.34", "currency": "USD"},
                               headers={"Idempotency-Key": "k-1"})
    assert s == 201 and body["transaction"]["state"] == "posted" and not body["duplicate"]
    s, body2, _ = t["ops"].post("/v1/orgs/acme/transactions", {"kind": "transfer", "src": "a", "dst": "b", "amount": "12.34", "currency": "USD"},
                                headers={"Idempotency-Key": "k-1"})
    assert s == 200 and body2["duplicate"] and body2["transaction"]["id"] == body["transaction"]["id"]
    s, acct, _ = t["aud"].get("/v1/orgs/acme/accounts/b")
    assert s == 200 and acct["balance"] == 1234 and acct["balance_display"] == "12.34"
    s, trail, _ = t["aud"].get(f"/v1/orgs/acme/audit/txn/{body['transaction']['id']}")
    assert s == 200 and trail["trail"][0]["type"] == "txn_submitted"
    s, hist, _ = t["aud"].get(f"/v1/orgs/acme/audit/txn-history/{body['transaction']['id']}")
    assert hist["final_state"] == "posted"
    s, evs, _ = t["aud"].get("/v1/orgs/acme/events?after=0&limit=5")
    assert s == 200 and len(evs["events"]) == 5 and all("hash" in e for e in evs["events"])
    s, tb, _ = t["aud"].get("/v1/orgs/acme/trial-balance?date=2023-12-31")
    assert tb["balanced"] is True


def test_idempotency_key_required_and_conflicts_are_409(stack):
    t = make_accounts(stack)
    req = {"kind": "transfer", "src": "a", "dst": "b", "amount": "1.00", "currency": "USD"}
    assert t["ops"].post("/v1/orgs/acme/transactions", req)[0] == 422
    assert t["ops"].post("/v1/orgs/acme/transactions", req, headers={"Idempotency-Key": "k"})[0] == 201
    s, body, _ = t["ops"].post("/v1/orgs/acme/transactions", {**req, "amount": "2.00"}, headers={"Idempotency-Key": "k"})
    assert s == 409 and body["error"]["code"] == "idempotency_key_reuse"


def test_request_id_is_echoed_and_logs_are_structured_and_secret_free(stack):
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(JsonFormatter())
    log.handlers[:] = [h]
    log.setLevel(logging.INFO)
    t = make_accounts(stack)
    s, _, hdr = t["ops"].get("/v1/orgs/acme/accounts/a", headers={"X-Request-Id": "trace-123"})
    assert hdr["X-Request-Id"] == "trace-123"
    _, _, hdr2 = t["ops"].get("/v1/orgs/acme/accounts/a", headers={"X-Request-Id": "bad id\twith space"})
    assert hdr2["X-Request-Id"] != "bad id\twith space"
    lines = [json.loads(x) for x in buf.getvalue().splitlines()]
    assert any(x.get("request_id") == "trace-123" and x["route"] == "/v1/orgs/{org}/accounts/{id}" and x["status"] == 200 for x in lines)
    text = buf.getvalue()
    for client in t.values():
        assert client.token.split(".")[1] not in text


def test_unknown_routes_methods_and_errors_are_json(stack):
    t = make_accounts(stack)
    assert t["ops"].get("/v1/nope")[0] == 404
    s, body, _ = t["ops"].call("DELETE", "/v1/orgs/acme/accounts/a")
    assert s == 405
    s, body, _ = t["ops"].get("/v1/orgs/acme/accounts/zzz")
    assert s == 404 and body["error"]["code"] == "not_found"


def test_graceful_shutdown_checkpoints_and_releases_the_directory(tmp_path):
    s = Stack(tmp_path / "d")
    t = make_accounts(s)
    t["ops"].post("/v1/orgs/acme/transactions", {"kind": "transfer", "src": "a", "dst": "b", "amount": "1.00", "currency": "USD"},
                  headers={"Idempotency-Key": "k"})
    head = s.engine.head()
    s.stop()
    assert any(n.startswith("ckpt-") for n in os.listdir(tmp_path / "d" / "checkpoints"))
    from txengine.engine import Engine
    e2 = Engine(str(tmp_path / "d"))                  # directory lock was released
    assert e2.head() == head and e2.recovery.replayed_events == 0
    e2.close()


def test_second_process_on_same_directory_is_refused(tmp_path):
    from txengine.engine import Engine
    from txengine.errors import Conflict
    e = Engine(str(tmp_path / "d"))
    with pytest.raises(Conflict):
        Engine(str(tmp_path / "d"))
    e.close()


def test_background_worker_drives_payments_end_to_end(tmp_path):
    from txengine.providers import SimulatedProvider
    import time
    s = Stack(tmp_path / "d", worker=True, providers={"alpha": SimulatedProvider("alpha")})
    try:
        t = s.provision()
        adm = t["admin"]
        for aid, typ in (("bank", "asset"), ("cust", "liability"), ("clearing", "liability"), ("fee-rev", "revenue"),
                         ("prov-fee", "expense"), ("writeoff", "expense")):
            assert adm.post("/v1/orgs/acme/accounts", {"account_id": aid, "name": aid, "currency": "USD", "type": typ,
                                                       "overdraft_limit": 0 if aid == "cust" else None})[0] == 201
        assert adm.call("PUT", "/v1/orgs/acme/config/settlement", {"USD": {"clearing": "clearing", "bank": "bank", "fee_revenue": "fee-rev",
                        "provider_fee_expense": "prov-fee", "writeoff": "writeoff"}})[0] == 200
        assert adm.call("PUT", "/v1/orgs/acme/config/routing", {"rules": [{"name": "r", "match": {"currency": ["USD"]}, "providers": ["alpha"]}]})[0] == 200
        fund(adm, "acme", "cust", 50_000, "f")
        s_, body, _ = t["ops"].post("/v1/orgs/acme/transactions", {"kind": "payment", "src": "cust", "amount": "10.00", "currency": "USD",
                                    "destination": {"country": "US", "reference": "x"}}, headers={"Idempotency-Key": "p1"})
        assert s_ == 201 and body["transaction"]["state"] == "authorized"
        for _ in range(100):
            time.sleep(0.05)
            st = t["ops"].get(f"/v1/orgs/acme/transactions/{body['transaction']['id']}")[1]["state"]
            if st == "posted":
                break
        assert st == "posted"
    finally:
        s.stop()
