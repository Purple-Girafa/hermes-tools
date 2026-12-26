# Configuration reference

Everything the bridge reads, how each value is validated, and what the failure messages
mean. The short version lives in the README; this page is the detail.

## How settings are resolved

Every setting comes from the environment. The bridge treats a value as unset when the
variable is missing, empty, whitespace-only, or still an unexpanded `${...}` placeholder
(the MCP config loader leaves `${VAR}` untouched when the variable is not defined, so a
literal placeholder means "not configured" rather than a value to send upstream).
Non-empty values are stripped of surrounding whitespace before use.

A required setting that resolves to unset is a hard start-up failure. The bridge exits
with code 2 and a stderr line naming the setting; the endpoint URLs and the secret never
appear in that message.

## The settings

| Variable | Required | Default | Notes |
|---|---|---|---|
| `HOMELAB_MCP_URL` | yes | - | The streamable HTTP MCP endpoint. |
| `HOMELAB_MCP_TOKEN_URL` | yes | - | The OAuth token endpoint that accepts `client_credentials`. |
| `HOMELAB_MCP_CLIENT_SECRET` | yes | - | Sent verbatim as the `client_secret` form field. With Authentik the convention is `base64("<account>:<app password>")`; the encoding itself is a provider convention, the bridge sends the string as-is. |
| `HOMELAB_MCP_CLIENT_ID` | no | `homelab-mcp-agents` | The OAuth client the service account belongs to. |
| `HOMELAB_MCP_SCOPE` | no | `mcp:observer` | Space-separated scopes requested at mint time. Include `profile` when the server validates a `groups` claim. |
| `HOMELAB_MCP_TIMEOUT` | no | `120` | Per-operation budget in seconds, parsed as a float and floored at 1. A non-numeric value is a start-up failure. |
| `HOMELAB_MCP_MAX_BYTES` | no | `2097152` (2 MiB) | Cap for one upstream reply body and for the token response. Must be a positive integer. |
| `HOMELAB_MCP_MAX_FRAME` | no | `4194304` (4 MiB) | Cap for one stdio frame, counted in encoded bytes. Must be a positive integer. |

`mcp.json` passes all eight through as `${VAR}` placeholders, so the values come from the
profile's `.env` at load time and nothing is hardcoded in the plugin.

## Endpoint URL rules

Both endpoint URLs are checked at start-up:

* the URL must parse (a malformed port is refused);
* it must not carry credentials (`user:password@`) or a fragment;
* the scheme must be `https`. `http` is accepted only for the loopback hosts
  `127.0.0.1`, `::1` and `localhost`, which exist so the test suite can run against a
  stub origin.

There are no built-in endpoint defaults: an installation that forgets either URL fails at
start-up instead of dialing somewhere unexpected.

## Token minting

At the first need (lazily, not at start-up) the bridge POSTs a form to
`HOMELAB_MCP_TOKEN_URL` with `grant_type=client_credentials`, the client id, the client
secret and the scope, asking for JSON back. Then:

* the access token is cached in memory and reused until 60 seconds before the advertised
  expiry; a missing or unparseable `expires_in` is treated as 600 seconds;
* the token is re-minted on expiry and once on an HTTP 401 from the MCP endpoint;
* the response body is capped at `HOMELAB_MCP_MAX_BYTES`;
* the token never reaches disk, argv or logs. The start-up log line carries the client id
  and scope only.

The mint request goes through the same confined transport as the MCP requests: redirects
are refused and environment proxies are ignored, so neither the client secret nor the
minted token can be routed to another origin.

## Protocol negotiation

The bridge proposes the newest protocol version it supports and serves whatever the server
negotiates, provided it is one of:

* `2025-06-18`
* `2025-03-26`
* `2024-11-05`

A version outside that list is a protocol error, not a silent downgrade. The bridge
advertises only the capabilities it can carry (`tools`, `resources`, `prompts`) as empty
objects: there is no upstream-to-client notification channel, so it never promises
`listChanged` or subscriptions. (One exception: after a successful session re-establishment
the bridge emits `notifications/tools/list_changed` upward when the tool set changed.)

If the server answers `initialize` with an `Mcp-Session-Id` header, the bridge echoes it on
later requests and re-establishes once on `HTTP 404` for a stale session. Without the
header the bridge operates statelessly.

## Deadlines and poisoning

`HOMELAB_MCP_TIMEOUT` is an absolute per-operation budget: it covers the token mint, the
request, the acknowledgement and the single recovery together. The socket is re-armed
against the remaining budget before every read, so a stalled exchange cannot outlive it.

When a budget expires, the operation is cancelled, disposal moves to its own thread, and
one bounded cleanup grace (5 seconds) must see both disposal and worker completion before
the upstream may be reused. Anything less poisons the upstream: the token is dropped, the
session cleared, and every later operation is refused with
"a previous upstream operation could not be cancelled; refusing further work". The fix is
to restart the MCP server entry (for example `hermes -p <profile> plugins disable` then
`enable`, or restart the session).

## Troubleshooting

Start-up failures (the process exits with code 2, the message goes to stderr):

| Message | Meaning |
|---|---|
| `HOMELAB_MCP_URL is not set; configure it in the profile's .env` | The variable is missing, empty, or still an unexpanded `${...}` placeholder. Same shape for `HOMELAB_MCP_TOKEN_URL` and `HOMELAB_MCP_CLIENT_SECRET`. |
| `... is not a valid URL` | Malformed URL (for example a bad port). |
| `... must not carry credentials in the URL` | The URL embeds `user:password@`. |
| `... must not carry a fragment` | The URL carries a `#fragment`. |
| `... must be an https URL (http is allowed only on loopback)` | Wrong scheme, or `http` to a non-loopback host. |
| `HOMELAB_MCP_TIMEOUT is not a number` | The timeout is not a float. |
| `HOMELAB_MCP_MAX_BYTES is not a number` / `... must be positive` | The size cap is not a positive integer. Same shape for `HOMELAB_MCP_MAX_FRAME`. |

Runtime failures arrive as JSON-RPC errors on the stdio channel (code `-32603` for bridge
failures, `-32700` for framing):

| Message | Meaning |
|---|---|
| `token endpoint refused the client_credentials grant (HTTP <code>)` | The provider rejected the client id, secret or scope. Check `HOMELAB_MCP_CLIENT_ID`, `HOMELAB_MCP_CLIENT_SECRET` and that the client allows `client_credentials`. |
| `token endpoint unreachable: <error class>` | DNS, TLS or network problem reaching `HOMELAB_MCP_TOKEN_URL`. |
| `token endpoint returned a non-JSON body` / `... no access_token` | The token URL is probably wrong (a web page answered instead of the OAuth provider). |
| `upstream initialize failed with HTTP 401` | The MCP endpoint rejected the token: wrong endpoint, wrong scope, or the account lacks the tier group that grants the scope. |
| `upstream refused initialize` | The server answered with a JSON-RPC error to `initialize`. |
| `protocol error: upstream chose a version this bridge cannot speak` | The server negotiated a protocol version outside the supported list. |
| `upstream returned HTTP <code> for <method>` | The MCP endpoint failed the call after the one recovery budget was spent. |
| `upstream exchange exceeded its deadline` / `upstream operation exceeded its deadline` | The operation used its whole `HOMELAB_MCP_TIMEOUT` budget. Raise the timeout or investigate the server. |
| `upstream operation exceeded its deadline and did not acknowledge cleanup` | Cancellation could not complete in the cleanup grace; the upstream is now poisoned (see above). |
| `upstream reply exceeded the configured size limit` | A reply body was larger than `HOMELAB_MCP_MAX_BYTES`. Raise it if the server legitimately sends more. |
| `parse error: message exceeds the size limit` (code `-32700`) | An inbound stdio frame was larger than `HOMELAB_MCP_MAX_FRAME`. Raise it, or find the client sending oversized messages. |
| `protocol error: the event stream ended without our reply` | A `text/event-stream` reply closed before the event carrying the request id. |
| `protocol error: upstream reply does not match the request` | The reply carried a foreign id, or both/neither of `result`/`error`. |

General notes:

* Remove any static `homelab` entry under `mcp_servers` in the profile's `config.yaml`:
  the plugin registers its own server named `homelab`.
* The bridge writes nothing to disk. If a stale token or session is suspected, restarting
  the process clears everything.
* Everything is logged to stderr with a `homelab-mcp bridge:` prefix. Endpoint URLs, the
  client secret and tokens never appear in those lines.

## Tests

The suite is hermetic and doubles as executable documentation of these rules: a stub token
endpoint and a stub MCP origin run on loopback, and `tests/test_properties.py` checks the
validation, parsing and framing logic with hypothesis.

```bash
python -m pytest -q
```
