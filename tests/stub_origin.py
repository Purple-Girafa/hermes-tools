"""Disposable stub origin for the plugin rehearsal: /token + /mcp on one loopback port.

Not part of the plugin; it stands in for Authentik's token endpoint and the homelab MCP so
the packaging rehearsal can prove spawn, interpolation, token mint and tool listing without
a credential or the live service.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("stub: " + (fmt % args) + "\n")

    def _send(self, status, payload, content_type="application/json"):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        if self.path.startswith("/token"):
            form = {k: v[0] for k, v in parse_qs(body).items()}
            sys.stderr.write(
                f"stub: token mint grant={form.get('grant_type')} scope={form.get('scope')}\n"
            )
            if (
                form.get("grant_type") != "client_credentials"
                or form.get("client_secret") != "rehearsal-secret"
            ):
                self._send(400, {"error": "invalid_client"})
                return
            self._send(
                200, {"access_token": "stub-token", "token_type": "Bearer", "expires_in": 600}
            )
            return
        message = json.loads(body)
        method = message.get("method", "")
        auth = self.headers.get("Authorization", "")
        sys.stderr.write(f"stub: mcp {method} auth={'present' if auth else 'absent'}\n")
        if not auth.startswith("Bearer stub-token"):
            self._send(401, {"error": "invalid_token"})
            return
        if method == "initialize":
            self._send(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "stub-homelab-mcp", "version": "0.0.1"},
                    },
                },
            )
            return
        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if method == "tools/list":
            self._send(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "result": {
                        "tools": [
                            {
                                "name": "mcp_ping",
                                "description": "Liveness.",
                                "inputSchema": {"type": "object", "properties": {}},
                            },
                            {
                                "name": "homelab_health",
                                "description": "Stub health read.",
                                "inputSchema": {"type": "object", "properties": {}},
                            },
                        ]
                    },
                },
            )
            return
        if method == "tools/call":
            name = (message.get("params") or {}).get("name")
            self._send(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "result": {
                        "content": [{"type": "text", "text": f"stub says pong from {name}"}],
                        "isError": False,
                    },
                },
            )
            return
        self._send(
            200,
            {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32601, "message": f"stub: {method} not implemented"},
            },
        )


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8799
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
