import http.client
import json
import threading

from txengine.api import Service
from txengine.engine import Engine
from txengine.clock import ManualClock


class Client:
    def __init__(self, port, token=None):
        self.port, self.token = port, token

    def call(self, method, path, body=None, headers=None, raw=None, token="__default__"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = dict(headers or {})
        tok = self.token if token == "__default__" else token
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            h.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        text = r.read().decode()
        conn.close()
        try:
            payload = json.loads(text)
        except ValueError:
            payload = text
        return r.status, payload, dict(r.getheaders())

    def post(self, path, body=None, **kw):
        return self.call("POST", path, {} if body is None else body, **kw)

    def get(self, path, **kw):
        return self.call("GET", path, **kw)


class Stack:
    """A running service on an ephemeral port with an engine on a temp directory."""

    def __init__(self, path, worker=False, **engine_kw):
        self.clock = ManualClock()
        self.engine = Engine(str(path), clock=self.clock, fsync="never", **engine_kw)
        self.platform_token = self.engine.bootstrap()
        self.service = Service(self.engine, "127.0.0.1", 0, worker=worker)
        self.service.start()
        self.port = self.service.port
        self.admin = Client(self.port, self.platform_token)

    def provision(self, org="acme"):
        """Create an org with one principal per role; returns {role: Client}."""
        a = self.admin
        assert a.post("/v1/orgs", {"org_id": org, "name": org})[0] == 201
        out = {}
        for pid, role in (("admin", "org_admin"), ("ops", "operator"), ("appr", "approver"), ("aud", "auditor")):
            assert a.post(f"/v1/orgs/{org}/principals", {"principal_id": f"{org}-{pid}", "roles": [role]})[0] == 201
            s, body, _ = a.post(f"/v1/orgs/{org}/principals/{org}-{pid}/tokens")
            assert s == 201
            out[pid] = Client(self.port, body["token"])
        s, _, _ = out["admin"].post(f"/v1/orgs/{org}/periods", {"period_id": "y", "start": "2023-01-01", "end": "2023-12-31"})
        assert s == 201
        return out

    def stop(self):
        self.service.shutdown()
