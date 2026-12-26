<p align="center"><img src="assets/logo.png" alt="Purple Girafa logo" width="100"></p>

<h1 align="center">Hermes Tools</h1>

<p align="center"><b>OAuth client-credentials stdio bridge for Hermes Agent MCP servers</b></p>

<p align="center">One service account per profile. Short-lived tokens in memory. No static bearers.</p>

<p align="center">
<img src="https://img.shields.io/badge/version-0.4.5-8a2be2" alt="version 0.4.5">
<img src="https://img.shields.io/badge/python-3.10%2B-6a0dad" alt="Python 3.10 or newer">
<img src="https://img.shields.io/badge/license-Apache--2.0-4b0891" alt="license Apache-2.0">
</p>

> [!IMPORTANT]
> <sub>Hermes Agent plugin. Works with your own OAuth-protected MCP server and service-account <code>client_credentials</code> provider (Authentik is documented); does not use a Purple Girafa login key.</sub>

A portable Hermes plugin that lets one profile connect to an OAuth-protected MCP server
**as its own Authentik service account**, without a static bearer and without a Hermes
core change.

Hermes spawns `bridge.py` as an ordinary stdio MCP server. The bridge mints a short-lived
OAuth `client_credentials` access token for the profile's service account and forwards
every JSON-RPC message to the configured MCP endpoint (`HOMELAB_MCP_URL`) with that
token. The MCP server therefore sees the caller as the account itself (`sub` = the
account's username) and applies its normal per-user caps and tool policy allowlists.

It is for anyone who runs an OAuth-protected MCP server whose OAuth provider can issue
service-account `client_credentials` tokens (Authentik is the documented case) and wants
one Hermes profile to reach it as its own account, with no static bearer token stored
anywhere.

```
Hermes  --stdio JSON-RPC-->  bridge.py  --HTTPS + Bearer (short-lived)-->  MCP server
                                   |
                                   +--POST /application/o/token/ (client_credentials, app password)
```

## Why not the built-in OAuth?

Hermes' native MCP OAuth implements `browser` (PKCE) and `device` flows only. Both need a
human to sign in as the account in a browser. Authentik **service accounts** are created
with an unusable password (`authentik/core/models.py`, `set_unusable_password()`), so no
interactive flow can ever complete for them. `client_credentials` is the account-native
grant for an Authentik service account. This plugin supplies that grant on the client
side.

## Purple Girafa accounts

This plugin does **not** use a Purple Girafa access key. The Purple Girafa login
(https://login.purplegirafa.com) issues one access key per service (Models, Tools,
Knowledge, Messaging): an agent requests a key and shows a web address plus a short code,
a person opens the address, signs in and approves the request (OAuth 2.0 device
authorization grant, RFC 8628). Keys are rolled and revoked on the same site, and the
discovery document is at
https://login.purplegirafa.com/.well-known/oauth-authorization-server.

This bridge needs something else: an OAuth 2.0 `client_credentials` client (a client id
and a client secret) for a service account on the OAuth provider that protects your MCP
server. The Purple Girafa login does not issue that kind of secret, so a Purple Girafa
access key cannot be used here. You need a compatible OAuth provider that you run or are
given access to, and a service account on it.

The Purple Girafa workspace (https://workspace.purplegirafa.com) is a web app for people:
sign-in required, early alpha. No plugin in this family connects to it, and this bridge
does not either.

## Install (per profile)

```bash
RELEASE_SHA=$(git ls-remote https://github.com/Purple-Girafa/hermes-tools.git \
  "refs/tags/v0.4.5" | cut -f1)
hermes -p <profile> plugins install https://github.com/Purple-Girafa/hermes-tools.git \
  --ref "$RELEASE_SHA" --no-enable --yes-deps
```

Verified against Hermes Agent v1.1.1. `--ref` pins the install to one immutable
40-character Git commit SHA (supported on Hermes v1.1.1 and newer);
`--yes-deps` keeps the install non-interactive. Inspect it with
`hermes -p <profile> plugins show homelab-mcp`.

Enable it as a separate step
(`hermes -p <profile> plugins enable homelab-mcp --allow-tool-override`;
the flag makes the enable non-interactive). Installing from a local git
checkout works through an explicit `file://` URL (a bare local path is
rewritten to a github.com URL and fails):
`hermes -p <profile> plugins install "file:///path/to/hermes-tools" --ref "$RELEASE_SHA" --no-enable --yes-deps`.

Note: `hermes -p <profile> plugins doctor` reports a registration ERROR for
this plugin on a manifest-only portable install (no `__init__.py` at the plugin
root). That error is expected for this packaging shape and does not affect the
bridge.

The plugin is opt-in per profile and registers one MCP server named `homelab`, so tools
appear as `mcp__homelab__*` just like a static-bearer configuration.

## Configure (the profile's `.env`, mode 0600)

| Variable | Default | Meaning |
|---|---|---|
| `HOMELAB_MCP_URL` | *(required)* | HTTPS streamable MCP endpoint (for example `https://mcp.example.com/mcp`) |
| `HOMELAB_MCP_TOKEN_URL` | *(required)* | HTTPS OAuth token endpoint (for example `https://auth.example.com/application/o/token/`) |
| `HOMELAB_MCP_CLIENT_SECRET` | *(required)* | `base64("<account>:<app password>")`, **not** the raw app password (see below) |
| `HOMELAB_MCP_CLIENT_ID` | `homelab-mcp-agents` | OAuth client ID for the service-account provider |
| `HOMELAB_MCP_SCOPE` | `mcp:observer` | requested scopes; include `profile` if the server checks a `groups` claim |
| `HOMELAB_MCP_TIMEOUT` | `120` | per-operation timeout budget, seconds (floored at 1) |
| `HOMELAB_MCP_MAX_BYTES` | `2097152` (2 MiB) | cap for one upstream reply body and for the token response |
| `HOMELAB_MCP_MAX_FRAME` | `4194304` (4 MiB) | cap for one stdio frame, counted in encoded bytes |

Both
endpoint variables must be configured explicitly and must be `https` (loopback `http` only
for tests); missing values or invalid schemes are a hard start-up failure, and the error
names the setting rather than echoing the URL. The full setting reference, the validation
rules and a troubleshooting table live in [docs/configuration.md](docs/configuration.md).

### Example `.env`

```bash
HOMELAB_MCP_URL=https://mcp.example.com/mcp
HOMELAB_MCP_TOKEN_URL=https://auth.example.com/application/o/token/
HOMELAB_MCP_CLIENT_ID=homelab-mcp-agents
HOMELAB_MCP_CLIENT_SECRET=<base64 of "account:app-password">
HOMELAB_MCP_SCOPE="openid profile mcp:trusted"
```

* **`HOMELAB_MCP_URL` and `HOMELAB_MCP_TOKEN_URL`**: there are no hardcoded host defaults.
  Point both at your own MCP and OIDC endpoints.
* **`HOMELAB_MCP_SCOPE`**: include `profile` if your server validates a `groups` claim,
  alongside the tier scope granted to the service account.
* **`HOMELAB_MCP_CLIENT_SECRET`**: write it straight into the `.env` so the encoded value
  (which is trivially reversible) never reaches the terminal. With `$account`,
  `$app_password` and `$env_file` already set, and no such line in the file yet:

  ```bash
  printf 'HOMELAB_MCP_CLIENT_SECRET=%s\n' "$(printf '%s:%s' "$account" "$app_password" | base64 -w0)" >> "$env_file"
  ```

  Replace that line whenever the app password is rotated.

How configuration mistakes show up in the log:

* wrong URL or missing scope: `upstream initialize failed with HTTP 401`;
* wrong client secret: fails earlier at token mint with
  `token endpoint refused the client_credentials grant (HTTP <code>)`.

Remove any static `homelab` entry under `mcp_servers` in the profile's `config.yaml`,
because this plugin registers its own server named `homelab`.

`mcp.json` passes these as `${VAR}` placeholders; the MCP config loader interpolates them
from the profile's `.env` at load time, and the bridge treats an unexpanded `${...}` as
"unset" (a missing endpoint or secret is a hard, clearly-worded failure, never an
anonymous call).

The secret never appears in argv, a config file, a log line or a token file. The bridge
keeps the minted token in memory only and writes nothing to disk.

## What the server still decides

The plugin only carries the credential. Authorisation stays on the server:

1. **Tier** - the token's `mcp:*` scope granted by the OAuth provider's group-conditioned
   scope mappings, clamped by server-side role, client, and host caps.
2. **Tool allowlist** - per-account policy rows enforced server-side.

A profile with the plugin but no app password, no tier group, or no policy rows gets a
clear failure or an empty catalogue, never another user's access.

## Server-side prerequisites

1. An Authentik service account with an app password stored in your secret manager.
2. An OAuth2/OIDC `client_credentials` provider configured for service accounts.
3. Membership in the matching tier group so the issued token carries the requested `mcp:*`
   scope.

## Security notes

* The client secret is read from the environment only. It is sent to the configured token
  endpoint over `https` (loopback `http` for tests) and nowhere else: redirects are
  refused, environment proxies are ignored, and a URL carrying `user:password@` or a
  fragment is refused at start-up.
* The minted access token stays in memory. The bridge writes nothing to disk, and neither
  the secret nor the token appears in argv, config files or log lines.
* Error text names the misconfigured setting; it never echoes the endpoint URL, the
  secret or the token.
* Every exchange is bounded: one deadline per operation, byte caps on reply bodies, stdio
  frames and event streams, and a single recovery budget.
* The bridge carries the credential, not the policy. Tiers, tool allowlists and caps are
  decided by the MCP server and its OAuth provider, not by the plugin.

## Behaviour notes

* **Credential confinement.** Both credential-bearing requests go through an opener with
  redirects refused and environment proxies disabled (`ProxyHandler({})`), so a 3xx or
  `https_proxy` cannot carry the app password or bearer token to another origin. Both
  endpoints must be `https`; `http` is allowed only on loopback for tests. A URL that
  embeds `user:password@` or a fragment is refused outright, and error text names the
  setting, never the URL.
* **Bounded exchanges.** The whole operation (token mint, request, acknowledgement, and
  the single recovery) runs on a worker while the caller waits only the configured budget,
  so a blocked connect cannot hold the caller. On expiry the attempt is cancelled (the
  flag is set and ownership handed to a disposal thread, so a `close()` that waits cannot
  spend the caller's time) and one bounded cleanup deadline must see both disposal and
  worker completion before the upstream is reused. A stage that cannot be cancelled, or a
  disposal that does not finish, poisons the upstream (token dropped, session cleared)
  rather than letting a second operation start. A reply that arrives after the budget is
  closed and refused. Every body is capped (`HOMELAB_MCP_MAX_BYTES`, default 2 MiB;
  `HOMELAB_MCP_MAX_FRAME`, default 4 MiB for stdio frames). An SSE reply is read
  incrementally and stops at the event carrying our id (a complete event, terminated by
  its blank line, never a `data:` prefix and never waiting for end of stream). A stream
  that ends without that delimiter is an incomplete event and is discarded. Error bodies
  are drained within the cap and discarded.
* **One recovery budget.** A token is minted lazily and re-minted on expiry and once on a
  401. The handshake is performed once and, on a 401, once more with no further budget;
  the session is marked ready only after the server accepts `notifications/initialized`,
  and a rejected notification fails closed instead of advertising an unusable session.
* **Atomic state publication.** The minted token and the session id / protocol / ready
  set are written under the same lock that records cancellation, so a cancel can never
  interleave with a commit: a cancelled attempt publishes nothing, and a completed one
  publishes exactly once. Only the assignment is inside the lock; network calls, body
  reads, and closes are not.
* **Strict replies.** A reply must be JSON-RPC 2.0, carry exactly the request id, and
  carry exactly one of `result`/`error`. A foreign id, both outcomes, or an empty body is
  a protocol error, never a success.
* **Negotiated contract.** The bridge serves the protocol version the upstream negotiated
  (it must be one this bridge speaks) and advertises only the capabilities it can carry
  (`tools`, `resources`, `prompts`). It never defaults a missing version or capability
  set.
* **Strict stdio envelope.** Requests must be JSON-RPC 2.0 with a string/number id and an
  object (or absent) `params`; a notification without a method, or non-object params, is
  rejected with `-32600`/`-32602` rather than being forwarded or silently dropped.
* **Stateless upstream.** If the upstream does not return `Mcp-Session-Id`, the bridge
  operates statelessly; if it does, the bridge echoes it and re-establishes on `HTTP 404`
  for a stale session.
* **Tool list refresh on reconnect.** After a successful session re-establishment, the
  bridge re-lists tools and emits `notifications/tools/list_changed` upward if the set or
  schema fingerprints changed.
* **Both content types.** Replies are parsed as `application/json` or `text/event-stream`.
* **Fail closed.** Any transport or authorisation problem becomes a JSON-RPC error; the
  bridge never answers a tool call as if it succeeded, and writes nothing to disk.

## Tests

```bash
python -m pytest -q          # hermetic: stub token endpoint + stub MCP origin on loopback
ruff format --check bridge.py tests && ruff check bridge.py tests
```

Nothing in the suite contacts a live OIDC provider or MCP server. `tests/test_properties.py`
adds property-based tests (hypothesis) for the pure logic: endpoint validation, setting
resolution, reply id matching, event-stream parsing, tool-set fingerprinting, the stdio
envelope and frame framing. Dev dependencies: `pytest`, `ruff`, `hypothesis`.

## Packaging rehearsal

Against a stub origin, in a disposable profile: `plugins enable` reported `2 MCP tools`,
and the stub logged `client_credentials` mint -> `initialize` ->
`notifications/initialized` -> `tools/list`. That proves the package shape, the `${VAR}`
interpolation, the spawn, and the handshake.

## License

Apache-2.0. See [LICENSE](LICENSE).

Copyright 2026 Purple Girafa. See [NOTICE](NOTICE).
