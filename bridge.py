#!/usr/bin/env python3
"""stdio MCP bridge to the homelab MCP, authenticated as this profile's Authentik account.

Hermes runs this process as an ordinary stdio MCP server. Every JSON-RPC request is
forwarded to the homelab MCP over streamable HTTP carrying a short-lived OAuth
``client_credentials`` access token, so the server authorises the caller as the agent's
own Authentik service account instead of a shared static bearer.

Design rules:

* stdlib only -- the gateway spawns this with whatever ``python3`` it has.
* the credential arrives in the environment (``${VAR}`` interpolation from the
  profile's ``.env`` by the MCP config loader), never in argv, config or a log line.
* the credential never leaves the configured endpoints: redirects are refused, proxies
  from the environment are ignored, and a URL carrying userinfo or a fragment is rejected.
* one finite deadline per operation, carried through recovery. Every blocking read is
  re-armed against the remaining budget, so it is an absolute bound, not an inactivity
  timeout. Bodies, stdio frames and event streams are capped in bytes.
* event streams are reassembled into whole lines as bytes before decoding, so a reply
  larger than one read is still delivered.
* a session id from ``initialize`` is provisional until the server accepts
  ``notifications/initialized``; one bounded state machine owns the single recovery.
* replies must be JSON-RPC 2.0 with the exact id (same type and value) and exactly one of
  a valid result or a typed error; anything else is a protocol error, not a success.
* nothing is written to disk; a failure fails closed with a JSON-RPC error.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

__version__ = "0.4.5"

DEFAULT_CLIENT_ID = "homelab-mcp-agents"
DEFAULT_SCOPE = "mcp:observer"
DEFAULT_TIMEOUT_S = 120.0
#: Mint this many seconds before the advertised expiry.
TOKEN_SKEW_S = 60.0
#: Protocol versions this bridge speaks; a server outside this list is refused.
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
#: Upstream capabilities this bridge can carry. Advertised as empty objects: the bridge
#: has no upstream-to-client notification channel, so it never promises listChanged or
#: resource subscription.
PROXIED_CAPABILITIES = ("tools", "resources", "prompts")
#: Header the upstream may answer with, echoed on later requests.
SESSION_HEADER = "Mcp-Session-Id"
PROTOCOL_HEADER = "MCP-Protocol-Version"
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_FRAME = 4 * 1024 * 1024
READ_CHUNK = 64 * 1024
#: Grace after a cancel, for the worker to acknowledge that cleanup finished.
CLEANUP_GRACE_S = 5.0
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
OVERSIZED_FRAME = "\x00oversized"


def log(message: str) -> None:
    """Diagnostics go to stderr only; stdout is the JSON-RPC channel."""
    sys.stderr.write(f"homelab-mcp bridge: {message}\n")
    sys.stderr.flush()


class BridgeError(RuntimeError):
    """A failure that must reach the caller as a JSON-RPC error, never a crash.

    Messages are deliberately free of URLs, headers and exception text: they reach stderr
    and may be shown to the model.
    """


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: a 3xx must never move a credential to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener() -> urllib.request.OpenerDirector:
    """Credential-bearing transport: no redirects, no environment proxies.

    ``ProxyHandler({})`` states the proxy policy explicitly, so the environment's
    ``http_proxy``/``https_proxy`` cannot route a bearer token somewhere else.
    """
    return urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def _setting(name: str, default: str | None, *, required: bool = False) -> str:
    """Resolve one setting from the environment.

    The MCP config loader leaves ``${VAR}`` untouched when the variable is unset, so a
    literal placeholder means "not configured" and falls back to the default rather than
    being sent upstream verbatim.
    """
    raw = os.environ.get(name)
    if raw is None or raw.startswith("${"):
        raw = ""
    raw = raw.strip()
    if not raw:
        if default is None:
            if required:
                raise BridgeError(f"{name} is not set; configure it in the profile's .env")
            return ""
        return default
    return raw


def _require_safe_url(name: str, value: str) -> str:
    """Accept only an https endpoint (loopback http for tests) with no credential parts."""
    try:
        parts = urllib.parse.urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        raise BridgeError(f"{name} is not a valid URL") from None
    if parts.username or parts.password:
        raise BridgeError(f"{name} must not carry credentials in the URL")
    if parts.fragment:
        raise BridgeError(f"{name} must not carry a fragment")
    host = (parts.hostname or "").lower()
    scheme = (parts.scheme or "").lower()
    if scheme == "https" and host:
        return value
    if scheme == "http" and host in LOOPBACK_HOSTS:
        return value
    raise BridgeError(f"{name} must be an https URL (http is allowed only on loopback)")


def _positive_int(name: str, default: int) -> int:
    raw = _setting(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise BridgeError(f"{name} is not a number") from None
    if value < 1:
        raise BridgeError(f"{name} must be positive")
    return value


class Config:
    """Everything the bridge needs, resolved once at start-up."""

    def __init__(self) -> None:
        self.url = _require_safe_url(
            "HOMELAB_MCP_URL", _setting("HOMELAB_MCP_URL", None, required=True)
        )
        self.token_url = _require_safe_url(
            "HOMELAB_MCP_TOKEN_URL", _setting("HOMELAB_MCP_TOKEN_URL", None, required=True)
        )
        self.client_id = _setting("HOMELAB_MCP_CLIENT_ID", DEFAULT_CLIENT_ID)
        self.client_secret = _setting("HOMELAB_MCP_CLIENT_SECRET", None, required=True)
        self.scope = _setting("HOMELAB_MCP_SCOPE", DEFAULT_SCOPE)
        timeout = _setting("HOMELAB_MCP_TIMEOUT", str(DEFAULT_TIMEOUT_S))
        try:
            self.timeout = max(1.0, float(timeout))
        except ValueError:
            raise BridgeError("HOMELAB_MCP_TIMEOUT is not a number") from None
        self.max_bytes = _positive_int("HOMELAB_MCP_MAX_BYTES", DEFAULT_MAX_BYTES)
        self.max_frame = _positive_int("HOMELAB_MCP_MAX_FRAME", DEFAULT_MAX_FRAME)
        self._opener = _opener()

    def __repr__(self) -> str:  # endpoints and secret stay out of tracebacks
        return f"Config(client_id={self.client_id!r}, scope={self.scope!r})"


class Reply:
    """One HTTP exchange: status, headers and, only when asked for, the parsed message."""

    __slots__ = ("headers", "message", "status")

    def __init__(self, status: int, headers: dict, message: dict | None) -> None:
        self.status = status
        self.headers = headers
        self.message = message

    @property
    def session_id(self) -> str:
        for key, value in self.headers.items():
            if key.lower() == SESSION_HEADER.lower() and value:
                return str(value)
        return ""


def _now() -> float:
    """The bridge clock, patched by tests to prove deadline behaviour deterministically."""
    return time.monotonic()


def _deadline(cfg: Config) -> float:
    return _now() + cfg.timeout


def _remaining(deadline: float) -> float:
    left = deadline - _now()
    if left <= 0:
        raise BridgeError("upstream exchange exceeded its deadline")
    return left


def _arm(stream, deadline: float) -> None:
    """Re-arm the socket for the *remaining* budget, so the deadline is absolute.

    A timeout given at open() only bounds inactivity. Setting it to the time left before
    every read turns it into a wall-clock bound for the whole exchange.
    """
    sock = getattr(getattr(getattr(stream, "fp", None), "raw", None), "_sock", None)
    if sock is None:
        return
    try:
        sock.settimeout(max(0.05, _remaining(deadline)))
    except OSError:
        return


def _read(stream, size: int, deadline: float, attempt: Attempt | None = None) -> bytes:
    """One read, with the socket armed to the remaining budget and timeouts contained.

    ``read1`` is preferred: ``read`` waits for the full size or end of stream, which would
    block a live event stream until the server closes it.
    """
    if attempt is not None:
        attempt.checkpoint()
    _arm(stream, deadline)
    reader = getattr(stream, "read1", None) or stream.read
    try:
        return reader(size)
    except (TimeoutError, OSError) as exc:
        raise BridgeError(f"upstream exchange failed: {exc.__class__.__name__}") from None


def _read_capped(stream, deadline: float, limit: int, attempt: Attempt | None = None) -> bytes:
    """Read at most ``limit`` bytes, or fail: a body is never buffered without a bound."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = _read(stream, min(READ_CHUNK, limit - total + 1), deadline, attempt)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            raise BridgeError("upstream reply exceeded the configured size limit")
        chunks.append(chunk)


class _LineReader:
    """Whole-line reader over a byte stream, reassembling lines longer than one read."""

    def __init__(self, stream, deadline: float, limit: int, attempt: Attempt | None = None) -> None:
        self._stream = stream
        self._deadline = deadline
        self._limit = limit
        self._buffer = bytearray()
        self._consumed = 0
        self._attempt = attempt

    def read_line(self) -> bytes:
        while True:
            index = self._buffer.find(b"\n")
            if index >= 0:
                line = bytes(self._buffer[: index + 1])
                del self._buffer[: index + 1]
                return line
            chunk = _read(self._stream, READ_CHUNK, self._deadline, self._attempt)
            if not chunk:
                if self._buffer:
                    line = bytes(self._buffer)
                    self._buffer.clear()
                    return line
                return b""
            self._consumed += len(chunk)
            if self._consumed > self._limit:
                raise BridgeError("upstream reply exceeded the configured size limit")
            self._buffer.extend(chunk)


def _sse_messages(stream, deadline: float, limit: int, wanted_id, attempt: Attempt | None = None):
    """Yield JSON-RPC messages from an SSE stream, one complete event at a time.

    An event ends at its blank line. A ``data:`` field that happens to parse is not an
    event: more fields may follow, so the payload is joined and parsed once, at the
    boundary. A trailing unterminated event is discarded at end of stream.
    """
    reader = _LineReader(stream, deadline, limit, attempt)
    data: list[str] = []
    while True:
        raw = reader.read_line()
        if not raw:
            # End of stream is not the event delimiter (HTML §9.2.6): an unterminated
            # event is incomplete and is discarded, never dispatched as a reply.
            return
        text = raw.decode("utf-8", "replace").rstrip("\r\n")
        if text.startswith("data:"):
            data.append(text[5:].lstrip())
            continue
        if text:  # event:/id:/retry: and comments are not payload
            continue
        if not data:
            continue
        blob = "\n".join(data)
        data.clear()
        for message in _as_messages(blob):
            yield message
            if wanted_id is not None and _id_matches(message.get("id"), wanted_id):
                return


def _as_messages(blob: str) -> list[dict]:
    try:
        parsed = json.loads(blob)
    except (ValueError, RecursionError):
        return []
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def _content_type(headers: dict) -> str:
    for key, value in headers.items():
        if key.lower() == "content-type":
            return (value or "").lower()
    return ""


def _id_matches(got, want) -> bool:
    """Exact id: same JSON type and same value. ``True == 1`` and ``1.0 == 1`` must not pass."""
    if isinstance(got, bool) or isinstance(want, bool):
        return False
    if type(got) is not type(want):
        return False
    return got == want


def _validate_reply(message, wanted_id) -> dict:
    """The reply must be JSON-RPC 2.0, carry the exact id, and exactly one typed outcome."""
    if not isinstance(message, dict):
        raise BridgeError("protocol error: upstream reply is not a JSON object")
    if message.get("jsonrpc") != "2.0":
        raise BridgeError("protocol error: upstream reply is not JSON-RPC 2.0")
    if "id" not in message or not _id_matches(message["id"], wanted_id):
        raise BridgeError("protocol error: upstream reply does not match the request")
    has_result = "result" in message
    has_error = "error" in message
    if has_result == has_error:
        raise BridgeError("protocol error: upstream reply must carry exactly one of result/error")
    if has_error:
        error = message["error"]
        if not isinstance(error, dict):
            raise BridgeError("protocol error: upstream error is not an object")
        code = error.get("code")
        if isinstance(code, bool) or not isinstance(code, int):
            raise BridgeError("protocol error: upstream error has no numeric code")
        if not isinstance(error.get("message"), str):
            raise BridgeError("protocol error: upstream error has no message")
    return message


class Attempt:
    """One caller operation: a cancellation flag and the resources it must dispose of.

    Cancellation and disposal are deliberately separate. ``request_cancel`` only flips the
    flag and snapshots ownership -- it never closes anything, so the caller can never be
    blocked by a ``close()`` that waits for a buffered read or a transport lock.
    ``dispose`` runs on its own thread and is the only thing that closes.
    """

    def __init__(self) -> None:
        self.cancelled = False
        self._owned: list = []
        self._doomed: list = []
        self._lock = threading.Lock()

    def register(self, resource) -> None:
        """Take ownership; dispose immediately (off the caller) if cancellation already landed."""
        with self._lock:
            self._owned.append(resource)
            cancelled = self.cancelled
            if cancelled:
                self._doomed.append(resource)
        if cancelled:
            self.dispose_one(resource)

    def unregister(self, resource) -> None:
        with self._lock:
            if resource in self._owned:
                self._owned.remove(resource)

    def request_cancel(self) -> None:
        """Mark the attempt cancelled and hand its resources to disposal. Never blocks."""
        with self._lock:
            self.cancelled = True
            self._doomed.extend(self._owned)
            self._owned.clear()

    def dispose(self) -> None:
        """Close everything the attempt owns. Runs off the caller's thread."""
        with self._lock:
            doomed, self._doomed = self._doomed, []
        for resource in doomed:
            self.dispose_one(resource)

    @staticmethod
    def dispose_one(resource) -> None:
        _close_quietly(resource)

    def publish(self, commit) -> None:
        """Run a short state commit only while the attempt is still live.

        Cancellation and publication take the same lock, so a cancel can never land between
        the "is it cancelled?" test and the write that follows it. ``commit`` must stay a
        plain assignment or two -- network calls and closes stay outside the lock.
        """
        with self._lock:
            if self.cancelled:
                raise BridgeError("upstream operation was cancelled at the deadline")
            commit()

    def checkpoint(self) -> None:
        if self.cancelled:
            raise BridgeError("upstream operation was cancelled at the deadline")


def _close_quietly(resource) -> None:
    try:
        resource.close()
    except Exception:
        return


def _wait_event(event: threading.Event, timeout: float) -> bool:
    """The wait the deadline is measured with; patched by tests for determinism."""
    return event.wait(timeout)


class TokenSource:
    """Mints and caches ``client_credentials`` access tokens."""

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._token = ""
        self._expires_at = 0.0

    def invalidate(self) -> None:
        self._token = ""
        self._expires_at = 0.0

    def get(self, deadline: float | None = None, attempt: Attempt | None = None) -> str:
        if self._token and _now() < self._expires_at:
            return self._token
        return self._mint(deadline if deadline is not None else _deadline(self._cfg), attempt)

    def _mint(self, deadline: float, attempt: Attempt | None = None) -> str:
        if attempt is not None:
            attempt.checkpoint()
        form = urllib.parse.urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": self._cfg.client_id,
                "client_secret": self._cfg.client_secret,
                "scope": self._cfg.scope,
            }
        ).encode()
        request = urllib.request.Request(
            self._cfg.token_url,
            data=form,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            response = self._cfg._opener.open(
                request, timeout=min(self._cfg.timeout, _remaining(deadline))
            )
        except urllib.error.HTTPError as exc:  # includes a refused redirect
            raise BridgeError(
                f"token endpoint refused the client_credentials grant (HTTP {exc.code})"
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BridgeError(f"token endpoint unreachable: {exc.__class__.__name__}") from None
        if attempt is not None:
            attempt.register(response)  # the token response is disposed with the attempt
            attempt.checkpoint()  # cancellation may have landed while the response opened
        with response:
            if not 200 <= response.status < 300:
                raise BridgeError(f"token endpoint returned HTTP {response.status}")
            raw = _read_capped(response, deadline, self._cfg.max_bytes, attempt)
            if attempt is not None:
                attempt.unregister(response)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise BridgeError("token endpoint returned a non-JSON body") from None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token:
            raise BridgeError("token endpoint returned no access_token")
        try:
            lifetime = float(payload.get("expires_in", 600))
        except (TypeError, ValueError):
            lifetime = 600.0

        def commit() -> None:
            self._token = token
            self._expires_at = _now() + max(0.0, lifetime - TOKEN_SKEW_S)

        if attempt is not None:
            attempt.publish(commit)  # cancelled-first never reaches the assignment
        else:
            commit()
        log(f"minted access token (expires_in={int(lifetime)}s scope={self._cfg.scope!r})")
        return token


TOOLS_LIST_METHOD = "tools/list"
LIST_CHANGED_METHOD = "notifications/tools/list_changed"
#: A pathological server must not turn one reconnect into an unbounded crawl.
MAX_TOOL_PAGES = 20


def _tools_fingerprint(tools: list) -> tuple:
    """A comparable identity for a tool set: (name, inputSchema digest) per tool.

    Names alone would miss a tool that kept its name and changed its arguments - and an
    agent whose schema is stale calls the tool wrong, which looks like a server bug.
    """
    entries = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        schema = tool.get("inputSchema")
        try:
            canonical = json.dumps(schema, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError):
            canonical = repr(schema)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        entries.append((str(name), digest))
    return tuple(sorted(entries))


class Upstream:
    """Speaks JSON-RPC to the homelab MCP over streamable HTTP."""

    def __init__(
        self, cfg: Config, tokens: TokenSource, *, name: str = "hermes-homelab-bridge"
    ) -> None:
        self._cfg = cfg
        self._tokens = tokens
        self._name = name
        self._session_id = ""
        self._protocol = ""
        self._ready = False
        self._poisoned = False
        self._next = 0
        self.capabilities: dict = {}
        self.server_info: dict = {}
        # What the client (Hermes) was last told the tool set is. None until a
        # tools/list result has actually been handed upward -- a reconnect before that
        # has no baseline, and claiming a change against no baseline would be a guess.
        self._tools_fingerprint: tuple | None = None
        #: Called with no arguments when the tool set changed after a reconnect.
        self._tools_changed_sink = None

    @property
    def protocol(self) -> str:
        return self._protocol

    def _id(self) -> int:
        self._next += 1
        return self._next

    # -- transport ---------------------------------------------------------
    def _exchange(
        self,
        payload: dict,
        *,
        wanted_id,
        deadline: float,
        session: str | None = None,
        protocol: str | None = None,
        attempt: Attempt | None = None,
    ) -> Reply:
        """One bounded HTTP exchange. A body is read only when a reply is wanted.

        ``session`` and ``protocol`` let the caller send provisional handshake state
        (the id and version from ``initialize``) before either is committed, so the
        acknowledgement carries exactly what the server just negotiated.
        """
        headers = {
            "Authorization": f"Bearer {self._tokens.get(deadline, attempt)}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        effective_session = self._session_id if session is None else session
        if effective_session:
            headers[SESSION_HEADER] = effective_session
        effective_protocol = self._protocol if protocol is None else protocol
        if effective_protocol:
            headers[PROTOCOL_HEADER] = effective_protocol
        request = urllib.request.Request(
            self._cfg.url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            # The timeout handed to open() is the budget left, so name resolution,
            # connect, TLS and header parsing cannot each start from the full setting.
            response = self._cfg._opener.open(
                request, timeout=max(0.05, min(self._cfg.timeout, _remaining(deadline)))
            )
        except urllib.error.HTTPError as exc:  # any 3xx/4xx/5xx; the body is left unread
            return Reply(exc.code, dict(exc.headers or {}), None)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BridgeError(f"upstream unreachable: {exc.__class__.__name__}") from None
        except BridgeError:
            raise
        if attempt is not None:
            attempt.register(response)
        try:
            _remaining(deadline)  # opened after the budget ran out: do not use it
        except BridgeError:
            response.close()
            raise
        with response:
            status = response.status
            reply_headers = dict(response.headers or {})
            if not 200 <= status < 300 or wanted_id is None:
                _read_capped(response, deadline, self._cfg.max_bytes)  # bounded, then dropped
                return Reply(status, reply_headers, None)
            if "text/event-stream" in _content_type(reply_headers):
                for message in _sse_messages(response, deadline, self._cfg.max_bytes, wanted_id):
                    if _id_matches(message.get("id"), wanted_id):
                        return Reply(status, reply_headers, message)
                raise BridgeError("protocol error: the event stream ended without our reply")
            raw = _read_capped(response, deadline, self._cfg.max_bytes)
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            raise BridgeError("protocol error: upstream returned an empty body")
        candidates = [m for m in _as_messages(text) if _id_matches(m.get("id"), wanted_id)]
        if len(candidates) != 1:
            raise BridgeError("protocol error: upstream reply is missing or ambiguous")
        return Reply(status, reply_headers, candidates[0])

    def _call(
        self,
        method: str,
        params: dict | None,
        *,
        deadline: float,
        budget: int,
        attempt: Attempt,
    ) -> dict:
        payload: dict = {"jsonrpc": "2.0", "id": self._id(), "method": method}
        if params is not None:
            payload["params"] = params
        sent_session = self._session_id
        reply = self._exchange(payload, wanted_id=payload["id"], deadline=deadline, attempt=attempt)
        if reply.status == 401 and budget > 0:
            log("upstream answered 401 on a request; one recovery")
            self._recover(deadline, attempt)
            return self._call(method, params, deadline=deadline, budget=budget - 1, attempt=attempt)
        if reply.status == 404 and sent_session and budget > 0:
            # Streamable HTTP: 404 on a request carrying a session id means the server no
            # longer has that session (it restarted). It did not run the request, so a
            # retry under a new session is safe. The token is still good.
            log("upstream answered 404 for our session; opening a new one")
            self._establish(deadline, attempt=attempt)
            return self._call(method, params, deadline=deadline, budget=budget - 1, attempt=attempt)
        if not 200 <= reply.status < 300:
            raise BridgeError(f"upstream returned HTTP {reply.status} for {method}")
        return _validate_reply(reply.message, payload["id"])

    def _notify(
        self,
        method: str,
        params: dict | None,
        *,
        deadline: float,
        budget: int,
        session: str | None = None,
        protocol: str | None = None,
        attempt: Attempt | None = None,
    ) -> int:
        """Send a notification and return its HTTP status; it never carries a reply."""
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        reply = self._exchange(
            payload,
            wanted_id=None,
            deadline=deadline,
            session=session,
            protocol=protocol,
            attempt=attempt,
        )
        if reply.status == 401 and budget > 0 and session is None:
            log("upstream answered 401 on a notification; one recovery")
            self._recover(deadline, attempt)
            return self._notify(
                method, params, deadline=deadline, budget=budget - 1, attempt=attempt
            )
        return reply.status

    def _recover(self, deadline: float, attempt: Attempt) -> None:
        """Invalidate the token and re-establish once, inside the same deadline."""
        self._tokens.invalidate()
        self._establish(deadline, budget=0, attempt=attempt)

    # -- session -----------------------------------------------------------
    def _establish(self, deadline: float, *, budget: int = 1, attempt: Attempt) -> None:
        """Initialize, acknowledge, and commit the session -- one state machine.

        The session id returned by ``initialize`` is provisional: it is used for the
        ``notifications/initialized`` call but only stored once the server accepts it, and
        a recovery re-runs the whole sequence instead of patching a half-built session.
        """
        self._ready = False
        self._session_id = ""
        self._protocol = ""  # stale negotiation must not leak into the next handshake
        attempt_budget = budget
        while True:
            payload = {
                "jsonrpc": "2.0",
                "id": self._id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": SUPPORTED_PROTOCOLS[0],
                    "capabilities": {},
                    "clientInfo": {"name": self._name, "version": __version__},
                },
            }
            reply = self._exchange(
                payload, wanted_id=payload["id"], deadline=deadline, session="", attempt=attempt
            )
            if reply.status == 401 and attempt_budget > 0:
                self._tokens.invalidate()
                attempt_budget -= 1
                continue
            if not 200 <= reply.status < 300:
                raise BridgeError(f"upstream initialize failed with HTTP {reply.status}")
            message = _validate_reply(reply.message, payload["id"])
            if "error" in message:
                raise BridgeError("upstream refused initialize")
            result = message.get("result")
            if not isinstance(result, dict):
                raise BridgeError("protocol error: initialize result is not an object")
            version = result.get("protocolVersion")
            if not isinstance(version, str) or version not in SUPPORTED_PROTOCOLS:
                raise BridgeError(
                    "protocol error: upstream chose a version this bridge cannot speak"
                )
            capabilities = result.get("capabilities")
            if not isinstance(capabilities, dict):
                raise BridgeError("protocol error: initialize capabilities are not an object")
            provisional = reply.session_id
            status = self._notify(
                "notifications/initialized",
                {},
                deadline=deadline,
                budget=0,
                session=provisional,
                protocol=version,  # the version just negotiated, not the previous one
                attempt=attempt,
            )
            if status == 401 and attempt_budget > 0:
                self._tokens.invalidate()
                attempt_budget -= 1
                continue
            if not 200 <= status < 300:
                raise BridgeError(f"upstream rejected the initialized notification (HTTP {status})")
            info = result.get("serverInfo")

            published_caps = {key: {} for key in capabilities if key in PROXIED_CAPABILITIES}
            published_info = info if isinstance(info, dict) else {}

            def commit(
                protocol: str = version,
                caps: dict = published_caps,
                server: dict = published_info,
                session: str = provisional,
            ) -> None:
                self._protocol = protocol
                self.capabilities = caps
                self.server_info = server
                self._session_id = session
                self._ready = True

            if attempt is not None:
                attempt.publish(commit)  # session, protocol and ready land together or not at all
            else:
                commit()
            # A reconnect that SUCCEEDS is the moment the server's tool set may have
            # moved under us (a container replace is exactly that). Runs after the commit so
            # the re-list travels on the session this handshake just established.
            self._after_reestablish(deadline, attempt)
            return

    def set_tools_changed_sink(self, sink) -> None:
        """Register the upward emitter for notifications/tools/list_changed.

        The session cannot know what stdio looks like; ``serve()`` owns stdout and wires
        this in. Tests set a list-appending callable instead.
        """
        self._tools_changed_sink = sink

    def note_tools_served(self, result: dict) -> None:
        """Remember the tool set the client was just handed.

        Recorded from the response that actually crossed the wire, not from what the
        server holds: the whole point is to compare later against what Hermes believes.
        A paginated page is skipped - it is a fragment, and adopting it as the baseline
        would report a change on the next page.
        """
        if not isinstance(result, dict) or result.get("nextCursor"):
            return
        tools = result.get("tools")
        if isinstance(tools, list):
            self._tools_fingerprint = _tools_fingerprint(tools)

    def _fetch_tools(self, deadline: float, attempt: Attempt) -> tuple[list, bool]:
        """Read the whole tool list from upstream, following cursors within a cap.

        Returns ``(tools, complete)``: ``complete`` is False when the page cap was hit, so the
        caller can refuse to treat a fragment as the tool set (a partial read would emit one
        spurious notice and adopt the fragment as the new baseline).
        """
        tools: list = []
        cursor = None
        for _page in range(MAX_TOOL_PAGES):
            params = {"cursor": cursor} if cursor else {}
            envelope = self._call(
                TOOLS_LIST_METHOD, params, deadline=deadline, budget=0, attempt=attempt
            )
            if "error" in envelope:
                raise BridgeError("upstream refused tools/list after the reconnect")
            result = envelope.get("result")
            if not isinstance(result, dict):
                raise BridgeError("protocol error: tools/list result is not an object")
            page = result.get("tools")
            if not isinstance(page, list):
                raise BridgeError("protocol error: tools/list tools is not a list")
            tools.extend(item for item in page if isinstance(item, dict))
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                return tools, True
        log(f"reconnect: tools/list exceeded {MAX_TOOL_PAGES} pages; keeping the old list")
        return tools, False

    def _after_reestablish(self, deadline: float, attempt: Attempt) -> None:
        """Re-list after a SUCCESSFUL re-handshake and tell the client when the set moved.

        The defect this closes: one long-lived connection survives a container replace,
        so a tool added by a deploy stays invisible to every session until the gateway is
        restarted -- the server is right, the policy is right, a direct call works, and
        the agent is told the tool does not exist. Core already re-registers on
        ``notifications/tools/list_changed``; nobody was sending it.

        Failure is not fatal by design: the connection is healthy and the previous list is
        still what the client holds, so a failed read changes nothing and says nothing.
        """
        # No baseline means no evidence. This is also what keeps the FIRST handshake
        # silent: it establishes before Hermes has been handed any list, and core does its
        # own initial discovery, so a notice there would be a second one for that session.
        if self._tools_fingerprint is None:
            log("reconnect: no tool list was ever handed to the client; not claiming a change")
            return
        try:
            tools, complete = self._fetch_tools(deadline, attempt)
        except Exception as exc:  # never lose the connection over a re-list
            log(f"reconnect: tools/list failed ({exc.__class__.__name__}); keeping the old list")
            return
        if not complete:
            # A capped read is not evidence of a change: say nothing and keep the baseline.
            log("reconnect: tool list was incomplete; not claiming a change")
            return
        fingerprint = _tools_fingerprint(tools)
        if fingerprint == self._tools_fingerprint:
            log(f"reconnect: tool list unchanged ({len(tools)} tools)")
            return
        before = {name for name, _digest in self._tools_fingerprint}
        after = {name for name, _digest in fingerprint}
        added, removed = sorted(after - before), sorted(before - after)
        self._tools_fingerprint = fingerprint  # adopt first: one notification per change
        log(
            f"reconnect: tool list changed (added={added[:8]} removed={removed[:8]} "
            f"before={len(before)} after={len(after)}); notifying the client"
        )
        self._emit_tools_changed()

    def _emit_tools_changed(self) -> None:
        sink = self._tools_changed_sink
        if sink is None:
            log("reconnect: no sink wired; the client will not be told about the new list")
            return
        try:
            sink()
        except Exception as exc:  # a failed notice must not kill the session
            log(f"reconnect: tools/list_changed could not be delivered ({exc.__class__.__name__})")

    def _poison(self) -> None:
        """Refuse further upstream work and leave no half-built state behind."""
        self._poisoned = True
        self._ready = False
        self._session_id = ""
        self._protocol = ""
        self._tokens.invalidate()

    def _run_bounded(self, fn):
        """Run one whole caller operation under a deadline the caller enforces itself.

        ``fn(attempt, deadline)`` runs on a worker. The caller waits at most the configured
        timeout; on expiry it asks the attempt to cancel -- which only flips a flag and hands
        the resources to a disposal thread, never closing them inline -- and then waits a
        single bounded cleanup deadline for **both** disposal and worker completion. Anything
        less than both means the resources may still be in use: the upstream is poisoned and
        no later operation may reuse it.
        """
        if self._poisoned:
            raise BridgeError(
                "a previous upstream operation could not be cancelled; refusing further work"
            )
        deadline = _deadline(self._cfg)
        attempt = Attempt()
        outcome: dict = {}
        done = threading.Event()

        def work() -> None:
            try:
                outcome["value"] = fn(attempt, deadline)
            except BaseException as exc:  # handed back to the caller
                outcome["error"] = exc
            finally:
                done.set()

        worker = threading.Thread(target=work, name="homelab-bridge-operation", daemon=True)
        worker.start()
        if _wait_event(done, self._cfg.timeout):
            if "error" in outcome:
                raise outcome["error"]
            return outcome["value"]

        # Deadline expired: disposal moves off this thread, or a blocked close would hold the
        # caller past the very budget it is enforcing.
        attempt.request_cancel()
        disposed = threading.Event()

        def dispose() -> None:
            try:
                attempt.dispose()
            finally:
                disposed.set()

        threading.Thread(target=dispose, name="homelab-bridge-dispose", daemon=True).start()
        cleanup_deadline = time.monotonic() + CLEANUP_GRACE_S  # one deadline for cleanup
        _wait_event(disposed, max(0.0, cleanup_deadline - time.monotonic()))
        if disposed.is_set():
            _wait_event(done, max(0.0, cleanup_deadline - time.monotonic()))
        if not (disposed.is_set() and done.is_set()):
            self._poison()
            raise BridgeError(
                "upstream operation exceeded its deadline and did not acknowledge cleanup"
            )
        raise BridgeError("upstream operation exceeded its deadline")

    def _establish_op(self, attempt: Attempt, deadline: float) -> None:
        self._establish(deadline, attempt=attempt)

    def ensure(self) -> None:
        if not self._ready:
            self._run_bounded(self._establish_op)

    def rpc(self, method: str, params: dict | None) -> dict:
        def operation(attempt: Attempt, deadline: float) -> dict:
            if not self._ready:
                self._establish(deadline, attempt=attempt)
            return self._call(method, params, deadline=deadline, budget=1, attempt=attempt)

        return self._run_bounded(operation)

    def relay_notification(self, method: str, params: dict | None) -> None:
        """Best-effort relay, reply-free on stdio and unable to widen a budget.

        ``notifications/initialized`` is the bridge's own handshake step, already sent by
        ``_establish``; relaying the client's copy would duplicate it upstream.
        """
        if method == "notifications/initialized":
            return

        def operation(attempt: Attempt, deadline: float) -> None:
            if not self._ready:
                self._establish(deadline, attempt=attempt)
            status = self._notify(method, params, deadline=deadline, budget=1, attempt=attempt)
            if not 200 <= status < 300:
                log(f"notification {method} rejected (HTTP {status})")

        try:
            self._run_bounded(operation)
        except BridgeError as exc:
            log(f"notification {method} not delivered: {exc}")
        except Exception as exc:
            log(f"notification {method} failed: {exc.__class__.__name__}")


class Bridge:
    """The stdio side: one JSON-RPC message in, at most one JSON-RPC message out."""

    def __init__(self, upstream: Upstream) -> None:
        self._upstream = upstream

    def handle(self, message) -> dict | None:
        if not isinstance(message, dict):
            return _error(None, -32600, "invalid request: not an object")
        if message.get("jsonrpc") != "2.0":
            return _error(_id_or_none(message), -32600, "invalid request: not JSON-RPC 2.0")
        has_id = "id" in message
        message_id = message.get("id")
        method = message.get("method")
        params_present = "params" in message
        params = message.get("params")
        if has_id and (
            message_id is None
            or isinstance(message_id, bool)
            or not isinstance(message_id, (str, int))
        ):
            # An explicit null id is invalid for a request; only error responses carry one.
            return _error(None, -32600, "invalid request: id must be a string or a number")
        if not has_id:
            if not isinstance(method, str) or not method:
                return _error(None, -32600, "invalid request: notification without a method")
            if params_present and not isinstance(params, dict):
                log(f"notification {method} dropped: params must be an object")
                return None
            self._upstream.relay_notification(method, params if params_present else None)
            return None
        if not isinstance(method, str) or not method:
            return _error(message_id, -32600, "invalid request: missing method")
        if params_present and not isinstance(params, dict):
            return _error(message_id, -32602, "invalid params: expected an object")
        try:
            if method == "initialize":
                return _result(message_id, self._initialize(params if params_present else {}))
            if method == "ping":
                return _result(message_id, {})
            envelope = self._upstream.rpc(method, params if params_present else None)
            if "error" in envelope:
                error = envelope["error"]
                return _error(message_id, error["code"], error["message"])
            if method == "tools/list":
                # This is the set Hermes now believes in; a later reconnect compares
                # against it, so it is recorded from the response, not from the server.
                self._upstream.note_tools_served(envelope.get("result"))
            return _result(message_id, envelope["result"])
        except BridgeError as exc:
            return _error(message_id, -32603, str(exc))
        except Exception as exc:  # a bridge must answer, never abort the stream
            log(f"unexpected failure on {method}: {exc.__class__.__name__}")
            return _error(message_id, -32603, f"bridge failure: {exc.__class__.__name__}")

    def _initialize(self, params: dict) -> dict:
        """Answer with the version the upstream negotiated, and only capabilities we carry.

        The bridge is a pipe: it forwards messages in the upstream's protocol version, so
        echoing a different version to the client would advertise a contract it cannot
        keep. A client that cannot accept the upstream's version gets a normal mismatch.
        """
        self._upstream.ensure()
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested != self._upstream.protocol:
            log(f"client proposed protocol {requested!r}; serving the upstream version")
        return {
            "protocolVersion": self._upstream.protocol,
            "capabilities": dict(self._upstream.capabilities),
            "serverInfo": {
                "name": "homelab-mcp-bridge",
                "version": __version__,
                "upstream": self._upstream.server_info.get("name", "homelab-mcp"),
            },
        }


def _id_or_none(message: dict):
    value = message.get("id")
    return value if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def _result(message_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error(message_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


#: One writer at a time: the tools/list_changed notice is emitted from the worker thread
#: that re-established the session, while the main thread may be writing a response.
_WRITE_LOCK = threading.Lock()


def _write(stdout, payload: dict) -> None:
    line = json.dumps(payload, separators=(",", ":")) + "\n"
    with _WRITE_LOCK:
        stdout.write(line)
        stdout.flush()


class _FrameSource:
    """Byte-oriented stdio frame source.

    The limit is enforced on encoded bytes, so a multi-byte character cannot slip a frame
    past a cap that counts characters. Real pipes hand us ``sys.stdin.buffer``; a text
    stream (tests, StringIO) is read through the same buffer so accounting is identical.
    """

    def __init__(self, stream) -> None:
        self._binary = getattr(stream, "buffer", None)
        self._text = stream if self._binary is None else None
        self._buffer = bytearray()

    def _fill(self) -> bool:
        if self._binary is not None:
            # read1: read() on a pipe blocks until the full size, which would stall a
            # gateway that writes one line and waits for the answer.
            reader = getattr(self._binary, "read1", None) or self._binary.read
            chunk = reader(READ_CHUNK)
        else:
            piece = (
                self._text.read1(READ_CHUNK)
                if hasattr(self._text, "read1")
                else self._text.read(READ_CHUNK)
            )
            chunk = piece.encode("utf-8") if piece else b""
        if not chunk:
            return False
        self._buffer.extend(chunk)
        return True

    def readline(self, limit: int) -> bytes:
        while True:
            index = self._buffer.find(b"\n")
            if index >= 0:
                line = bytes(self._buffer[: index + 1])
                del self._buffer[: index + 1]
                return line
            if len(self._buffer) > limit:
                line = bytes(self._buffer[: limit + 1])
                del self._buffer[: limit + 1]
                return line
            if not self._fill():
                line = bytes(self._buffer)
                self._buffer.clear()
                return line

    def drain_line(self, limit: int) -> None:
        """Discard the rest of an oversized frame so the stream stays aligned."""
        while True:
            line = self.readline(limit)
            if not line or line.endswith(b"\n"):
                return


def _read_frame(source: _FrameSource, limit: int) -> bytes | None:
    """Read one bounded frame. ``None`` at EOF; an oversized frame is drained and flagged."""
    line = source.readline(limit)
    if not line:
        return None
    content = line[:-1] if line.endswith(b"\n") else line
    if len(content) > limit:
        if not line.endswith(b"\n"):
            source.drain_line(limit)  # a partial frame: skip its tail, keep the next frame
        return OVERSIZED_FRAME.encode()
    return line


def serve(stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    cfg = Config()
    log(f"starting bridge {__version__} as {cfg.client_id!r}")  # endpoints stay out of logs
    upstream = Upstream(cfg, TokenSource(cfg))
    # The notification has to travel UP the stdio channel, and only serve() owns it.
    upstream.set_tools_changed_sink(
        lambda: _write(stdout, {"jsonrpc": "2.0", "method": LIST_CHANGED_METHOD})
    )
    bridge = Bridge(upstream)
    frames = _FrameSource(stdin)
    while True:
        raw = _read_frame(frames, cfg.max_frame)
        if raw is None:
            return 0
        if raw == OVERSIZED_FRAME.encode():
            _write(stdout, _error(None, -32700, "parse error: message exceeds the size limit"))
            continue
        try:
            line = raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            _write(stdout, _error(None, -32700, "parse error: frame is not valid UTF-8"))
            continue
        if not line:
            continue
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            _write(stdout, _error(None, -32700, "parse error"))
            continue
        response = bridge.handle(message)
        if response is not None:
            _write(stdout, response)


def main() -> int:
    try:
        return serve()
    except BridgeError as exc:
        log(f"fatal: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
