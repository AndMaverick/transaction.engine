"""HTTP request framing (Round IV review, defects D-016 to D-019).

The service speaks HTTP/1.1 with persistent connections and is expected to sit behind a reverse
proxy. Any ambiguity about where a request body ends lets a second request hide inside the first
(request smuggling) or lets a rejected request's body be parsed as the next request on the same
connection (desynchronisation). These tests drive the server with raw sockets so that the exact
bytes on the wire are under the test's control.
"""
import json
import socket

import pytest

from apihelp import Stack
from txengine.api import MAX_BODY

# A complete, authenticated request that would be answered 200 if the server ever parsed it. If it
# does, the connection has been desynchronised.
PAYLOAD = b"GET /v1/whoami HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n\r\n"


@pytest.fixture
def stack(tmp_path):
    s = Stack(tmp_path / "d")
    yield s
    s.stop()


class Raw:
    """A bare HTTP/1.1 client that reads responses one at a time from one connection."""

    def __init__(self, port, timeout=5):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.f = self.sock.makefile("rb")

    def close(self):
        self.f.close()
        self.sock.close()

    def send(self, data: bytes):
        try:
            self.sock.sendall(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def response(self):
        """Next (status, headers, parsed body), or None at end of stream."""
        try:
            line = self.f.readline()
        except (ConnectionResetError, TimeoutError):
            return None
        if not line:
            return None
        status = int(line.split()[1])
        headers = {}
        while True:
            h = self.f.readline()
            if h in (b"\r\n", b"\n", b""):
                break
            k, _, v = h.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip()
        raw = self.f.read(int(headers.get("content-length", "0")))
        try:
            body = json.loads(raw)
        except ValueError:
            body = raw
        return status, headers, body

    def rest(self):
        """Every further response until the server closes the connection or goes quiet.

        Returns (responses, closed): `closed` is True only when the server ended the stream."""
        self.sock.settimeout(0.5)
        out = []
        while True:
            try:
                r = self.response()
            except OSError:
                return out, False
            if r is None:
                return out, True
            out.append(r)
            if len(out) > 5:
                return out, False


def request(method, path, headers, body=b""):
    head = f"{method} {path} HTTP/1.1\r\nHost: x\r\n".encode()
    for k, v in headers:
        head += k + b": " + v + b"\r\n"
    return head + b"\r\n" + body


def smuggled(stack):
    return PAYLOAD % stack.platform_token.encode()


def auth(stack):
    return (b"Authorization", b"Bearer " + stack.platform_token.encode())


JSON = (b"Content-Type", b"application/json")

# (id, headers, body builder) for requests whose framing is ambiguous or malformed.
AMBIGUOUS = {
    "content-length-and-transfer-encoding": ([(b"Content-Length", b"2"), (b"Transfer-Encoding", b"chunked")], b"{}"),
    "content-length-and-unsupported-encoding": ([(b"Content-Length", b"2"), (b"Transfer-Encoding", b"gzip")], b"{}"),
    "transfer-encoding-alone": ([(b"Transfer-Encoding", b"chunked")], b"0\r\n\r\n"),
    "transfer-encoding-identity": ([(b"Transfer-Encoding", b"identity")], b""),
    "transfer-encoding-mixed-case": ([(b"Content-Length", b"2"), (b"transfer-ENCODING", b"Chunked")], b"{}"),
    "conflicting-content-lengths": ([(b"Content-Length", b"2"), (b"Content-Length", b"80")], b"{}"),
    "duplicate-identical-content-lengths": ([(b"Content-Length", b"2"), (b"Content-Length", b"2")], b"{}"),
    "content-length-list": ([(b"Content-Length", b"2, 2")], b"{}"),
    "content-length-plus-sign": ([(b"Content-Length", b"+2")], b"{}"),
    "content-length-negative": ([(b"Content-Length", b"-1")], b"{}"),
    "content-length-hex": ([(b"Content-Length", b"0x2")], b"{}"),
    "content-length-empty": ([(b"Content-Length", b"")], b"{}"),
    "content-length-unicode-digit": ([(b"Content-Length", "²".encode("latin-1"))], b"{}"),
    "content-length-thousands-of-digits": ([(b"Content-Length", b"9" * 5000)], b"{}"),
    "content-length-oversized": ([(b"Content-Length", str(MAX_BODY + 1).encode())], b"{}"),
    "space-before-colon": ([(b"Content-Length ", b"2")], b"{}"),
    "obsolete-line-folding": ([(b"Content-Length", b"2\r\n  ")], b"{}"),
    "bare-cr-in-value": ([(b"Content-Length", b"2\rX")], b"{}"),
    "malformed-header-name": ([(b"Bad Name", b"1")], b""),
    "transfer-encoding-behind-a-malformed-line": ([(b"Bad Name", b"1"), (b"Transfer-Encoding", b"chunked")], b""),
    "content-length-behind-a-malformed-line": ([(b"Content-Length ", b"2"), (b"Content-Length", b"80")], b"{}"),
}


@pytest.mark.parametrize("name", sorted(AMBIGUOUS))
def test_ambiguous_framing_is_rejected_and_the_connection_closed(stack, name):
    """No guess is ever made about where the body ends; the next request cannot be hidden in this one."""
    headers, body = AMBIGUOUS[name]
    c = Raw(stack.port)
    try:
        c.send(request("POST", "/v1/orgs", [auth(stack), JSON, *headers], body + smuggled(stack)))
        first = c.response()
        assert first is not None, "the server must answer, not just drop the connection"
        assert first[0] == 422 and first[2]["error"]["code"] == "validation_error", first
        assert first[1].get("connection", "").lower() == "close"
        later, closed = c.rest()
        assert later == [], f"bytes after the headers were executed as a request: {later}"
        assert closed, "the connection must be closed after a framing error"
    finally:
        c.close()


@pytest.mark.parametrize("method,path", [("GET", "/healthz"), ("POST", "/healthz"), ("GET", "/v1/whoami"), ("DELETE", "/v1/orgs")])
def test_framing_is_checked_before_routing_and_authentication(stack, method, path):
    """A smuggling attempt is refused even where the request itself would be answered or refused for another reason."""
    c = Raw(stack.port)
    try:
        c.send(request(method, path, [(b"Content-Length", b"2"), (b"Transfer-Encoding", b"chunked")], b"{}" + smuggled(stack)))
        first = c.response()
        assert first[0] == 422
        later, closed = c.rest()
        assert later == [] and closed
    finally:
        c.close()


def pipelined(stack, method, path, headers, body):
    """Send a request whose body is a smuggling payload plus a harmless follow-up; return (first, later, closed)."""
    c = Raw(stack.port)
    try:
        c.send(request(method, path, headers + [(b"Content-Length", str(len(body)).encode())], body)
               + request("GET", "/healthz", []))
        first = c.response()
        later, closed = c.rest()
        return first, later, closed
    finally:
        c.close()


UNREAD = {
    "unauthenticated": ("POST", "/v1/orgs", [JSON]),
    "bad-token": ("POST", "/v1/orgs", [JSON, (b"Authorization", b"Bearer k-x.y")]),
    "unknown-route": ("POST", "/nope", [JSON, "AUTH"]),
    "method-not-allowed": ("POST", "/healthz", [JSON, "AUTH"]),
    "wrong-content-type": ("POST", "/v1/orgs", [(b"Content-Type", b"text/plain"), "AUTH"]),
    "get-with-body": ("GET", "/healthz", []),
    "delete-with-body": ("DELETE", "/v1/orgs", ["AUTH"]),
    "authenticated-get-with-body": ("GET", "/v1/whoami", ["AUTH"]),
}


@pytest.mark.parametrize("name", sorted(UNREAD))
def test_a_rejected_request_does_not_leave_its_body_to_be_parsed_as_the_next_request(stack, name):
    """The body of a request refused before it was read is consumed or the connection is closed; it is never executed."""
    method, path, headers = UNREAD[name]
    headers = [auth(stack) if h == "AUTH" else h for h in headers]
    first, later, closed = pipelined(stack, method, path, headers, smuggled(stack))
    assert first is not None and first[0] in (200, 401, 404, 405, 422), first
    for status, _, body in later:
        assert not (isinstance(body, dict) and "principal_id" in body), "the smuggled request was executed"
    if not closed:
        # the connection stayed open (the unread body was drained): the follow-up must be answered exactly once, correctly
        assert len(later) == 1 and later[0][0] == 200 and later[0][2] == {"status": "ok"}, later


def test_a_rejected_request_with_a_large_body_does_not_poison_the_connection(stack):
    """Bodies close to the size limit are drained, not parsed."""
    filler = b'{"x":"' + b"a" * (MAX_BODY - 100) + b'"}'
    first, later, closed = pipelined(stack, "POST", "/v1/orgs", [JSON], filler)
    assert first[0] == 401
    assert closed or (len(later) == 1 and later[0][2] == {"status": "ok"})


def test_persistent_connections_still_work_for_well_formed_requests(stack):
    """The fix must not turn keep-alive into close-after-every-request."""
    c = Raw(stack.port)
    try:
        body = json.dumps({"org_id": "keep", "name": "Keep"}).encode()
        for _ in range(3):
            c.send(request("POST", "/v1/orgs", [auth(stack), JSON, (b"Content-Length", str(len(body)).encode())], body))
            r = c.response()
            assert r[0] in (200, 201)
            assert r[1].get("connection", "").lower() != "close"
        c.send(request("GET", "/healthz", []))
        assert c.response()[0] == 200
    finally:
        c.close()


def test_oversized_declared_body_is_refused_without_reading_it(stack):
    c = Raw(stack.port)
    try:
        c.send(request("POST", "/v1/orgs", [auth(stack), JSON, (b"Content-Length", str(MAX_BODY + 1).encode())]))
        r = c.response()
        assert r[0] == 422 and r[2]["error"]["detail"]["max"] == MAX_BODY
        assert c.rest() == ([], True)
    finally:
        c.close()


def test_short_body_closes_the_connection(stack):
    """A body shorter than its Content-Length (client stalled or gone) must not leave a half-read request behind."""
    c = Raw(stack.port, timeout=3)
    try:
        c.send(request("POST", "/v1/orgs", [auth(stack), JSON, (b"Content-Length", b"50")], b"{}"))
        c.sock.shutdown(socket.SHUT_WR)
        r = c.response()
        assert r is None or r[0] == 422
    finally:
        c.close()
    again = Raw(stack.port)                      # the service is still accepting connections
    again.send(request("GET", "/healthz", []))
    assert again.response()[0] == 200
    again.close()


@pytest.mark.parametrize("target", [
    "/healthz?" + "&".join(f"a{i}=1" for i in range(25)),
    "http://[/healthz",
    "http://[::1/healthz",
])
def test_malformed_request_targets_are_client_errors_not_server_errors(stack, target):
    c = Raw(stack.port)
    try:
        c.send(f"GET {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        r = c.response()
        assert r is not None and 400 <= r[0] < 500, r
        if r[0] == 422:
            assert r[2]["error"]["code"] == "validation_error"
    finally:
        c.close()
    c = Raw(stack.port)
    try:
        c.send(request("GET", "/healthz", []))
        assert c.response()[0] == 200
    finally:
        c.close()
