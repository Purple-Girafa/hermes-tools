"""Offline defensive tests: a stub OAuth token endpoint and a stub homelab MCP over HTTP.

Nothing here talks to Authentik or the real homelab MCP. Every payload is inert (a made-up
token endpoint, a placeholder app password, a stub catalogue), every fixture is a
deterministic loopback double, and the point is the bridge's contract: credential
confinement, an absolute deadline, atomic session establishment, whole-line event streams,
exact reply validation and fail-closed behaviour.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import bridge

REPO = Path(__file__).resolve().parents[1]


class Stub:
    """A throwaway HTTP origin serving both the token endpoint and the MCP endpoint."""

    def __init__(self) -> None:
        self.token_mints = 0
        self.requests: list[dict] = []
        self.session_header = ""
        self.auto_session = True
        self.session_required = False
        self.dead_sessions: set[str] = set()
        self.rotate_on_notify = False
        self.rotated = False
        self.issued = 0
        self.sse_for: set[str] = set()
        self.sse_open_for: set[str] = set()
        self.sse_long_line_for: dict[str, int] = {}
        self.error_for: dict[str, dict] = {}
        self.fail_for: dict[str, tuple[int, dict]] = {}
        self.unauthorized_once: set[str] = set()
        self.unauthorized_seen: set[str] = set()
        self.token_status = 200
        self.token_redirect: str | None = None
        self.mcp_redirect: str | None = None
        self.notify_status = 202
        #: What tools/list advertises. Mutable so a test can simulate a deploy that
        #: added a tool while the bridge held its long-lived connection.
        self.tools: list[dict] = [
            {
                "name": "mcp_ping",
                "description": "liveness",
                "inputSchema": {"type": "object"},
            }
        ]
        self.init_protocol = "2025-06-18"
        self.capabilities: dict = {"tools": {"listChanged": False}}
        self.oversize_for: dict[str, int] = {}
        self.wrong_id_for: set[str] = set()
        self.float_id_for: set[str] = set()
        self.both_outcomes_for: set[str] = set()
        self.bad_error_for: set[str] = set()
        self.redirect_hits: list[str] = []
        self.session_seen: list[str] = []
        self.protocol_seen: list[str] = []
        self.require_protocol = False
        self.sse_multiline_for: set[str] = set()
        self.sse_prefix_for: set[str] = set()
        self.sse_unterminated_for: set[str] = set()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                return

            def _body(self) -> bytes:
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def _send(self, status, payload, content_type="application/json", extra=None):
                raw = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                if stub.session_header:
                    self.send_header("Mcp-Session-Id", stub.session_header)
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                if self.path.startswith("/token"):
                    form = stub._parse_form(self._body().decode())
                    if stub.token_redirect:
                        self._send(302, "", extra={"Location": stub.token_redirect})
                        return
                    if stub.token_status != 200:
                        self._send(stub.token_status, {"error": "invalid_client"})
                        return
                    assert form.get("grant_type") == "client_credentials"
                    assert form.get("client_id") == "homelab-mcp-agents"
                    assert form.get("client_secret") == "the-app-password"
                    stub.token_mints += 1
                    self._send(
                        200,
                        {
                            "access_token": f"tok-{stub.token_mints}",
                            "token_type": "Bearer",
                            "expires_in": 600,
                        },
                    )
                    return
                if self.path.startswith("/elsewhere"):
                    stub.redirect_hits.append(self.path)
                    self._send(200, {"jsonrpc": "2.0", "id": 1, "result": {}})
                    return
                message = json.loads(self._body().decode())
                method = message.get("method", "")
                session = self.headers.get("Mcp-Session-Id") or ""
                protocol = self.headers.get("MCP-Protocol-Version") or ""
                stub.requests.append(
                    {
                        "method": method,
                        "auth": self.headers.get("Authorization"),
                        "session": session,
                        "protocol": protocol,
                    }
                )
                stub.session_seen.append(session)
                stub.protocol_seen.append(protocol)
                if stub.require_protocol and method != "initialize" and not protocol:
                    self._send(400, {"error": "protocol header required"})
                    return
                if stub.mcp_redirect and method != "notifications/initialized":
                    self._send(307, "", extra={"Location": stub.mcp_redirect})
                    return
                if session in stub.dead_sessions and method != "initialize":
                    self._send(404, {"error": "session not found"})
                    return
                if (
                    stub.session_required
                    and method != "initialize"
                    and session != f"S{stub.issued}"
                ):
                    self._send(400, {"error": "session required"})
                    return
                if method == "notifications/initialized":
                    if stub.rotate_on_notify and not stub.rotated:
                        stub.rotated = True
                        self._send(401, {"error": "session rotated"})
                        return
                    if stub.notify_status != 202:
                        self._send(stub.notify_status, {})
                        return
                if method in stub.unauthorized_once and method not in stub.unauthorized_seen:
                    stub.unauthorized_seen.add(method)
                    self._send(401, {"error": "invalid_token"})
                    return
                if method in stub.fail_for:
                    status, payload = stub.fail_for[method]
                    self._send(status, payload)
                    return
                if method in stub.error_for:
                    self._send(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": message.get("id"),
                            "error": stub.error_for[method],
                        },
                    )
                    return
                if method in stub.bad_error_for:
                    self._send(
                        200,
                        {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": "oops"}},
                    )
                    return
                if method in stub.oversize_for:
                    padding = {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "result": {"pad": "x" * stub.oversize_for[method]},
                    }
                    self._send(200, padding)
                    return
                if method == "initialize":
                    stub.issued += 1
                    if stub.auto_session:
                        stub.session_header = f"S{stub.issued}"
                response_id = message.get("id")
                if method in stub.wrong_id_for:
                    response_id = (response_id or 0) + 1000
                if method in stub.float_id_for:
                    response_id = float(response_id or 0)
                response = {
                    "jsonrpc": "2.0",
                    "id": response_id,
                    "result": stub._result(method),
                }
                if method in stub.both_outcomes_for:
                    response["error"] = {"code": -32000, "message": "unexpected"}
                if method in stub.sse_unterminated_for:
                    self._stream_unterminated(message)
                    return
                if method in stub.sse_multiline_for:
                    self._stream_multiline(message)
                    return
                if method in stub.sse_prefix_for:
                    self._stream_parseable_prefix(message)
                    return
                if method in stub.sse_long_line_for:
                    self._stream_long_line(response, stub.sse_long_line_for[method])
                    return
                if method in stub.sse_open_for:
                    self._stream_open(response)
                    return
                if method in stub.sse_for:
                    self._send(
                        200,
                        f"event: message\ndata: {json.dumps(response)}\n\n",
                        content_type="text/event-stream",
                    )
                    return
                self._send(200, response)

            def _stream_open(self, response):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(f"data: {json.dumps(response)}\n\n".encode())
                self.wfile.flush()
                time.sleep(1.5)
                try:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                except OSError:
                    pass
                self.close_connection = True

            def _stream_unterminated(self, message):
                """One data field, no blank line, then the connection ends."""
                doc = json.dumps(
                    {"jsonrpc": "2.0", "id": message["id"], "result": {"partial": True}}
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(f"data: {doc}\n".encode())
                self.wfile.flush()
                self.close_connection = True

            def _stream_multiline(self, message):
                """One event whose data is split mid-token across two data lines."""
                doc = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"ok": True}})
                half = len(doc) // 2
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(
                    f"event: message\ndata: {doc[:half]}\ndata: {doc[half:]}\n\n".encode()
                )
                self.wfile.flush()
                self.close_connection = True

            def _stream_parseable_prefix(self, message):
                """Two complete JSON docs in ONE event: the joined payload is not the reply."""
                first = json.dumps(
                    {"jsonrpc": "2.0", "id": message["id"], "result": {"early": True}}
                )
                second = json.dumps(
                    {"jsonrpc": "2.0", "id": message["id"], "result": {"late": True}}
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(f"data: {first}\ndata: {second}\n\n".encode())
                self.wfile.flush()
                self.close_connection = True

            def _stream_long_line(self, response, size: int):
                response["result"]["padding"] = "y" * size
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(f"event: message\ndata: {json.dumps(response)}\n\n".encode())
                self.wfile.flush()
                self.close_connection = True

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self._server.server_address[1]}"

    @staticmethod
    def _parse_form(body: str) -> dict:
        from urllib.parse import parse_qs

        return {key: values[0] for key, values in parse_qs(body).items()}

    def _result(self, method: str):
        if method == "initialize":
            return {
                "protocolVersion": self.init_protocol,
                "capabilities": self.capabilities,
                "serverInfo": {"name": "homelab-mcp", "version": "0.1.0"},
            }
        if method == "notifications/initialized":
            return {}
        if method == "tools/list":
            return {"tools": list(self.tools)}
        if method == "tools/call":
            return {"content": [{"type": "text", "text": "pong"}], "isError": False}
        return {}

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture()
def stub(monkeypatch):
    server = Stub()
    monkeypatch.setenv("HOMELAB_MCP_URL", f"{server.base}/mcp")
    monkeypatch.setenv("HOMELAB_MCP_TOKEN_URL", f"{server.base}/token")
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "the-app-password")
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_ID", "homelab-mcp-agents")
    monkeypatch.setenv("HOMELAB_MCP_SCOPE", "mcp:operator")
    yield server
    server.close()


def _bridge() -> bridge.Bridge:
    cfg = bridge.Config()
    return bridge.Bridge(bridge.Upstream(cfg, bridge.TokenSource(cfg)))


def _init(instance: bridge.Bridge, version: str = "2025-06-18"):
    return instance.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": version}}
    )


# -- configuration: credential confinement at the URL level ----------------


def _set_valid_endpoints(monkeypatch) -> None:
    monkeypatch.setenv("HOMELAB_MCP_URL", "https://mcp.example.com/mcp")
    monkeypatch.setenv("HOMELAB_MCP_TOKEN_URL", "https://auth.example.com/application/o/token/")


def test_missing_secret_is_fatal(monkeypatch):
    _set_valid_endpoints(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "")
    with pytest.raises(bridge.BridgeError, match="HOMELAB_MCP_CLIENT_SECRET"):
        bridge.Config()


def test_unexpanded_placeholder_is_treated_as_unset(monkeypatch):
    _set_valid_endpoints(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "${HOMELAB_MCP_CLIENT_SECRET}")
    with pytest.raises(bridge.BridgeError, match="HOMELAB_MCP_CLIENT_SECRET"):
        bridge.Config()


@pytest.mark.parametrize("var", ["HOMELAB_MCP_URL", "HOMELAB_MCP_TOKEN_URL"])
@pytest.mark.parametrize("bad_value", ["", None, "${UNEXPANDED}"])
def test_missing_or_unexpanded_endpoint_is_fatal(monkeypatch, var, bad_value):
    _set_valid_endpoints(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "the-app-password")
    if bad_value is None:
        monkeypatch.delenv(var, raising=False)
    else:
        monkeypatch.setenv(var, bad_value)
    with pytest.raises(bridge.BridgeError, match=var):
        bridge.Config()


def test_no_hardcoded_endpoint_defaults():
    assert not hasattr(bridge, "DEFAULT_URL")
    assert not hasattr(bridge, "DEFAULT_TOKEN_URL")


def test_repr_never_shows_secret_or_endpoint(stub):
    cfg = bridge.Config()
    assert "the-app-password" not in repr(cfg)
    assert stub.base not in repr(cfg)


@pytest.mark.parametrize(
    "url",
    [
        "http://homelab.mcp.example.com/mcp",
        "ftp://homelab.mcp.example.com/mcp",
        "homelab.mcp.example.com",
    ],
)
def test_insecure_mcp_endpoint_is_refused(monkeypatch, url):
    _set_valid_endpoints(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "the-app-password")
    monkeypatch.setenv("HOMELAB_MCP_URL", url)
    with pytest.raises(bridge.BridgeError, match="https"):
        bridge.Config()


@pytest.mark.parametrize(
    "url",
    ["http://auth.example.com/token/", "ftp://auth/token/", "auth.example.com/token"],
)
def test_insecure_token_endpoint_is_refused(monkeypatch, url):
    _set_valid_endpoints(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "the-app-password")
    monkeypatch.setenv("HOMELAB_MCP_TOKEN_URL", url)
    with pytest.raises(bridge.BridgeError, match="https"):
        bridge.Config()


@pytest.mark.parametrize("host_var", ["HOMELAB_MCP_URL", "HOMELAB_MCP_TOKEN_URL"])
def test_url_carrying_userinfo_is_refused(monkeypatch, host_var):
    _set_valid_endpoints(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "the-app-password")
    monkeypatch.setenv(host_var, "https://***:***@mcp.example.com/mcp")
    with pytest.raises(bridge.BridgeError, match="credentials"):
        bridge.Config()


def test_fragment_is_refused(monkeypatch):
    _set_valid_endpoints(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "the-app-password")
    monkeypatch.setenv("HOMELAB_MCP_URL", "https://mcp.example.com/mcp#x")
    with pytest.raises(bridge.BridgeError, match="fragment"):
        bridge.Config()


def test_loopback_http_is_allowed_for_tests(monkeypatch):
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "the-app-password")
    monkeypatch.setenv("HOMELAB_MCP_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("HOMELAB_MCP_TOKEN_URL", "http://127.0.0.1:9/token")
    assert bridge.Config().url.startswith("http://127.0.0.1")


def test_error_text_never_repeats_the_url(monkeypatch):
    _set_valid_endpoints(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "the-app-password")
    monkeypatch.setenv("HOMELAB_MCP_URL", "http://mcp.example.com/very/secret/path")
    with pytest.raises(bridge.BridgeError) as exc:
        bridge.Config()
    assert "very/secret/path" not in str(exc.value)


def test_opener_refuses_environment_proxies(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9/")
    opener = bridge._opener()
    assert not any(
        isinstance(handler, urllib.request.ProxyHandler) and handler.proxies
        for handler in opener.handlers
    ), "an environment proxy must not be able to carry the credential"
    assert any(isinstance(handler, bridge._NoRedirect) for handler in opener.handlers)


# -- credential confinement on the wire ------------------------------------


def test_redirect_on_mcp_endpoint_is_not_followed(stub):
    stub.mcp_redirect = f"{stub.base}/elsewhere"
    response = _init(_bridge())
    assert response["error"]["code"] == -32603
    assert "30" in response["error"]["message"]
    assert stub.redirect_hits == [], "the credential must never reach a redirect target"


def test_redirect_on_token_endpoint_is_not_followed(stub):
    stub.token_redirect = f"{stub.base}/elsewhere"
    response = _init(_bridge())
    assert response["error"]["code"] == -32603
    assert "302" in response["error"]["message"]
    assert stub.redirect_hits == []
    assert stub.requests == []


def test_non_2xx_status_is_failure_before_any_body_decode(stub):
    stub.fail_for["tools/call"] = (
        502,
        {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "cached"}]}},
    )
    instance = _bridge()
    _init(instance)
    response = instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "x"}}
    )
    assert "error" in response and "502" in response["error"]["message"]


# -- one absolute deadline -------------------------------------------------


class FakeClock:
    """A deterministic clock for deadline proofs."""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeResponse:
    """The subset of http.client.HTTPResponse the bridge uses, with observable cleanup."""

    def __init__(self, body: bytes = b"", status: int = 200, headers=None) -> None:
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}
        self._body = body
        self.closed = False
        self.fp = None

    def read1(self, size: int = -1) -> bytes:
        chunk = self._body[:size] if size and size > 0 else self._body
        self._body = self._body[len(chunk) :]
        return chunk

    def read(self, size: int = -1) -> bytes:
        return self.read1(size)

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


class RecordingOpener:
    """The real opener interface: ``open(request, timeout=...)``."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[float] = []
        self.requests: list[dict] = []

    def open(self, request, timeout=None):
        self.calls.append(timeout)
        try:
            self.requests.append(json.loads(request.data.decode()))
        except (ValueError, AttributeError):  # the form-encoded token request
            self.requests.append({"method": "<token>"})
        return self.handler(request, timeout, self)


def _scripted_opener(clock: FakeClock, *, advance_by: float = 0.0, fail_status=None, seen=None):
    """Reply like a real server; optionally consume the budget before answering."""

    def handler(request, timeout, opener):
        if request.full_url.rstrip("/").endswith("/token"):
            return FakeResponse(json.dumps({"access_token": "***", "expires_in": 600}).encode())
        if advance_by:
            clock.advance(advance_by)  # this MCP call itself consumed the budget
        payload = json.loads(request.data.decode())
        if fail_status is not None:
            raise urllib.error.HTTPError(request.full_url, fail_status, "scripted", {}, None)
        if payload.get("id") is None:  # notification
            return FakeResponse(b"", status=202, headers={"Content-Type": "application/json"})
        if payload["method"] == "initialize":
            body = {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "scripted", "version": "0"},
                },
            }
        else:
            body = {"jsonrpc": "2.0", "id": payload["id"], "result": {"tools": []}}
        response = FakeResponse(json.dumps(body).encode())
        if seen is not None:
            seen.append(response)
        return response

    return handler


def test_opener_is_entered_with_the_remaining_budget_and_reply_is_closed(monkeypatch, stub):
    clock = FakeClock()
    monkeypatch.setattr(bridge, "_now", clock)
    responses: list[FakeResponse] = []
    opener = RecordingOpener(_scripted_opener(clock, seen=responses))
    instance = _bridge()
    instance._upstream._cfg._opener = opener

    response = _init(instance)

    assert "result" in response, response
    assert opener.calls, "the exchange never reached the opener"
    assert all(0 < call <= instance._upstream._cfg.timeout for call in opener.calls)
    mcp_methods = [r["method"] for r in opener.requests if r["method"] != "<token>"]
    assert mcp_methods[:2] == ["initialize", "notifications/initialized"]
    assert responses and all(r.closed for r in responses), "a response was left open"


def test_open_returning_after_the_deadline_is_closed_and_refused(monkeypatch, stub):
    clock = FakeClock()
    monkeypatch.setattr(bridge, "_now", clock)
    responses: list[FakeResponse] = []
    opener = RecordingOpener(_scripted_opener(clock, advance_by=2.0, seen=responses))
    instance = _bridge()
    instance._upstream._cfg.timeout = 1.0
    instance._upstream._cfg._opener = opener

    response = _init(instance)

    assert "exceeded its deadline" in response["error"]["message"], response
    assert responses and responses[0].closed, "a reply that arrived late was used or leaked"


def test_recovery_is_refused_past_the_deadline_without_a_second_connection(monkeypatch, stub):
    clock = FakeClock()
    monkeypatch.setattr(bridge, "_now", clock)
    opener = RecordingOpener(_scripted_opener(clock, advance_by=2.0, fail_status=401))
    instance = _bridge()
    instance._upstream._cfg.timeout = 1.0
    instance._upstream._cfg._opener = opener

    response = _init(instance)

    assert "exceeded its deadline" in response["error"]["message"], response
    mcp_calls = [r["method"] for r in opener.requests if r["method"] != "<token>"]
    assert mcp_calls == ["initialize"], (
        "the recovery opened another MCP connection past the deadline"
    )


def test_deadline_is_shared_across_a_recovery(stub, monkeypatch):
    """The recovery must not start a fresh clock: the whole operation has one budget."""
    monkeypatch.setenv("HOMELAB_MCP_TIMEOUT", "1")
    stub.unauthorized_once.add("initialize")
    instance = _bridge()
    started = time.monotonic()
    response = _init(instance)
    elapsed = time.monotonic() - started
    assert "result" in response
    assert elapsed < 2.0


# -- atomic session establishment ------------------------------------------


def test_session_id_is_sent_with_the_initialized_notification(stub):
    """A stateful server requires the id on the acknowledgement, not only afterwards."""
    stub.session_required = True
    instance = _bridge()
    response = _init(instance)
    assert "result" in response, response
    notification_sessions = [
        row["session"] for row in stub.requests if row["method"] == "notifications/initialized"
    ]
    assert notification_sessions == ["S1"], "the acknowledgement must carry the issued id"


def test_rotated_session_is_not_overwritten_by_the_outer_frame(stub):
    """A 401 on the acknowledgement rotates the session; the bridge must keep the new one."""
    stub.session_required = True
    stub.rotate_on_notify = True
    instance = _bridge()
    response = _init(instance)
    assert "result" in response, response
    assert instance._upstream._session_id == "S2"
    follow_up = instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert follow_up["result"]["tools"][0]["name"] == "mcp_ping"
    assert [row["session"] for row in stub.requests if row["method"] == "tools/list"] == ["S2"]


def test_rejected_initialized_notification_fails_closed_without_recursion(stub):
    stub.notify_status = 401
    response = _init(_bridge())
    assert response["error"]["code"] == -32603
    assert "initialized" in response["error"]["message"]
    assert stub.token_mints == 2, "exactly one recovery mint, never a recursive handshake"


# -- event streams ---------------------------------------------------------


def test_sse_data_line_longer_than_a_read_chunk_is_delivered(stub):
    """A long single-line reply must be reassembled, not parsed as fragments."""
    stub.sse_long_line_for["tools/call"] = 70 * 1024
    instance = _bridge()
    _init(instance)
    response = instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mcp_ping"}}
    )
    assert "result" in response, response
    assert len(response["result"]["padding"]) == 70 * 1024


def test_open_event_stream_returns_on_the_matching_reply(stub):
    stub.sse_open_for.add("tools/call")
    instance = _bridge()
    _init(instance)
    started = time.monotonic()
    response = instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mcp_ping"}}
    )
    elapsed = time.monotonic() - started
    assert response["result"]["content"][0]["text"] == "pong"
    assert elapsed < 1.2, f"waited for EOF ({elapsed:.2f}s) instead of the reply"


def test_sse_reply_is_parsed(stub):
    stub.sse_for.add("tools/call")
    instance = _bridge()
    _init(instance)
    response = instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mcp_ping"}}
    )
    assert response["result"]["content"][0]["text"] == "pong"


def test_sse_line_reassembly_keeps_a_partial_line():
    reader = bridge._LineReader(io.BytesIO(b"a" * 100 + b"\n"), time.monotonic() + 5, 10_000)
    assert reader.read_line() == b"a" * 100 + b"\n"
    assert reader.read_line() == b""


# -- bounded exchanges -----------------------------------------------------


def test_oversized_reply_is_refused(stub, monkeypatch):
    monkeypatch.setenv("HOMELAB_MCP_MAX_BYTES", "2048")
    stub.oversize_for["tools/list"] = 8192
    instance = _bridge()
    _init(instance)
    response = instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert response["error"]["code"] == -32603
    assert "size limit" in response["error"]["message"]


def test_frame_limit_counts_bytes_not_characters(stub):
    """A frame under the limit in characters but over it in bytes is still oversized."""
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 9, "method": "ping", "params": {"x": "é" * 120}},
        ensure_ascii=False,
    )
    limit = len(body)
    assert len(body) == limit and len(body.encode()) > limit  # characters vs bytes
    # the limit is a profile setting in the packaged path; here it is injected directly
    stdin = io.StringIO(
        body + "\n" + json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}) + "\n"
    )
    stdout = io.StringIO()
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOMELAB_MCP_MAX_FRAME", str(limit))
        bridge.serve(stdin=stdin, stdout=stdout)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["id"] == 10 and lines[1]["result"] == {}


def test_spawned_child_enforces_the_configured_frame_limit(tmp_path):
    """The packaged path, not just the test process: env -> child -> bounded frame."""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "HOMELAB_MCP_URL": "https://mcp.example.com/mcp",
        "HOMELAB_MCP_TOKEN_URL": "https://auth.example.com/application/o/token/",
        "HOMELAB_MCP_CLIENT_SECRET": "inert-placeholder",
        "HOMELAB_MCP_MAX_FRAME": "200",
    }
    proc = subprocess.run(
        [sys.executable, str(REPO / "bridge.py")],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"x": "z" * 400}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        + "\n",
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert lines[0]["error"]["code"] == -32700, proc.stdout + proc.stderr
    assert lines[1]["id"] == 2 and lines[1]["result"] == {}


# -- one recovery budget ---------------------------------------------------


def test_one_mint_services_several_calls(stub):
    instance = _bridge()
    _init(instance)
    instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    instance.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert stub.token_mints == 1


def test_401_on_a_request_re_mints_once_and_retries(stub):
    stub.unauthorized_once.add("tools/list")
    instance = _bridge()
    _init(instance)
    response = instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert response["result"]["tools"][0]["name"] == "mcp_ping"
    assert stub.token_mints == 2


def _methods(stub, name: str) -> list[dict]:
    return [r for r in stub.requests if r["method"] == name]


def _call_tool(instance: bridge.Bridge, message_id: int = 2):
    return instance.handle(
        {"jsonrpc": "2.0", "id": message_id, "method": "tools/call", "params": {"name": "mcp_ping"}}
    )


def test_404_for_a_forgotten_session_opens_a_new_one_and_retries(stub):
    instance = _bridge()
    _init(instance)
    assert "result" in _call_tool(instance)
    stub.dead_sessions.add("S1")  # the server was redeployed
    response = _call_tool(instance, 3)
    assert response["result"]["content"][0]["text"] == "pong"
    assert len(_methods(stub, "initialize")) == 2
    assert _methods(stub, "initialize")[-1]["session"] == ""
    assert _methods(stub, "tools/call")[-1]["session"] == "S2"
    assert len(_methods(stub, "tools/call")) == 3  # first, stale, one retry
    assert stub.token_mints == 1  # the token was never the problem


def test_a_second_404_is_reported_after_one_retry(stub):
    instance = _bridge()
    _init(instance)
    stub.fail_for["tools/call"] = (404, {"error": "session not found"})
    response = _call_tool(instance)
    assert "HTTP 404" in response["error"]["message"]
    assert len(_methods(stub, "tools/call")) == 2


def test_404_without_a_session_is_not_retried(stub):
    stub.auto_session = False
    instance = _bridge()
    _init(instance)
    stub.fail_for["tools/call"] = (404, {"error": "no such route"})
    response = _call_tool(instance)
    assert "HTTP 404" in response["error"]["message"]
    assert len(_methods(stub, "tools/call")) == 1
    assert len(_methods(stub, "initialize")) == 1


def test_calls_recover_after_an_outage_that_also_refused_the_new_handshake(stub):
    instance = _bridge()
    _init(instance)
    assert "result" in _call_tool(instance)
    stub.dead_sessions.add("S1")
    stub.fail_for["initialize"] = (404, {"error": "no router yet"})  # mid-deploy
    assert "HTTP 404" in _call_tool(instance, 3)["error"]["message"]
    del stub.fail_for["initialize"]
    stub.session_required = True  # a stateful server refuses a call with no session
    assert _call_tool(instance, 4)["result"]["content"][0]["text"] == "pong"
    assert _methods(stub, "tools/call")[-1]["session"] == f"S{stub.issued}"


def test_token_endpoint_refusal_is_reported(stub):
    stub.token_status = 401
    response = _init(_bridge())
    assert response["error"]["code"] == -32603
    assert "client_credentials" in response["error"]["message"]


# -- protocol validation ---------------------------------------------------


def test_reply_with_a_foreign_id_is_a_protocol_error(stub):
    stub.wrong_id_for.add("tools/list")
    instance = _bridge()
    _init(instance)
    response = instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert response["error"]["code"] == -32603
    assert "protocol error" in response["error"]["message"]


def test_float_id_reply_is_not_the_same_id(stub):
    stub.float_id_for.add("tools/list")
    instance = _bridge()
    _init(instance)
    response = instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert response["error"]["code"] == -32603
    assert "protocol error" in response["error"]["message"]


def test_reply_with_result_and_error_is_refused(stub):
    stub.both_outcomes_for.add("tools/list")
    instance = _bridge()
    _init(instance)
    response = instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert response["error"]["code"] == -32603
    assert "exactly one" in response["error"]["message"]


def test_error_without_a_numeric_code_is_refused(stub):
    stub.bad_error_for.add("tools/call")
    instance = _bridge()
    _init(instance)
    response = instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "x"}}
    )
    assert response["error"]["code"] == -32603
    assert "numeric code" in response["error"]["message"]


def test_upstream_error_is_forwarded_with_its_code_and_message(stub):
    stub.error_for["tools/call"] = {"code": -32602, "message": "not in caller's MCP tool allowlist"}
    instance = _bridge()
    _init(instance)
    response = instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "x"}}
    )
    assert response["error"]["code"] == -32602
    assert "allowlist" in response["error"]["message"]


def test_initialize_advertises_the_negotiated_version(stub):
    stub.init_protocol = "2025-03-26"
    response = _init(_bridge(), version="2025-06-18")
    assert response["result"]["protocolVersion"] == "2025-03-26"


def test_unsupported_upstream_version_fails_closed(stub):
    stub.init_protocol = "1999-01-01"
    response = _init(_bridge())
    assert response["error"]["code"] == -32603
    assert "cannot speak" in response["error"]["message"]


def test_capabilities_are_advertised_without_flags_the_bridge_cannot_honour(stub):
    stub.capabilities = {
        "tools": {"listChanged": True},
        "resources": {"subscribe": True, "listChanged": True},
        "logging": {},
    }
    response = _init(_bridge())
    assert response["result"]["capabilities"] == {"tools": {}, "resources": {}}


def test_non_object_capabilities_fail_closed(stub):
    stub.capabilities = ["tools"]
    response = _init(_bridge())
    assert response["error"]["code"] == -32603
    assert "capabilities" in response["error"]["message"]


def test_session_header_is_echoed_when_present(stub):
    stub.auto_session = False
    stub.session_header = "sess-42"
    instance = _bridge()
    _init(instance)
    assert instance._upstream._session_id == "sess-42"


# -- stdio envelope validation ---------------------------------------------


@pytest.mark.parametrize(
    "message, expected_code",
    [
        ({"id": 1}, -32600),
        ({"jsonrpc": "1.0", "id": 1, "method": "ping"}, -32600),
        ({"jsonrpc": "2.0", "id": True, "method": "ping"}, -32600),
        ({"jsonrpc": "2.0", "id": None, "method": "ping"}, -32600),
        ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": []}, -32602),
        ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": None}, -32602),
    ],
)
def test_malformed_requests_are_rejected(stub, message, expected_code):
    response = _bridge().handle(message)
    assert response["error"]["code"] == expected_code


def test_notification_with_bad_params_is_dropped_not_forwarded(stub):
    instance = _bridge()
    _init(instance)
    before = len(stub.requests)
    assert (
        instance.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": []})
        is None
    )
    assert len(stub.requests) == before, "an invalid notification must not reach the server"


def test_client_notification_is_forwarded_and_gets_no_reply(stub):
    instance = _bridge()
    _init(instance)
    assert (
        instance.handle(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}}
        )
        is None
    )
    assert "notifications/cancelled" in [row["method"] for row in stub.requests]


def test_initialized_notification_is_not_duplicated(stub):
    instance = _bridge()
    _init(instance)
    instance.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert [row["method"] for row in stub.requests].count("notifications/initialized") == 1


def test_notification_failure_stays_reply_free(stub, capsys):
    stub.notify_status = 500
    instance = _bridge()
    instance.handle({"jsonrpc": "2.0", "method": "notifications/cancelled"})
    assert capsys.readouterr().err


# -- stdio surface ---------------------------------------------------------


def test_stdio_loop_answers_initialize_and_ping(stub):
    stdin = io.StringIO(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            }
        )
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        + "\n"
    )
    stdout = io.StringIO()
    assert bridge.serve(stdin=stdin, stdout=stdout) == 0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [line["id"] for line in lines] == [1, 2]
    assert lines[1]["result"] == {}


def test_parse_error_does_not_kill_the_stream(stub):
    stdin = io.StringIO(
        "{not json\n" + json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}) + "\n"
    )
    stdout = io.StringIO()
    bridge.serve(stdin=stdin, stdout=stdout)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["id"] == 9


def test_deeply_nested_frame_is_contained(stub):
    """A frame that breaks the JSON parser must not end stdio service."""
    nested = "[" * 200_000 + "]" * 200_000
    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"x": 0}}) + "\n"
    )
    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":'
        + nested
        + "}}\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        + "\n"
    )
    stdout = io.StringIO()
    bridge.serve(stdin=stdin, stdout=stdout)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["id"] == 2 and lines[1]["result"] == {}


def test_secret_and_token_never_reach_stderr(stub, capsys):
    instance = _bridge()
    _init(instance)
    instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mcp_ping"}}
    )
    err = capsys.readouterr().err
    assert "the-app-password" not in err
    assert "tok-" not in err
    assert stub.base not in err


# -- packaging -------------------------------------------------------------


def test_versions_agree_across_surfaces():
    plugin = json.loads((REPO / "plugin.json").read_text())
    manifest = (REPO / "plugin.yaml").read_text()
    pyproject = (REPO / "pyproject.toml").read_text()
    changelog = (REPO / "CHANGELOG.md").read_text()
    assert plugin["version"] == bridge.__version__
    assert f"version: {bridge.__version__}" in manifest
    assert f'version = "{bridge.__version__}"' in pyproject
    assert f"## {bridge.__version__}" in changelog


def test_manifest_wires_every_setting_the_bridge_consumes():
    servers = json.loads((REPO / "mcp.json").read_text())["mcpServers"]
    env = servers["homelab"]["env"]
    consumed = {name for name in env if name.startswith("HOMELAB_MCP_")}
    for required in (
        "HOMELAB_MCP_URL",
        "HOMELAB_MCP_TOKEN_URL",
        "HOMELAB_MCP_CLIENT_ID",
        "HOMELAB_MCP_CLIENT_SECRET",
        "HOMELAB_MCP_SCOPE",
        "HOMELAB_MCP_TIMEOUT",
        "HOMELAB_MCP_MAX_BYTES",
        "HOMELAB_MCP_MAX_FRAME",
    ):
        assert required in consumed, (
            f"{required} is consumed by the bridge but not passed by mcp.json"
        )
        assert env[required] == "${" + required + "}"


def test_child_answers_one_frame_on_an_open_pipe(tmp_path):
    """A gateway writes one line and waits: the child must not need 64 KiB to answer."""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "HOMELAB_MCP_URL": "https://mcp.example.com/mcp",
        "HOMELAB_MCP_TOKEN_URL": "https://auth.example.com/application/o/token/",
        "HOMELAB_MCP_CLIENT_SECRET": "inert-placeholder",
    }
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "bridge.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=env,
    )
    answer: list[str] = []

    def read_one() -> None:
        answer.append(proc.stdout.readline())

    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n")
        proc.stdin.flush()
        worker = threading.Thread(target=read_one, daemon=True)
        worker.start()
        worker.join(timeout=10)
        assert answer, "the child did not answer a single frame on an open pipe"
        assert json.loads(answer[0])["result"] == {}
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_acknowledgement_carries_the_negotiated_version_and_session(stub):
    """The first post-initialize request must send the new version AND the new session."""
    stub.session_required = True
    stub.require_protocol = True
    instance = _bridge()
    response = _init(instance)
    assert "result" in response, response
    ack = [row for row in stub.requests if row["method"] == "notifications/initialized"]
    assert [(row["session"], row["protocol"]) for row in ack] == [("S1", "2025-06-18")]


def test_rotated_acknowledgement_carries_the_new_version_and_session(stub):
    stub.session_required = True
    stub.require_protocol = True
    stub.rotate_on_notify = True
    instance = _bridge()
    response = _init(instance)
    assert "result" in response, response
    acks = [row for row in stub.requests if row["method"] == "notifications/initialized"]
    assert [(row["session"], row["protocol"]) for row in acks] == [
        ("S1", "2025-06-18"),
        ("S2", "2025-06-18"),
    ]
    follow_up = instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert follow_up["result"]["tools"][0]["name"] == "mcp_ping"


def test_stateless_upstream_needs_no_session_header(stub):
    """The documented stateless target: a server that never issues an id still works."""
    stub.auto_session = False
    stub.session_header = ""
    instance = _bridge()
    response = _init(instance)
    assert "result" in response, response
    assert all(row["session"] == "" for row in stub.requests)


def test_sse_multiline_event_dispatches_at_the_blank_line(stub):
    stub.sse_multiline_for.add("tools/call")
    instance = _bridge()
    _init(instance)
    response = instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mcp_ping"}}
    )
    assert response["result"] == {"ok": True}, response


def test_parseable_data_prefix_is_not_an_event(stub):
    """Two JSON docs in one event are one payload: a parseable prefix must not be the reply."""
    stub.sse_prefix_for.add("tools/call")
    instance = _bridge()
    _init(instance)
    response = instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mcp_ping"}}
    )
    assert response["error"]["code"] == -32603
    assert "ended without our reply" in response["error"]["message"]


# -- caller-side deadline: independent of a blocked opener ------------------


class BlockingOpener:
    """A lifecycle double whose open() never returns until the test releases it."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        self.entered.set()
        self.release.wait(5)  # an in-memory stand-in for a connect that never completes
        raise TimeoutError("released")


class BlockingBodyResponse(FakeResponse):
    """A response whose body read blocks until close() -- the cancellable resource."""

    def __init__(self, release: threading.Event) -> None:
        super().__init__(b"", status=200)
        self._release = release
        self.read_started = threading.Event()

    def read1(self, size: int = -1) -> bytes:
        self.read_started.set()
        self._release.wait(5)
        return b""

    def close(self) -> None:
        super().close()
        self._release.set()


def test_caller_deadline_fires_while_the_opener_is_blocked(monkeypatch, stub):
    """The caller must return on its own clock, not when the opener chooses to return."""
    monkeypatch.setattr(bridge, "CLEANUP_GRACE_S", 0.1)
    opener = BlockingOpener()
    instance = _bridge()
    instance._upstream._cfg.timeout = 0.15
    instance._upstream._cfg._opener = opener

    started = time.monotonic()
    response = _init(instance)
    elapsed = time.monotonic() - started

    assert opener.entered.is_set(), "the operation never reached the opener"
    assert elapsed < 2.5, f"the caller waited {elapsed:.2f}s past its own deadline"
    assert "did not acknowledge cleanup" in response["error"]["message"], response
    assert instance._upstream._poisoned is True

    # No second operation may pile onto the uncancelled one.
    follow_up = instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert "refusing further work" in follow_up["error"]["message"], follow_up
    assert opener.calls == 1
    opener.release.set()  # let the double exit; nothing else may start


def test_cancelled_body_read_is_acknowledged_and_reported_as_the_deadline(monkeypatch, stub):
    """A cancellable stage must acknowledge cleanup, and the error is the deadline one."""
    monkeypatch.setattr(bridge, "CLEANUP_GRACE_S", 2.0)
    release = threading.Event()
    response = BlockingBodyResponse(release)

    def handler(request, timeout, opener):
        if request.full_url.rstrip("/").endswith("/token"):
            return FakeResponse(json.dumps({"access_token": "***", "expires_in": 600}).encode())
        return response

    opener = RecordingOpener(handler)
    instance = _bridge()
    instance._upstream._cfg.timeout = 0.15
    instance._upstream._cfg._opener = opener

    started = time.monotonic()
    answer = _init(instance)
    elapsed = time.monotonic() - started

    assert response.read_started.is_set(), "the body read never started"
    assert "exceeded its deadline" in answer["error"]["message"], answer
    assert response.closed is True, "the cancelled response was not closed"
    assert instance._upstream._poisoned is False
    assert elapsed < 3.0


def test_token_mint_shares_the_caller_deadline(monkeypatch, stub):
    """The mint is inside the deadline too: blocking there is still the caller's clock."""
    monkeypatch.setattr(bridge, "CLEANUP_GRACE_S", 0.1)

    class BlockingTokenOpener(BlockingOpener):
        def open(self, request, timeout=None):
            if request.full_url.rstrip("/").endswith("/token"):
                return super().open(request, timeout)
            raise AssertionError("the request should never be attempted")

    opener = BlockingTokenOpener()
    instance = _bridge()
    instance._upstream._cfg.timeout = 0.15
    instance._upstream._cfg._opener = opener

    started = time.monotonic()
    answer = _init(instance)
    elapsed = time.monotonic() - started

    assert opener.entered.is_set()
    assert elapsed < 2.5
    assert answer["error"]["code"] == -32603
    assert "deadline" in answer["error"]["message"], answer
    opener.release.set()


def test_incomplete_event_at_eof_is_discarded(stub):
    """An ended stream is not a delimiter: the unterminated event must not become a reply."""
    stub.sse_unterminated_for.add("tools/call")
    instance = _bridge()
    _init(instance)
    response = instance.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mcp_ping"}}
    )
    assert response["error"]["code"] == -32603
    assert "ended without our reply" in response["error"]["message"]


# -- cleanup slice: disposal off the caller, one deadline, no reuse -------------


class BlockedCloseResponse(FakeResponse):
    """A response whose close() blocks -- disposal must not do this on the caller."""

    def __init__(self) -> None:
        super().__init__(b"", status=200)
        self.close_entered = threading.Event()
        self.release = threading.Event()

    def close(self) -> None:
        self.close_entered.set()
        self.release.wait(5)
        super().close()


def test_blocking_disposal_never_holds_the_caller(monkeypatch, stub):
    """A close() that waits must not spend the caller's budget or its cleanup window."""
    monkeypatch.setattr(bridge, "CLEANUP_GRACE_S", 0.2)
    response = BlockedCloseResponse()

    def handler(request, timeout, opener):
        if request.full_url.rstrip("/").endswith("/token"):
            return FakeResponse(json.dumps({"access_token": "***", "expires_in": 600}).encode())
        return response

    instance = _bridge()
    instance._upstream._cfg.timeout = 0.15
    instance._upstream._cfg._opener = RecordingOpener(handler)

    started = time.monotonic()
    answer = _init(instance)
    elapsed = time.monotonic() - started

    assert "did not acknowledge cleanup" in answer["error"]["message"], answer
    assert elapsed < 1.5, f"the caller waited {elapsed:.2f}s on a blocked close()"
    assert response.close_entered.is_set(), "disposal never started"
    assert response.closed is False, "the caller waited for close() to return"
    assert instance._upstream._poisoned is True
    follow_up = instance.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
    assert "refusing further work" in follow_up["error"]["message"], follow_up
    response.release.set()


class BlockingTokenResponse(FakeResponse):
    def __init__(self) -> None:
        super().__init__(b"", status=200)
        self.read_started = threading.Event()
        self.release = threading.Event()

    def read1(self, size: int = -1) -> bytes:
        self.read_started.set()
        self.release.wait(5)
        return b""

    def close(self) -> None:
        super().close()
        self.release.set()


def test_token_response_is_disposed_with_the_attempt(monkeypatch, stub):
    """The mint's own response is attempt-owned: cancelling it stops the mint, no token kept."""
    monkeypatch.setattr(bridge, "CLEANUP_GRACE_S", 2.0)
    response = BlockingTokenResponse()

    def handler(request, timeout, opener):
        if request.full_url.rstrip("/").endswith("/token"):
            return response
        raise AssertionError("the MCP request must never start after a cancelled mint")

    instance = _bridge()
    instance._upstream._cfg.timeout = 0.15
    instance._upstream._cfg._opener = RecordingOpener(handler)

    answer = _init(instance)

    assert response.read_started.is_set(), "the token read never started"
    assert "exceeded its deadline" in answer["error"]["message"], answer
    assert response.closed is True, "the token response was not disposed"
    assert instance._upstream._tokens._token == "", "a cancelled mint kept its token"


def test_cancelled_attempt_cannot_commit_a_token(stub):
    """Even a mint that returns in time must not store a token after cancellation."""
    attempt = bridge.Attempt()
    cfg = bridge.Config()
    tokens = bridge.TokenSource(cfg)
    instance = _bridge()
    instance._upstream._cfg._opener = RecordingOpener(
        lambda request, timeout, opener: FakeResponse(
            json.dumps({"access_token": "***", "expires_in": 600}).encode()
        )
    )
    attempt.request_cancel()

    with pytest.raises(bridge.BridgeError):
        tokens._mint(bridge._now() + 5, attempt)
    assert tokens._token == "", "a cancelled operation left a reusable token behind"
    assert instance._upstream._poisoned is False


# -- atomic publication: cancellation and the commit share one lock -------------


def test_cancel_before_publish_blocks_the_commit():
    """Cancel-first ordering: the commit must not run at all."""
    attempt = bridge.Attempt()
    written: list[str] = []
    attempt.request_cancel()

    with pytest.raises(bridge.BridgeError, match="cancelled"):
        attempt.publish(lambda: written.append("token"))
    assert written == [], "a cancelled attempt still executed its commit"


def test_publish_before_cancel_commits_once_and_then_refuses():
    """Commit-first ordering: the short commit lands, later writes are refused."""
    attempt = bridge.Attempt()
    written: list[str] = []

    attempt.publish(lambda: written.append("token"))
    assert written == ["token"]
    attempt.request_cancel()
    with pytest.raises(bridge.BridgeError, match="cancelled"):
        attempt.publish(lambda: written.append("second"))
    assert written == ["token"], "state was written after cancellation"


def test_publication_and_cancel_are_serialized():
    """A cancel cannot observe or interleave with a commit that is already running."""
    attempt = bridge.Attempt()
    state: dict = {}
    inside = threading.Event()
    release = threading.Event()
    cancelled = threading.Event()

    def commit() -> None:
        inside.set()
        release.wait(2)
        state["value"] = 1

    worker = threading.Thread(target=lambda: attempt.publish(commit))
    worker.start()
    try:
        assert inside.wait(2), "the commit never started"
        cancel_thread = threading.Thread(target=lambda: (attempt.request_cancel(), cancelled.set()))
        cancel_thread.start()
        assert not cancelled.wait(0.2), "cancel did not wait for the in-flight commit"
        release.set()
        worker.join(2)
        cancel_thread.join(2)
    finally:
        release.set()
    assert state.get("value") == 1 and attempt.cancelled


def test_mint_publication_path_is_atomic(stub):
    """The real mint path: commit-first publishes the token, cancel-first never does."""
    instance = _bridge()
    instance._upstream._cfg._opener = RecordingOpener(
        lambda request, timeout, opener: FakeResponse(
            json.dumps({"access_token": "***", "expires_in": 600}).encode()
        )
    )
    tokens = bridge.TokenSource(instance._upstream._cfg)

    live = bridge.Attempt()
    tokens._mint(bridge._now() + 5, live)
    assert tokens._token == "***", "the live commit did not publish the token"

    tokens.invalidate()
    cancelled = bridge.Attempt()
    cancelled.request_cancel()
    with pytest.raises(bridge.BridgeError):
        tokens._mint(bridge._now() + 5, cancelled)
    assert tokens._token == "", "a cancelled mint published a token"


def test_establish_publication_path_is_atomic(stub):
    """Session, protocol and ready land together, and never after a cancellation."""
    upstream = bridge.Upstream(bridge.Config(), bridge.TokenSource(bridge.Config()))

    def handler(request, timeout, opener):
        if request.full_url.rstrip("/").endswith("/token"):
            return FakeResponse(json.dumps({"access_token": "***", "expires_in": 600}).encode())
        payload = json.loads(request.data.decode())
        if payload.get("id") is None:  # notifications/initialized
            return FakeResponse(b"", status=202)
        return FakeResponse(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "scripted", "version": "0"},
                    },
                }
            ).encode()
        )

    upstream._cfg._opener = RecordingOpener(handler)

    cancelled = bridge.Attempt()
    cancelled.request_cancel()
    with pytest.raises(bridge.BridgeError):
        upstream._establish(bridge._now() + 5, attempt=cancelled)
    assert (upstream._session_id, upstream._protocol, upstream._ready) == ("", "", False)
    assert upstream.capabilities == {}

    live = bridge.Attempt()
    upstream._establish(bridge._now() + 5, attempt=live)
    assert upstream._ready is True and upstream._protocol == "2025-06-18"
    assert upstream._session_id == ""


# -- a reconnect must re-list, and announce a changed tool set ----------------
#
# The measured defect: the gateway holds ONE long-lived connection per server. When the
# container is replaced underneath it, nothing re-lists, so a tool added by the deploy is
# callable and invisible at the same time -- every session is told it does not exist until
# the gateway restarts. Core already re-registers on notifications/tools/list_changed;
# these tests pin the bridge emitting it, exactly once, and never when it should not.


def _changed_sink(instance: bridge.Bridge) -> list:
    seen: list = []
    instance._upstream.set_tools_changed_sink(lambda: seen.append("list_changed"))
    return seen


def _baseline(instance: bridge.Bridge) -> dict:
    """First handshake, then the tools/list Hermes itself performs."""
    _init(instance)
    response = instance.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert "result" in response
    return response


def _reconnect(instance: bridge.Bridge, stub: Stub) -> dict:
    """The server dropped our session (a container replace looks exactly like this)."""
    stub.dead_sessions.add(instance._upstream._session_id)
    return _call_tool(instance, 3)


def test_a_reconnect_with_an_unchanged_tool_list_announces_nothing(stub):
    """A redeploy that changes no tool must not make every agent re-register."""
    instance = _bridge()
    seen = _changed_sink(instance)
    _baseline(instance)
    response = _reconnect(instance, stub)
    assert response["result"]["content"][0]["text"] == "pong"
    assert seen == [], seen
    # And it did re-list: silence has to come from comparison, not from not looking.
    assert len(_methods(stub, "tools/list")) == 2


def test_a_reconnect_that_gained_a_tool_announces_it_exactly_once(stub):
    instance = _bridge()
    seen = _changed_sink(instance)
    _baseline(instance)
    stub.tools.append(
        {"name": "gitlab_time_report", "description": "new", "inputSchema": {"type": "object"}}
    )
    _reconnect(instance, stub)
    assert seen == ["list_changed"], seen
    # The client re-lists and now sees it -- the point of the whole change.
    after = instance.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
    names = {tool["name"] for tool in after["result"]["tools"]}
    assert "gitlab_time_report" in names, names


def test_the_new_list_is_the_baseline_so_a_second_reconnect_is_silent(stub):
    """One notification per detected change, never one per reconnect."""
    instance = _bridge()
    seen = _changed_sink(instance)
    _baseline(instance)
    stub.tools.append({"name": "new_tool", "inputSchema": {"type": "object"}})
    _reconnect(instance, stub)
    assert seen == ["list_changed"], seen
    _reconnect(instance, stub)
    assert seen == ["list_changed"], seen


def test_a_failed_tools_list_after_a_reconnect_keeps_serving_and_says_nothing(stub):
    """The connection is healthy: a failed read must not drop it or announce an empty set."""
    instance = _bridge()
    seen = _changed_sink(instance)
    _baseline(instance)
    before = instance._upstream._tools_fingerprint
    stub.tools.append({"name": "new_tool", "inputSchema": {"type": "object"}})
    stub.fail_for["tools/list"] = (500, {"error": "boom"})
    response = _reconnect(instance, stub)
    assert response["result"]["content"][0]["text"] == "pong"
    assert seen == [], seen
    assert instance._upstream._tools_fingerprint == before  # the old baseline survives


def test_the_first_handshake_never_announces_a_change(stub):
    """Core does initial discovery itself; a notice here would double it."""
    instance = _bridge()
    seen = _changed_sink(instance)
    _init(instance)
    assert seen == [], seen
    # The bridge did not crawl the catalogue behind the client's back on connect either.
    assert _methods(stub, "tools/list") == []


def test_a_reconnect_before_any_tools_list_claims_nothing(stub):
    """No baseline means no evidence: announcing would be a guess, not a comparison."""
    instance = _bridge()
    seen = _changed_sink(instance)
    _init(instance)  # no tools/list yet: Hermes has not been handed a set
    response = _reconnect(instance, stub)
    assert response["result"]["content"][0]["text"] == "pong"
    assert seen == [], seen


def test_a_truncated_re_list_announces_nothing_and_keeps_the_baseline(stub, monkeypatch):
    """A capped read compared against a full baseline is not evidence of change.

    Without this guard a catalogue larger than the page cap would emit one spurious notice and
    adopt the fragment as the new baseline, so the next real change would be measured against
    a list that was never complete.
    """
    instance = _bridge()
    seen = _changed_sink(instance)
    _baseline(instance)
    before = instance._upstream._tools_fingerprint

    # A page cap of 0 makes the read hit the cap immediately: the fetch returns no complete
    # list, which is exactly the shape of a catalogue larger than the cap.
    monkeypatch.setattr(bridge, "MAX_TOOL_PAGES", 0)
    stub.tools.append({"name": "brand_new_tool", "inputSchema": {"type": "object"}})
    _reconnect(instance, stub)

    assert seen == [], seen
    assert instance._upstream._tools_fingerprint == before
