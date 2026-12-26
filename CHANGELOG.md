# Changelog

## 0.4.5 - 2026-12-26

* Bumped the version to 0.4.5 in `plugin.yaml`, `plugin.json`, `pyproject.toml`, `bridge.py`, and the README badge.
* README: replaced the stale Hermes v0.19.0 install wording with verified Hermes Agent v1.1.1 instructions: `--ref "$RELEASE_SHA"` pins the install to one immutable 40-character commit SHA, `--yes-deps` keeps installs non-interactive, and `file://` URLs work for local git checkouts. Documented `hermes plugins show homelab-mcp` and that the `hermes plugins doctor` registration error for this manifest-only portable plugin (no `__init__.py`) is expected.

## 0.4.4 - 2026-12-26

* Added `plugin.yaml`: Hermes v0.19.0 discovers only YAML manifests, so the plugin was previously invisible to `hermes plugins enable`. `plugin.json` is kept for package metadata and the two stay version-synced.
* Fixed the README install commands: the `--ref` flag does not exist in Hermes v0.19.0. Documented the verified install and enable commands, `--allow-tool-override` for non-interactive enable, and local-path install for version pinning.

## 0.4.3 - 2026-12-26

* Normalized the public GitHub repository name to `Purple-Girafa/hermes-tools`, updated the README title, install URL, `NOTICE`, and package/plugin metadata URLs.

## 0.4.2 - 2026-12-26

* Replace paraphrased `LICENSE` text with the verbatim OSI Apache License 2.0 text.

## 0.4.1

* Added the Purple Girafa logo (`assets/logo.png`), `NOTICE` file, and standardized README header, badges, and license footer.

## 0.4.0

* The public GitHub repository is named `Purple-Girafa/hermes-plugin-tools-mcp`. The install URL, `homepage` and `repository` point there.
* Breaking configuration change: removed hardcoded default endpoint URLs from `bridge.py`.
  `HOMELAB_MCP_URL` and `HOMELAB_MCP_TOKEN_URL` are now required environment variables and
  fail closed with a `BridgeError` naming the missing variable when unset or unexpanded.
* Relicensed under Apache-2.0.
* Added property-based tests (hypothesis) covering endpoint validation, setting
  resolution, reply id matching, event-stream parsing, tool-set fingerprinting, the stdio
  envelope and frame framing.
* Added docs/configuration.md: the full setting reference, validation rules and a
  troubleshooting table.

## 0.3.6

Fix: a tool added to the MCP server while the gateway was up stayed invisible to every
agent until the gateway restarted. The gateway holds one long-lived connection per MCP
server, so when the server's tool set changed underneath it (a container replace) nothing
re-listed, and the session kept serving the snapshot it took at connect time. A direct MCP
client saw the new tools; every session said they did not exist.

The bridge now re-lists after a reconnect and, if the set of tool names (or their
inputSchema fingerprints) differs from the last list it handed Hermes, emits
`notifications/tools/list_changed` upward so core's existing re-registration path runs.

Deliberate limits: one notice per detected change (never one per reconnect), nothing
emitted on the first handshake (core does initial discovery itself), and a failed re-list
keeps the previous list and never propagates - a refresh must not cost the caller the
connection.

## 0.3.5

Fix: after an upstream MCP server restart every call failed with `HTTP 404` until the
bridge process was restarted. A 404 on a request that carried a session id now opens a new
session and retries once. The token is kept. A 404 without a session id, or a second 404,
is still reported.

Docs: documented required `.env` settings for service accounts (`HOMELAB_MCP_URL`,
`HOMELAB_MCP_SCOPE` including `profile`, and `HOMELAB_MCP_CLIENT_SECRET` as base64 of
`account:app-password`).

## 0.3.4

Cancellation and state-publication review findings closed:

* publication is serialized with cancellation: `Attempt.publish(commit)` takes the same
  lock `request_cancel()` takes, so a cancel can no longer land between the "still live?"
  test and the assignment it guards. Both the minted token and the session/protocol/ready
  set are published through it, and each commit is a plain assignment or two: the network,
  the body reads and every `close()` stay outside the lock.
* the accepted disposal design is unchanged: disposal still runs off the caller, one
  cleanup deadline still requires both disposal and worker completion, and an incomplete
  cleanup still poisons the upstream.

Version note: `bridge.py`, `plugin.json`, `pyproject.toml` and this file agree.

## 0.3.3

Disposal and lifecycle review findings closed:

* disposal no longer runs on the caller: `request_cancel()` only flips the flag and hands
  ownership to a disposal thread, so a `close()` that waits for a buffered read or a
  transport lock can never extend the caller's wait;
* one cleanup deadline starts at cancellation and must see **both** disposal and worker
  completion before the upstream may be reused; anything less poisons it, invalidates the
  token and clears the session, and every later operation is refused rather than piling on;
* the token endpoint's response is owned by the attempt like any other, so a cancelled mint
  disposes it too, and a cancelled operation can no longer commit a token or a session;
* the event-stream docstring now says what the code does: an unterminated trailing event is
  discarded at end of stream.

Version note: `bridge.py`, `plugin.json`, `pyproject.toml` and this file agree.

## 0.3.2

Caller-side deadline and SSE boundary review findings closed:

* caller-side deadline: the whole operation (token mint, request, acknowledgement and the
  one recovery) runs on a worker while the caller waits only its configured budget. On
  expiry the attempt is cancelled by closing the resource it holds, then a bounded grace
  waits for the worker to acknowledge cleanup. A stage that cannot be cancelled (a connect
  that never returns) poisons the upstream instead of letting a second operation pile onto
  it, so there is no orphan work and the caller never waits on the opener.
* incomplete events at end of stream are discarded: an ended stream is not the event
  delimiter, so nothing is dispatched without its blank line.

Version note: `bridge.py`, `plugin.json`, `pyproject.toml` and this file agree.

## 0.3.1

Deadline, handshake, and SSE parsing review findings closed:

* deadline across the whole exchange: the timeout handed to the opener is the budget
  left, a reply that arrives after the budget is closed and refused, and a recovery cannot
  start another connection once the budget is gone. The supporting fixtures implement the
  real `open(request, timeout=...)` interface behind a fake clock and assert the stage ran,
  the reply was closed, and the failure is the deadline one;
* handshake acknowledgement: the negotiated protocol version travels with the provisional
  session id, and both are committed together only after the server accepts
  `notifications/initialized`, so the first post-initialize request is not stamped with a
  stale or absent version;
* SSE event boundary: an event is parsed once, at its blank line; a `data:` field that
  happens to parse is no longer treated as a complete reply.

Version note: `bridge.py`, `plugin.json`, `pyproject.toml` and this file agree.

## 0.3.0

Protocol and framing hardening review findings closed:

* absolute deadline: one deadline per operation, carried through the handshake and its
  recovery; the socket is re-armed against the remaining budget before every read, so a
  stalled exchange cannot outlive the configured timeout;
* atomic session establishment: the id returned by `initialize` is provisional, is used
  for `notifications/initialized`, and is committed only once the server accepts it; one
  state machine owns the single recovery, so a replacement session cannot be overwritten;
* event streams: lines are reassembled as bytes until the newline before decoding, so a
  reply longer than one read chunk (or one very long `data:` line) is still delivered;
* capabilities: only the names the bridge carries are advertised, as empty objects: no
  `listChanged`/subscribe flags, because there is no upstream-to-client notification path;
* strict input: an explicit null id, non-object params (request or notification) and an
  invalid notification are rejected or dropped, never forwarded; parser depth errors are
  contained at the frame boundary;
* exact replies: the id must match in type as well as value, and an upstream error must
  carry a numeric code and a string message;
* packaging: both size limits are wired through `mcp.json`, the frame cap is enforced on
  encoded bytes, and every version surface reports 0.3.0.

## 0.2.0

Release hardening review findings closed:

* credential confinement: redirects refused and environment proxies disabled on both
  credential-bearing endpoints, `https`-only (loopback `http` for tests), no URL userinfo or
  fragment, and error text no longer echoes the endpoint;
* bounded exchanges: one deadline per request, byte caps for bodies, frames and SSE, and
  SSE read incrementally to the matching reply instead of to EOF;
* one recovery budget: the handshake no longer re-enters itself from a notification 401,
  every status is validated, and the session is ready only after the initialized
  notification is accepted;
* strict reply validation: JSON-RPC 2.0, exact id, exactly one of result/error, no
  fallback to another id and no defaulting a missing result;
* diagnostics: endpoint URLs and token material never reach stderr; the rehearsal stub now
  logs only whether an Authorization header was present;
* negotiated contract: the served protocol version is the upstream's, and only the
  capabilities the bridge can carry are advertised;
* strict stdio envelope: invalid requests and non-object params are rejected instead of
  being forwarded or dropped.

Test suite grown from 22 to 48 hermetic cases covering each item above.

## 0.1.0

* First version: stdio MCP bridge that authenticates as the profile's Authentik service
  account with the `client_credentials` grant (provider `homelab-mcp-agents`) and proxies
  the MCP server. Stdlib only, no core changes, no static bearer, no token on disk.
