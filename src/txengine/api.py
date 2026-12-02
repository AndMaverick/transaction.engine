"""HTTP/JSON service: token authentication, organisation isolation, health, metrics, structured logs.

Standard library only (http.server). Every /v1 route requires a bearer token that
resolves to a principal; authorisation and organisation separation are enforced by
the Engine, not by this layer, so the library and the service cannot disagree.
"""
import json
import logging
import re
import secrets
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .canon import loads_strict
from .errors import (EngineDegraded, NotFound, TxError, Unauthenticated, ValidationError)

MAX_BODY = 1024 * 1024
API_VERSION = "v1"
_REQ_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")   # RFC 9110 token: no whitespace, no controls
_CONTENT_LENGTH = re.compile(r"^[0-9]{1,10}\Z")                  # ASCII digits only, bounded before int() sees them
log = logging.getLogger("txengine.http")


class JsonFormatter(logging.Formatter):
    def format(self, record):
        base = {"ts": int(record.created * 1000), "level": record.levelname.lower(), "logger": record.name}
        extra = getattr(record, "fields", None)
        if extra:
            base.update(extra)
        if not extra:
            base["msg"] = record.getMessage()
        return json.dumps(base, separators=(",", ":"), sort_keys=True)


def configure_logging(stream=None, level=logging.INFO):
    h = logging.StreamHandler(stream or sys.stderr)
    h.setFormatter(JsonFormatter())
    log.handlers[:] = [h]
    log.setLevel(level)
    log.propagate = False


class FailureThrottle:
    """Fixed-window limiter on failed authentication per client address."""

    def __init__(self, limit=20, window_s=60):
        self.limit, self.window = limit, window_s
        self._hits: dict[str, tuple[float, int]] = {}
        self._lock = threading.Lock()

    def blocked(self, who: str) -> bool:
        with self._lock:
            t, n = self._hits.get(who, (0, 0))
            return time.monotonic() - t < self.window and n >= self.limit

    def fail(self, who: str):
        with self._lock:
            now = time.monotonic()
            t, n = self._hits.get(who, (now, 0))
            if now - t >= self.window:
                t, n = now, 0
            self._hits[who] = (t, n + 1)
            if len(self._hits) > 10_000:
                self._hits = {k: v for k, v in self._hits.items() if now - v[0] < self.window}


ROUTES: list = []


def route(method: str, pattern: str, public=False):
    rx = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + r"\Z")

    def deco(fn):
        ROUTES.append((method, rx, pattern, fn, public))
        return fn
    return deco


def _int_q(q, name, default, lo=0, hi=10_000):
    try:
        v = int(q.get(name, [default])[0])
    except ValueError:
        raise ValidationError(f"query parameter {name} must be an integer") from None
    if not lo <= v <= hi:
        raise ValidationError(f"query parameter {name} out of range")
    return v


class Ctx:
    def __init__(self, engine, principal, body, query, params, headers, service):
        self.e, self.p, self.body, self.q, self.params, self.headers, self.service = engine, principal, body, query, params, headers, service

    def need(self, *fields, optional=()):
        if not isinstance(self.body, dict):
            raise ValidationError("request body must be a JSON object")
        extra = set(self.body) - set(fields) - set(optional)
        missing = [f for f in fields if f not in self.body]
        if extra or missing:
            raise ValidationError("unexpected or missing fields", unexpected=sorted(extra), missing=missing)
        return self.body


# ---- operations ----------------------------------------------------------------
@route("GET", "/healthz", public=True)
def healthz(c):
    return 200, {"status": "ok"}


@route("GET", "/readyz", public=True)
def readyz(c):
    st = c.e.stats()
    ready = not st["degraded"] and c.service.worker_healthy()
    return (200 if ready else 503), {"ready": ready, "degraded": st["degraded"], "head_seq": st["head_seq"]}


@route("GET", "/metrics")
def metrics(c):
    c.e.principal_info(c.p)
    from . import authz
    authz.authorize(c.e.state, c.p, "system.admin")
    c.e.metrics.set("head_seq", c.e.state.head_seq)
    return 200, ("text", c.e.metrics.render())


@route("POST", "/v1/admin/checkpoint")
def checkpoint(c):
    return 200, {"path": c.e.checkpoint(c.p)}


@route("POST", "/v1/admin/verify")
def verify(c):
    return 200, c.e.verify(c.p)


@route("POST", "/v1/admin/pump")
def pump(c):
    from . import authz
    authz.authorize(c.e.state, c.p, "system.admin")
    return 200, {"pump": c.e.pump(), "scheduled": c.e.run_scheduled(), "expired": c.e.expire_due(), "batches_closed": c.e.tick_batches()}


@route("GET", "/v1/whoami")
def whoami(c):
    return 200, c.e.principal_info(c.p)


# ---- identity ---------------------------------------------------------------------
@route("POST", "/v1/orgs")
def create_org(c):
    b = c.need("org_id", "name")
    return 201, c.e.create_org(c.p, b["org_id"], b["name"])


@route("POST", "/v1/orgs/{org}/principals")
def create_principal(c):
    b = c.need("principal_id", "roles")
    return 201, c.e.create_principal(c.p, c.params["org"], b["principal_id"], b["roles"])


@route("POST", "/v1/orgs/{org}/principals/{pid}/tokens")
def issue_token(c):
    b = c.need(optional=("ttl_ms",))
    target = c.e.state.principals.get(c.params["pid"])
    if target is None or target.org != c.params["org"]:
        raise NotFound("principal not found")
    return 201, {"token": c.e.issue_token(c.p, c.params["pid"], b.get("ttl_ms"))}


@route("POST", "/v1/tokens/{token_id}/revoke")
def revoke_token(c):
    c.e.revoke_token(c.p, c.params["token_id"])
    return 200, {"revoked": True}


# ---- ledger ---------------------------------------------------------------------------
@route("POST", "/v1/orgs/{org}/accounts")
def open_account(c):
    b = c.need("account_id", "name", "currency", "type", optional=("parent", "overdraft_limit", "tags"))
    return 201, c.e.open_account(c.p, c.params["org"], b["account_id"], b["name"], b["currency"], b["type"], b.get("parent"),
                                 False, b.get("tags"), b.get("overdraft_limit", 0))


@route("GET", "/v1/orgs/{org}/accounts")
def list_accounts(c):
    return 200, {"accounts": c.e.list_accounts(c.p, c.params["org"])}


@route("GET", "/v1/orgs/{org}/accounts/{id}")
def get_account(c):
    return 200, c.e.get_account(c.p, c.params["org"], c.params["id"])


@route("GET", "/v1/orgs/{org}/accounts/{id}/balance")
def balance(c):
    date = c.q.get("as_of", [None])[0]
    seq = c.q.get("seq", [None])[0]
    return 200, {"balance": c.e.balance_as_of(c.p, c.params["org"], c.params["id"], date, None if seq is None else _int_q(c.q, "seq", 0, 0, 10**12))}


@route("GET", "/v1/orgs/{org}/accounts/{id}/rollup")
def rollup(c):
    return 200, c.e.rollup(c.p, c.params["org"], c.params["id"])


@route("POST", "/v1/orgs/{org}/accounts/{id}/restrictions")
def restrict(c):
    b = c.need("restrictions", optional=("expected_version",))
    return 200, c.e.restrict_account(c.p, c.params["org"], c.params["id"], b["restrictions"], b.get("expected_version"))


@route("POST", "/v1/orgs/{org}/accounts/{id}/close")
def close_account(c):
    return 200, c.e.close_account(c.p, c.params["org"], c.params["id"])


@route("POST", "/v1/orgs/{org}/periods")
def open_period(c):
    b = c.need("period_id", "start", "end")
    return 201, c.e.open_period(c.p, c.params["org"], b["period_id"], b["start"], b["end"])


@route("POST", "/v1/orgs/{org}/periods/{id}/close")
def close_period(c):
    return 200, c.e.close_period(c.p, c.params["org"], c.params["id"])


@route("POST", "/v1/orgs/{org}/fx-rates")
def fx_rate(c):
    b = c.need("rate_id", "base", "quote", "rate", optional=("valid_from_ms", "source"))
    return 201, c.e.record_fx_rate(c.p, c.params["org"], b["rate_id"], b["base"], b["quote"], b["rate"], b.get("valid_from_ms"),
                                   b.get("source", "api"))


@route("PUT", "/v1/orgs/{org}/config/{section}")
def set_config(c):
    org, sec = c.params["org"], c.params["section"]
    setter = {"policy": c.e.set_policy, "routing": c.e.set_routing, "settlement": c.e.set_settlement_accounts, "fx": c.e.set_fx_accounts}.get(sec)
    if setter is None:
        raise NotFound("unknown config section")
    return 200, setter(c.p, org, c.body)


@route("GET", "/v1/orgs/{org}/config/{section}")
def get_config(c):
    if c.params["section"] not in ("policy", "routing", "settlement", "fx"):
        raise NotFound("unknown config section")
    return 200, c.e.get_config(c.p, c.params["org"], c.params["section"])


@route("POST", "/v1/orgs/{org}/entries")
def post_entry(c):
    b = c.need("entry_id", "lines", "effective_date", optional=("memo", "kind", "fx_rate_id", "force", "expected_versions"))
    return 201, c.e.post_entry(c.p, c.params["org"], b["entry_id"], b["lines"], b["effective_date"], b.get("memo", ""),
                               b.get("kind", "adjustment"), b.get("fx_rate_id"), b.get("force", False), b.get("expected_versions"))


@route("GET", "/v1/orgs/{org}/entries")
def list_entries(c):
    return 200, {"entries": c.e.list_entries(c.p, c.params["org"], c.q.get("account", [None])[0], _int_q(c.q, "limit", 100, 1, 1000))}


@route("GET", "/v1/orgs/{org}/entries/{id}")
def get_entry(c):
    return 200, c.e.get_entry(c.p, c.params["org"], c.params["id"])


@route("POST", "/v1/orgs/{org}/entries/{id}/reverse")
def reverse_entry(c):
    b = c.need("reversal_id", "effective_date", "reason", optional=("force",))
    return 201, c.e.reverse_entry(c.p, c.params["org"], c.params["id"], b["reversal_id"], b["effective_date"], b["reason"], b.get("force", False))


@route("GET", "/v1/orgs/{org}/trial-balance")
def trial_balance(c):
    return 200, c.e.trial_balance(c.p, c.params["org"], c.q.get("date", [""])[0])


@route("POST", "/v1/orgs/{org}/holds")
def place_hold(c):
    b = c.need("hold_id", "account_id", "amount", optional=("kind", "expires_ms"))
    return 201, c.e.place_hold(c.p, c.params["org"], b["hold_id"], b["account_id"], b["amount"], b.get("kind", "reserve"), b.get("expires_ms"))


@route("POST", "/v1/orgs/{org}/holds/{id}/release")
def release_hold(c):
    return 200, c.e.release_hold(c.p, c.params["org"], c.params["id"])


# ---- transactions ------------------------------------------------------------------------
@route("POST", "/v1/orgs/{org}/transactions")
def submit(c):
    key = c.headers.get("Idempotency-Key")
    if key is None:
        raise ValidationError("Idempotency-Key header is required")
    view, dup = c.e.submit(c.p, c.params["org"], key, c.body)
    return (200 if dup else 201), {"transaction": view, "duplicate": dup}


@route("GET", "/v1/orgs/{org}/transactions")
def list_txns(c):
    return 200, {"transactions": c.e.list_txns(c.p, c.params["org"], c.q.get("state", [None])[0], _int_q(c.q, "limit", 100, 1, 1000))}


@route("GET", "/v1/orgs/{org}/transactions/{id}")
def get_txn(c):
    return 200, c.e.get_txn(c.p, c.params["org"], c.params["id"])


@route("POST", "/v1/orgs/{org}/transactions/{id}/approve")
def approve(c):
    b = c.need(optional=("expected_version",))
    return 200, c.e.approve(c.p, c.params["org"], c.params["id"], b.get("expected_version"))


@route("POST", "/v1/orgs/{org}/transactions/{id}/reject")
def reject(c):
    b = c.need(optional=("reason",))
    return 200, c.e.reject(c.p, c.params["org"], c.params["id"], b.get("reason", ""))


@route("POST", "/v1/orgs/{org}/transactions/{id}/cancel")
def cancel(c):
    b = c.need(optional=("reason",))
    return 200, c.e.cancel(c.p, c.params["org"], c.params["id"], b.get("reason", "cancelled"))


@route("POST", "/v1/orgs/{org}/transactions/{id}/reverse")
def reverse(c):
    b = c.need("reason", optional=("effective_date", "force", "expected_version"))
    return 200, c.e.reverse_txn(c.p, c.params["org"], c.params["id"], b["reason"], b.get("effective_date"), b.get("force", False),
                                b.get("expected_version"))


# ---- settlement and disputes ----------------------------------------------------------------
@route("GET", "/v1/orgs/{org}/batches")
def list_batches(c):
    return 200, {"batches": c.e.list_batches(c.p, c.params["org"])}


@route("GET", "/v1/orgs/{org}/batches/{id}")
def get_batch(c):
    return 200, c.e.get_batch(c.p, c.params["org"], c.params["id"])


@route("POST", "/v1/orgs/{org}/batches/{id}/{action}")
def batch_action(c):
    org, bid, act = c.params["org"], c.params["id"], c.params["action"]
    if act == "close":
        return 200, c.e.close_batch(c.p, org, bid)
    if act == "submit":
        return 200, c.e.submit_batch(c.p, org, bid)
    if act == "reconcile":
        b = c.need(optional=("lines",))
        return 200, c.e.reconcile_batch(c.p, org, bid, b.get("lines"))
    if act == "finalize":
        return 200, c.e.finalize_batch(c.p, org, bid)
    raise NotFound("unknown batch action")


@route("GET", "/v1/orgs/{org}/batches/{id}/report")
def batch_report(c):
    return 200, c.e.reconciliation_report(c.p, c.params["org"], c.params["id"])


@route("GET", "/v1/orgs/{org}/exceptions")
def list_exceptions(c):
    return 200, {"exceptions": c.e.list_exceptions(c.p, c.params["org"], c.q.get("batch", [None])[0])}


@route("POST", "/v1/orgs/{org}/exceptions/{id}/investigate")
def investigate(c):
    return 200, c.e.investigate_exception(c.p, c.params["org"], c.params["id"])


@route("POST", "/v1/orgs/{org}/exceptions/{id}/resolve")
def resolve(c):
    b = c.need("action", "note")
    return 200, c.e.resolve_exception(c.p, c.params["org"], c.params["id"], b["action"], b["note"])


@route("POST", "/v1/orgs/{org}/disputes")
def open_dispute(c):
    b = c.need("dispute_id", "transaction_id", "reason", optional=("amount",))
    return 201, c.e.open_dispute(c.p, c.params["org"], b["dispute_id"], b["transaction_id"], b["reason"], b.get("amount"))


@route("GET", "/v1/orgs/{org}/disputes/{id}")
def get_dispute(c):
    return 200, c.e.get_dispute(c.p, c.params["org"], c.params["id"])


@route("POST", "/v1/orgs/{org}/disputes/{id}/advance")
def advance_dispute(c):
    b = c.need("trigger", optional=("force",))
    return 200, c.e.advance_dispute(c.p, c.params["org"], c.params["id"], b["trigger"], b.get("force", False))


# ---- audit ------------------------------------------------------------------------------------
@route("GET", "/v1/orgs/{org}/audit/{kind}/{id}")
def audit(c):
    if c.params["kind"] == "txn-history":
        return 200, c.e.reconstruct_txn(c.p, c.params["org"], c.params["id"])
    return 200, {"trail": c.e.audit_trail(c.p, c.params["org"], c.params["kind"], c.params["id"])}


@route("GET", "/v1/orgs/{org}/events")
def events(c):
    return 200, {"events": c.e.events(c.p, c.params["org"], _int_q(c.q, "after", 0, 0, 10**12), _int_q(c.q, "limit", 100, 1, 1000))}


@route("GET", "/v1/orgs/{org}/state-at")
def state_at(c):
    return 200, c.e.state_at(c.p, c.params["org"], _int_q(c.q, "seq", 0, 0, 10**12))


# ---- HTTP plumbing -------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "txengine"
    sys_version = ""
    timeout = 15
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        return

    def _send(self, status, payload, headers=None):
        if isinstance(payload, tuple) and payload[0] == "text":
            body, ctype = payload[1].encode(), "text/plain; version=0.0.4"
        else:
            body, ctype = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(), "application/json"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _framing_error(self, message, **detail):
        """A request whose body boundary cannot be trusted: answer it, then close, never read on."""
        self.close_connection = True
        return ValidationError(message, **detail)

    def _declared_length(self) -> int:
        """Validate message framing and return the body length the client declared (0 if none).

        There is exactly one way to frame a body here: one Content-Length of ASCII digits. Anything
        ambiguous (a Transfer-Encoding of any kind, with or without Content-Length; repeated or
        non-numeric Content-Length; malformed or folded header lines) is refused outright and the
        connection closed, because a proxy in front may have framed the same bytes differently.
        """
        # The standard-library parser stops at the first line it cannot read as a header and silently drops
        # everything after it, so a Content-Length or Transfer-Encoding behind a bad line would be invisible
        # here yet honoured by a proxy. Any parse defect is therefore fatal for the request.
        if self.headers.defects:
            raise self._framing_error("malformed header line")
        for name, value in self.headers.items():
            if not _HEADER_NAME.match(name) or "\r" in value or "\n" in value:
                raise self._framing_error("malformed header line")
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get_all("Transfer-Encoding"):
            if lengths:
                raise self._framing_error("Content-Length and Transfer-Encoding must not both be present")
            raise self._framing_error("Transfer-Encoding is not supported; send a Content-Length")
        if not lengths:
            return 0
        if len(lengths) > 1:
            raise self._framing_error("multiple Content-Length headers")
        if not _CONTENT_LENGTH.match(lengths[0]) or int(lengths[0]) > MAX_BODY:
            raise self._framing_error("invalid or oversized Content-Length", max=MAX_BODY)
        return int(lengths[0])

    def _read_body(self):
        if self.command not in ("POST", "PUT") or not self._unread:
            return {}
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise ValidationError("Content-Type must be application/json")
        data = self.rfile.read(self._unread)
        if len(data) != self._unread:
            self._unread = 0
            raise self._framing_error("request body is shorter than its Content-Length")
        self._unread = 0
        return loads_strict(data)

    def _discard_unread_body(self):
        """A request answered without reading its declared body must not leave those bytes for the next parse.

        The length was validated and is at most MAX_BODY, so it is read and thrown away; if that
        cannot be done promptly the connection is closed instead.
        """
        try:
            while self._unread > 0:
                chunk = self.rfile.read(min(self._unread, 65536))
                if not chunk:
                    raise ConnectionError("client closed before sending its declared body")
                self._unread -= len(chunk)
        except (OSError, ValueError):
            self.close_connection = True
        self._unread = 0

    def _handle(self):
        t0 = time.perf_counter()
        rid = self.headers.get("X-Request-Id", "")
        rid = rid if _REQ_ID.match(rid) else secrets.token_hex(8)
        status, principal, tmpl = 500, None, "unmatched"
        extra_headers = {"X-Request-Id": rid}
        svc: Service = self.server.service
        self._unread = 0
        try:
            self._unread = self._declared_length()
            try:
                parts = urlsplit(self.path)
                query = parse_qs(parts.query, max_num_fields=20)
            except ValueError:
                raise ValidationError("malformed request target") from None
            matched = None
            path_exists = False
            for method, rx, pattern, fn, public in ROUTES:
                m = rx.match(parts.path)
                if m:
                    path_exists = True
                    if method == self.command:
                        matched = (m.groupdict(), pattern, fn, public)
                        break
            if matched is None:
                raise NotFound("no such route") if not path_exists else _MethodNotAllowed()
            params, tmpl, fn, public = matched
            if not public:
                principal = svc.authenticate(self.headers.get("Authorization"), self.client_address[0])
            body = self._read_body()
            ctx = Ctx(svc.engine, principal, body, query, params, self.headers, svc)
            if svc.draining and not public:
                raise EngineDegraded("service is shutting down")
            status, payload = fn(ctx)
        except _MethodNotAllowed:
            status, payload = 405, {"error": {"code": "method_not_allowed", "message": "method not allowed"}}
        except Unauthenticated as exc:
            status, payload = 401, {"error": exc.to_dict()}
            extra_headers["WWW-Authenticate"] = "Bearer"
        except TxError as exc:
            status, payload = exc.http_status, {"error": exc.to_dict()}
        except (TimeoutError, ConnectionError):
            self.close_connection = True
            return
        except Exception:                       # never leak internals to a client
            log.exception("unhandled error", extra={"fields": {"request_id": rid}})
            status, payload = 500, {"error": {"code": "internal_error", "message": "internal error", "request_id": rid}}
        svc.engine.metrics.inc("http_requests", route=tmpl, status=str(status))
        ms = (time.perf_counter() - t0) * 1000
        svc.engine.metrics.observe_ms("http_request", ms)
        log.info("request", extra={"fields": {"request_id": rid, "method": self.command, "route": tmpl, "status": status,
                                              "ms": round(ms, 3), "principal": principal}})
        try:
            self._send(status, payload, extra_headers)
        except (BrokenPipeError, ConnectionError):
            self.close_connection = True
        if self._unread and not self.close_connection:
            self._discard_unread_body()

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _handle


class _MethodNotAllowed(Exception):
    pass


class Service:
    """Engine + HTTP server + background worker, with graceful shutdown."""

    def __init__(self, engine, host="127.0.0.1", port=8080, worker_interval_s=0.2, worker=True):
        self.engine = engine
        self.draining = False
        self.throttle = FailureThrottle()
        self._worker_interval = worker_interval_s
        self._worker_enabled = worker
        self._stop = threading.Event()
        self._last_tick = time.monotonic()
        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.httpd.daemon_threads = False
        self.httpd.block_on_close = True
        self.httpd.service = self
        self._worker = threading.Thread(target=self._run_worker, name="txe-worker", daemon=True)
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def authenticate(self, header, client):
        if self.throttle.blocked(client):
            from .errors import TxError as _T
            e = _T("too many failed authentication attempts")
            e.http_status, e.code = 429, "rate_limited"
            raise e
        if not header or not header.startswith("Bearer "):
            self.throttle.fail(client)
            raise Unauthenticated("missing bearer token")
        try:
            return self.engine.authenticate(header[7:].strip())
        except Unauthenticated:
            self.throttle.fail(client)
            raise

    def worker_healthy(self) -> bool:
        return not self._worker_enabled or time.monotonic() - self._last_tick < max(10 * self._worker_interval, 5)

    def _run_worker(self):
        while not self._stop.wait(self._worker_interval):
            try:
                self.engine.pump()
                self.engine.run_scheduled()
                self.engine.expire_due()
                self.engine.tick_batches()
                self._last_tick = time.monotonic()
            except EngineDegraded:
                pass
            except Exception:
                log.exception("worker error")

    def start(self):
        if self._worker_enabled:
            self._worker.start()
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="txe-http", daemon=True)
        self._thread.start()
        log.info("listening", extra={"fields": {"event": "listening", "port": self.port}})

    def shutdown(self):
        """Stop accepting, drain in-flight requests, stop the worker, checkpoint, close the journal."""
        self.draining = True
        self.httpd.shutdown()
        self.httpd.server_close()          # joins handler threads (block_on_close)
        self._stop.set()
        if self._worker.is_alive():
            self._worker.join(timeout=10)
        try:
            self.engine.checkpoint()
        finally:
            self.engine.close()
        log.info("stopped", extra={"fields": {"event": "stopped"}})

    def serve_forever(self):
        done = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: done.set())
        self.start()
        done.wait()
        self.shutdown()
