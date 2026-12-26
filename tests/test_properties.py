"""Property-based tests for the bridge's pure logic (hypothesis).

The contract tests in test_bridge.py drive the bridge through a stub origin. This file
checks the invariants directly: setting resolution, endpoint URL rules, reply id matching,
event-stream parsing, tool-set fingerprinting, the stdio envelope, frame framing and the
attempt lifecycle. Everything is offline and deterministic per example.
"""

from __future__ import annotations

import io
import json

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

import bridge

SETTING = "HOMELAB_PROPERTY_SETTING"

#: Text that survives JSON encoding and utf-8 without control characters or surrogates.
safe_text = st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc")), min_size=1)

#: JSON scalars that can stand in for a request id.
id_scalar = st.one_of(
    st.integers(),
    st.floats(allow_nan=False),
    st.booleans(),
    st.none(),
    safe_text,
)

#: Any JSON value, built recursively (hypothesis core has no json strategy).
json_values = st.recursive(
    id_scalar | st.floats(allow_nan=False, allow_infinity=False),
    lambda children: st.lists(children) | st.dictionaries(safe_text, children),
    max_leaves=5,
)


#: The monkeypatch fixture is function-scoped and hypothesis does not reset it
#: between inputs. Every test below sets each setting it reads before reading it,
#: so reuse across inputs is safe.
env_tests = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])


# -- _setting ---------------------------------------------------------------


@given(tail=safe_text)
@env_tests
def test_unexpanded_placeholder_counts_as_unset(monkeypatch, tail):
    monkeypatch.setenv(SETTING, "${" + tail + "}")
    assert bridge._setting(SETTING, "fallback") == "fallback"
    with pytest.raises(bridge.BridgeError):
        bridge._setting(SETTING, None, required=True)


@given(value=safe_text)
@env_tests
def test_setting_strips_and_falls_back_on_blank(monkeypatch, value):
    assume(not value.startswith("${"))
    monkeypatch.setenv(SETTING, value)
    if value.strip():
        assert bridge._setting(SETTING, "fallback") == value.strip()
    else:
        assert bridge._setting(SETTING, "fallback") == "fallback"


#: Whitespace-only strings, including the empty string.
blank_text = st.text(alphabet=" \t\n\r", max_size=4)


@given(value=blank_text)
@env_tests
def test_required_setting_failure_names_the_variable(monkeypatch, value):
    monkeypatch.setenv(SETTING, value)
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._setting(SETTING, None, required=True)
    assert SETTING in str(excinfo.value)


# -- _require_safe_url ------------------------------------------------------

host_label = st.from_regex(r"[a-z0-9]([a-z0-9-]{0,10}[a-z0-9])?", fullmatch=True)
url_path = st.sampled_from(["", "/", "/mcp", "/a/b/c"])


@given(host=host_label, path=url_path)
def test_https_endpoint_is_accepted_unchanged(host, path):
    url = f"https://{host}{path}"
    assert bridge._require_safe_url("HOMELAB_MCP_URL", url) == url
    upper = f"https://{host.upper()}{path}"
    assert bridge._require_safe_url("HOMELAB_MCP_URL", upper) == upper


@given(host=host_label, path=url_path)
def test_http_non_loopback_is_refused(host, path):
    assume(host not in bridge.LOOPBACK_HOSTS)
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._require_safe_url("HOMELAB_MCP_URL", f"http://{host}{path}")
    assert "https" in str(excinfo.value)


@given(host=st.sampled_from(["127.0.0.1", "localhost"]))
def test_http_loopback_is_allowed(host):
    url = f"http://{host}/mcp"
    assert bridge._require_safe_url("HOMELAB_MCP_URL", url) == url


@given(host=host_label)
def test_userinfo_is_refused(host):
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._require_safe_url("HOMELAB_MCP_TOKEN_URL", f"https://u:p@{host}/")
    assert "credentials" in str(excinfo.value)


@given(host=host_label, path=url_path)
def test_fragment_is_refused(host, path):
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._require_safe_url("HOMELAB_MCP_URL", f"https://{host}{path}#frag")
    assert "fragment" in str(excinfo.value)


# -- _positive_int ----------------------------------------------------------


@given(value=st.integers(min_value=1, max_value=10**12))
@env_tests
def test_positive_int_accepts_positive_values(monkeypatch, value):
    monkeypatch.setenv(SETTING, str(value))
    assert bridge._positive_int(SETTING, 7) == value


@given(value=st.integers(max_value=0))
@env_tests
def test_positive_int_refuses_non_positive(monkeypatch, value):
    monkeypatch.setenv(SETTING, str(value))
    with pytest.raises(bridge.BridgeError) as excinfo:
        bridge._positive_int(SETTING, 7)
    assert "positive" in str(excinfo.value)


@pytest.mark.parametrize("raw", ["abc", "1.5", "0x10", "12 34", "--3", "1e3"])
def test_positive_int_refuses_non_numeric(monkeypatch, raw):
    monkeypatch.setenv(SETTING, raw)
    with pytest.raises(bridge.BridgeError):
        bridge._positive_int(SETTING, 7)


# -- Config -----------------------------------------------------------------


def _valid_env(monkeypatch) -> None:
    monkeypatch.setenv("HOMELAB_MCP_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("HOMELAB_MCP_TOKEN_URL", "http://127.0.0.1:9/token")
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_SECRET", "the-secret-value")


word_text = st.text(alphabet="abcdefghij", min_size=1, max_size=10)


@given(client_id=word_text, scope=word_text)
@env_tests
def test_config_repr_hides_endpoints_and_secret(monkeypatch, client_id, scope):
    _valid_env(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_CLIENT_ID", client_id)
    monkeypatch.setenv("HOMELAB_MCP_SCOPE", scope)
    cfg = bridge.Config()
    assert cfg.client_id == client_id
    assert cfg.scope == scope
    shown = repr(cfg)
    assert "the-secret-value" not in shown
    assert "127.0.0.1" not in shown


@given(timeout=st.floats(min_value=-1000.0, max_value=1e9, allow_nan=False))
@env_tests
def test_timeout_is_floored_at_one_second(monkeypatch, timeout):
    _valid_env(monkeypatch)
    monkeypatch.setenv("HOMELAB_MCP_TIMEOUT", repr(timeout))
    assert bridge.Config().timeout == max(1.0, timeout)


def test_missing_secret_is_fatal(monkeypatch):
    monkeypatch.setenv("HOMELAB_MCP_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("HOMELAB_MCP_TOKEN_URL", "http://127.0.0.1:9/token")
    with pytest.raises(bridge.BridgeError):
        bridge.Config()


# -- _id_matches and _validate_reply ----------------------------------------


@given(got=id_scalar, want=id_scalar)
def test_id_matches_is_type_exact(got, want):
    expected = type(got) is type(want) and not isinstance(got, bool) and got == want
    assert bridge._id_matches(got, want) is expected


def _valid_reply(message_id, result):
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


@given(message_id=st.one_of(st.integers(min_value=1), safe_text), result=json_values)
def test_validate_reply_accepts_a_well_formed_reply(message_id, result):
    message = _valid_reply(message_id, result)
    assert bridge._validate_reply(message, message_id) is message


@given(message_id=st.integers(min_value=1), result=json_values)
def test_validate_reply_rejects_shape_breaks(message_id, result):
    base = _valid_reply(message_id, result)
    cases = {
        "foreign_id": {**base, "id": message_id + 1},
        "no_jsonrpc": {k: v for k, v in base.items() if k != "jsonrpc"},
        "bad_jsonrpc": {**base, "jsonrpc": "1.0"},
        "no_outcome": {k: v for k, v in base.items() if k != "result"},
        "both_outcomes": {
            **base,
            "error": {"code": -32000, "message": "unexpected"},
        },
        "not_an_object": [base],
        "error_not_object": {
            "jsonrpc": "2.0",
            "id": message_id,
            "error": "oops",
        },
        "error_bool_code": {
            "jsonrpc": "2.0",
            "id": message_id,
            "error": {"code": True, "message": "m"},
        },
        "error_str_code": {
            "jsonrpc": "2.0",
            "id": message_id,
            "error": {"code": "-32000", "message": "m"},
        },
        "error_no_message": {
            "jsonrpc": "2.0",
            "id": message_id,
            "error": {"code": -32000},
        },
        "error_message_not_string": {
            "jsonrpc": "2.0",
            "id": message_id,
            "error": {"code": -32000, "message": 5},
        },
    }
    for _case, broken in cases.items():
        with pytest.raises(bridge.BridgeError):
            bridge._validate_reply(broken, message_id)
        # The well-formed reply still validates after every rejection attempt.
    assert bridge._validate_reply(base, message_id) is base


@given(
    message_id=st.integers(min_value=1),
    code=st.integers(),
    message=safe_text,
)
def test_validate_reply_accepts_typed_errors(message_id, code, message):
    reply = {
        "jsonrpc": "2.0",
        "id": message_id,
        "error": {"code": code, "message": message},
    }
    assert bridge._validate_reply(reply, message_id) is reply


# -- _as_messages -----------------------------------------------------------


@given(payload=st.dictionaries(safe_text, st.integers(), min_size=1))
def test_as_messages_wraps_an_object(payload):
    assert bridge._as_messages(json.dumps(payload)) == [payload]


@given(items=st.lists(st.dictionaries(safe_text, st.integers()), max_size=5))
def test_as_messages_keeps_only_objects_from_a_list(items):
    mixed = [*items, 1, None, "s", [items]]
    assert bridge._as_messages(json.dumps(mixed)) == items


@given(blob=safe_text)
def test_as_messages_refuses_garbage(blob):
    assume(not blob.lstrip().startswith(("{", "[")))
    assert bridge._as_messages(blob) == []


# -- _sse_messages ----------------------------------------------------------

sse_limit = 10**6


class ByteStream:
    """A byte stream with read1, the interface _read expects."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    def read1(self, size: int) -> bytes:
        out, self._data = self._data[:size], self._data[size:]
        return out


def _sse_event(doc: str, *, extras: bytes = b"") -> bytes:
    return extras + f"data: {doc}\n\n".encode()


def _reply_docs(count: int) -> list[str]:
    return [json.dumps({"jsonrpc": "2.0", "id": i, "result": {"n": i}}) for i in range(count)]


@given(count=st.integers(min_value=1, max_value=6))
def test_sse_delivers_complete_events_in_order(count):
    docs = _reply_docs(count)
    stream = ByteStream(b"".join(_sse_event(doc) for doc in docs))
    out = list(bridge._sse_messages(stream, float("inf"), sse_limit, count - 1))
    expected = [json.loads(doc) for doc in docs]
    assert out == expected


@given(count=st.integers(min_value=2, max_value=6))
def test_sse_stops_at_the_wanted_reply(count):
    docs = _reply_docs(count)
    stream = ByteStream(b"".join(_sse_event(doc) for doc in docs))
    out = list(bridge._sse_messages(stream, float("inf"), sse_limit, 0))
    assert out == [json.loads(docs[0])]


@given(count=st.integers(min_value=1, max_value=5))
def test_sse_discards_an_unterminated_trailing_event(count):
    docs = _reply_docs(count)
    tail = f"data: {json.dumps({'jsonrpc': '2.0', 'id': 99, 'result': {}})}\n"
    stream = ByteStream(b"".join(_sse_event(doc) for doc in docs) + tail.encode())
    out = list(bridge._sse_messages(stream, float("inf"), sse_limit, count - 1))
    assert len(out) == count


@given(
    count=st.integers(min_value=1, max_value=4),
    split_at=st.integers(min_value=0),
)
def test_sse_joins_multiline_data_at_the_blank_line(count, split_at):
    docs = _reply_docs(count)
    events = []
    for doc in docs:
        # Split right after a ':' or ',' so the inserted newline lands between
        # JSON tokens; the second data field is lstripped by the parser.
        cuts = [i for i in range(1, len(doc)) if doc[i - 1] in ":,"]
        assume(cuts)
        cut = cuts[split_at % len(cuts)]
        events.append(f"data: {doc[:cut]}\ndata: {doc[cut:]}\n\n".encode())
    stream = ByteStream(b"".join(events))
    out = list(bridge._sse_messages(stream, float("inf"), sse_limit, count - 1))
    assert out == [json.loads(doc) for doc in docs]


@given(count=st.integers(min_value=1, max_value=4))
def test_sse_ignores_comments_and_other_fields(count):
    docs = _reply_docs(count)
    extras = b": keep-alive\nid: 9\nevent: message\nretry: 100\n"
    stream = ByteStream(b"".join(_sse_event(doc, extras=extras) for doc in docs))
    out = list(bridge._sse_messages(stream, float("inf"), sse_limit, count - 1))
    assert out == [json.loads(doc) for doc in docs]


@given(count=st.integers(min_value=1, max_value=4))
def test_sse_skips_unparseable_events_without_losing_later_ones(count):
    docs = _reply_docs(count)
    junk = b"data: not json at all\n\n"
    stream = ByteStream(junk + b"".join(_sse_event(doc) for doc in docs))
    out = list(bridge._sse_messages(stream, float("inf"), sse_limit, count - 1))
    assert out == [json.loads(doc) for doc in docs]


@given(
    names=st.lists(safe_text, min_size=1, max_size=5, unique=True),
)
def test_sse_delivers_a_json_array_of_replies(names):
    docs = [json.dumps([{"jsonrpc": "2.0", "id": name, "result": {}} for name in names])]
    stream = ByteStream(b"".join(_sse_event(doc) for doc in docs))
    out = list(bridge._sse_messages(stream, float("inf"), sse_limit, names[-1]))
    assert [item["id"] for item in out] == names


# -- _tools_fingerprint ------------------------------------------------------

tool = st.fixed_dictionaries(
    {
        "name": st.text(alphabet="abcdefgh", min_size=1, max_size=6),
        "inputSchema": json_values,
    }
)


@given(tools=st.lists(tool, max_size=6))
def test_fingerprint_ignores_order(tools):
    assert bridge._tools_fingerprint(tools) == bridge._tools_fingerprint(tools[::-1])


@given(tools=st.lists(tool, max_size=6))
def test_fingerprint_skips_non_objects(tools):
    mixed = [1, "x", None, [], *tools]
    assert bridge._tools_fingerprint(mixed) == bridge._tools_fingerprint(tools)


@given(name=st.text(alphabet="abcdefgh", min_size=1, max_size=6))
def test_fingerprint_notices_a_changed_schema(name):
    before = [{"name": name, "inputSchema": {"type": "object"}}]
    after = [{"name": name, "inputSchema": {"type": "array"}}]
    assert bridge._tools_fingerprint(before) != bridge._tools_fingerprint(after)


# -- Bridge.handle: the stdio envelope --------------------------------------


class FakeUpstream:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.notes: list[tuple] = []
        self.reply: dict = {"result": {}}
        self.raises: Exception | None = None

    def rpc(self, method, params):
        self.calls.append((method, params))
        if self.raises is not None:
            raise self.raises
        return self.reply

    def relay_notification(self, method, params):
        self.notes.append((method, params))


def _bridge(upstream) -> bridge.Bridge:
    return bridge.Bridge(upstream)


non_object_message = st.one_of(
    st.lists(st.integers()),
    st.integers(),
    st.text(),
    st.none(),
    st.booleans(),
)


@given(message=non_object_message)
def test_handle_refuses_a_non_object(message):
    fake_upstream = FakeUpstream()
    out = _bridge(fake_upstream).handle(message)
    assert out["error"]["code"] == -32600
    assert out["id"] is None
    assert fake_upstream.calls == []


@given(message_id=st.one_of(st.integers(), safe_text))
def test_handle_requires_jsonrpc_2(message_id):
    fake_upstream = FakeUpstream()
    for version in (None, "1.0", 2.0):
        message = {"id": message_id, "method": "tools/call"}
        if version is not None:
            message["jsonrpc"] = version
        out = _bridge(fake_upstream).handle(message)
        assert out["error"]["code"] == -32600


bad_request_id = st.one_of(
    st.none(),
    st.booleans(),
    st.floats(allow_nan=False),
    st.lists(st.integers()),
    st.dictionaries(st.text(), st.integers()),
)  # str and int ids are valid; everything else here is refused


@given(message_id=bad_request_id)
def test_handle_refuses_a_bad_request_id(message_id):
    fake_upstream = FakeUpstream()
    out = _bridge(fake_upstream).handle(
        {"jsonrpc": "2.0", "id": message_id, "method": "tools/call"}
    )
    assert out["error"]["code"] == -32600
    assert "id" in out["error"]["message"]


request_method = st.one_of(
    st.sampled_from(["tools/call", "resources/list", "prompts/get"]),
    st.text(alphabet="abc-", min_size=3),
)
params_object = st.dictionaries(safe_text, st.integers(), max_size=4)


@given(method=request_method, params=params_object)
def test_handle_forwards_a_valid_request(method, params):
    fake_upstream = FakeUpstream()
    fake_upstream.reply = {"result": {"echo": True}}
    out = _bridge(fake_upstream).handle(
        {"jsonrpc": "2.0", "id": 7, "method": method, "params": params}
    )
    assert out == {"jsonrpc": "2.0", "id": 7, "result": {"echo": True}}
    assert fake_upstream.calls == [(method, params)]


@given(method=request_method)
def test_handle_forwards_a_request_without_params(method):
    fake_upstream = FakeUpstream()
    out = _bridge(fake_upstream).handle({"jsonrpc": "2.0", "id": "x", "method": method})
    assert out["id"] == "x"
    assert "result" in out
    assert fake_upstream.calls == [(method, None)]


@given(method=request_method, params=st.one_of(st.lists(st.integers()), st.text(), st.none()))
def test_handle_refuses_non_object_params_on_a_request(method, params):
    fake_upstream = FakeUpstream()
    out = _bridge(fake_upstream).handle(
        {"jsonrpc": "2.0", "id": 3, "method": method, "params": params}
    )
    assert out["error"]["code"] == -32602
    assert fake_upstream.calls == []


@given(method=request_method, params=params_object)
def test_handle_relays_a_valid_notification(method, params):
    fake_upstream = FakeUpstream()
    out = _bridge(fake_upstream).handle({"jsonrpc": "2.0", "method": method, "params": params})
    assert out is None
    assert fake_upstream.notes == [(method, params)]


@given(method=request_method)
def test_handle_relays_a_notification_without_params(method):
    fake_upstream = FakeUpstream()
    assert _bridge(fake_upstream).handle({"jsonrpc": "2.0", "method": method}) is None
    assert fake_upstream.notes == [(method, None)]


@given(
    method=st.one_of(
        st.none(),
        st.integers(),
        st.booleans(),
        st.lists(st.integers()),
        st.just(""),
    )
)
def test_handle_refuses_a_notification_without_a_method(method):
    fake_upstream = FakeUpstream()
    message = {"jsonrpc": "2.0"}
    if method is not None:
        message["method"] = method
    out = _bridge(fake_upstream).handle(message)
    assert out is not None
    assert out["error"]["code"] == -32600
    assert fake_upstream.notes == []


@given(params=st.one_of(st.lists(st.integers()), st.text(), st.none(), st.booleans()))
def test_handle_drops_a_notification_with_bad_params(params):
    fake_upstream = FakeUpstream()
    out = _bridge(fake_upstream).handle(
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": params}
    )
    assert out is None
    assert fake_upstream.notes == []


@given(code=st.integers(), message=safe_text)
def test_handle_surfaces_an_upstream_error(code, message):
    fake_upstream = FakeUpstream()
    fake_upstream.reply = {"error": {"code": code, "message": message}}
    out = _bridge(fake_upstream).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
    assert out["error"] == {"code": code, "message": message}
    assert out["id"] == 1


@given(method=request_method)
def test_handle_turns_a_bridge_error_into_an_error_reply(method):
    fake_upstream = FakeUpstream()
    fake_upstream.raises = bridge.BridgeError("upstream refused")
    out = _bridge(fake_upstream).handle({"jsonrpc": "2.0", "id": 9, "method": method})
    assert out["error"]["code"] == -32603
    assert out["error"]["message"] == "upstream refused"


# -- frame framing -----------------------------------------------------------


class BinStream:
    """A stdio-like stream exposing the attribute _FrameSource reads."""

    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)


frame_payload = st.fixed_dictionaries(
    {
        "m": st.text(alphabet="abc", min_size=1, max_size=8),
        "n": st.integers(min_value=0, max_value=999),
    }
)


@given(frames=st.lists(frame_payload, min_size=1, max_size=8))
def test_frames_are_read_back_verbatim(frames):
    data = b"".join(json.dumps(frame).encode() + b"\n" for frame in frames)
    source = bridge._FrameSource(BinStream(data))
    for frame in frames:
        raw = bridge._read_frame(source, 10**6)
        assert raw == json.dumps(frame).encode() + b"\n"
    assert bridge._read_frame(source, 10**6) is None


@given(frame=frame_payload, limit=st.integers(min_value=64, max_value=4096))
def test_frame_limit_counts_bytes_not_characters(frame, limit):
    payload = {"s": "\u00e9\u4e2d\U0001f600", "m": frame["m"]}
    raw = json.dumps(payload, ensure_ascii=False).encode()
    if len(raw) <= limit:
        source = bridge._FrameSource(BinStream(raw + b"\n"))
        assert bridge._read_frame(source, limit) == raw + b"\n"
    else:
        source = bridge._FrameSource(BinStream(raw + b"\n"))
        assert bridge._read_frame(source, limit) == bridge.OVERSIZED_FRAME.encode()


@given(
    first=frame_payload,
    last=frame_payload,
    limit=st.integers(min_value=32, max_value=512),
)
def test_an_oversized_frame_keeps_the_stream_aligned(first, last, limit):
    data = (
        json.dumps(first).encode()
        + b"\n"
        + b"z" * (limit + 5)
        + b"\n"
        + json.dumps(last).encode()
        + b"\n"
    )
    source = bridge._FrameSource(BinStream(data))
    assert bridge._read_frame(source, limit) == json.dumps(first).encode() + b"\n"
    assert bridge._read_frame(source, limit) == bridge.OVERSIZED_FRAME.encode()
    assert bridge._read_frame(source, limit) == json.dumps(last).encode() + b"\n"
    assert bridge._read_frame(source, limit) is None


# -- Attempt lifecycle -------------------------------------------------------


class CountingResource:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def test_publish_runs_the_commit_once_while_live():
    attempt = bridge.Attempt()
    commits: list[int] = []
    attempt.publish(lambda: commits.append(1))
    assert commits == [1]


def test_publish_is_refused_after_cancellation():
    attempt = bridge.Attempt()
    attempt.request_cancel()
    with pytest.raises(bridge.BridgeError):
        attempt.publish(lambda: None)
    with pytest.raises(bridge.BridgeError):
        attempt.checkpoint()


@given(count=st.integers(min_value=1, max_value=5))
def test_cancellation_hands_owned_resources_to_disposal(count):
    attempt = bridge.Attempt()
    resources = [CountingResource() for _ in range(count)]
    for resource in resources:
        attempt.register(resource)
    attempt.request_cancel()
    attempt.dispose()
    assert all(resource.closed == 1 for resource in resources)


@given(count=st.integers(min_value=1, max_value=5))
def test_register_after_cancellation_disposes_immediately(count):
    attempt = bridge.Attempt()
    attempt.request_cancel()
    resources = [CountingResource() for _ in range(count)]
    for resource in resources:
        attempt.register(resource)
    assert all(resource.closed == 1 for resource in resources)


def test_unregister_prevents_disposal():
    attempt = bridge.Attempt()
    resource = CountingResource()
    attempt.register(resource)
    attempt.unregister(resource)
    attempt.request_cancel()
    attempt.dispose()
    assert resource.closed == 0


# -- headers and deadlines ---------------------------------------------------


def _shuffle_case(flags: list[bool]) -> str:
    return "".join(
        c.upper() if flag else c.lower() for c, flag in zip("Mcp-Session-Id", flags, strict=True)
    )


#: "Mcp-Session-Id" is 14 characters; one case flag per character.
session_key = st.builds(_shuffle_case, st.lists(st.booleans(), min_size=14, max_size=14))


@given(key=session_key, value=safe_text)
def test_session_header_is_matched_case_insensitively(key, value):
    reply = bridge.Reply(200, {key: value}, None)
    assert reply.session_id == value
    assert bridge.Reply(200, {key: ""}, None).session_id == ""


@given(key=session_key)
def test_absent_session_header_is_empty(key):
    assert bridge.Reply(200, {"X-Other": "S1"}, None).session_id == ""


def test_content_type_lookup_is_case_insensitive():
    assert bridge._content_type({"Content-Type": "Text/Event-Stream"}) == "text/event-stream"
    assert bridge._content_type({}) == ""


def test_remaining_budget_is_absolute():
    assert 0 < bridge._remaining(bridge._now() + 5) <= 5
    with pytest.raises(bridge.BridgeError):
        bridge._remaining(bridge._now() - 1)
