"""Test-only MCP server that is its own OAuth server. It rotates refresh tokens: an
exchanged one is revoked. Each refresh grant is appended to --events, never a token."""

import argparse
import json
from pathlib import Path

import fastmcp.server.auth.providers.in_memory as in_memory
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from mcp.server.auth.settings import ClientRegistrationOptions

parser = argparse.ArgumentParser()
parser.add_argument("--port", type=int, required=True)
parser.add_argument("--expiry", type=int, required=True, help="access token seconds")
parser.add_argument("--events", type=Path, required=True)
args = parser.parse_args()
in_memory.DEFAULT_ACCESS_TOKEN_EXPIRY_SECONDS = args.expiry


class Provider(in_memory.InMemoryOAuthProvider):
    async def load_refresh_token(self, client, refresh_token):  # type: ignore[no-untyped-def]
        found = await super().load_refresh_token(client, refresh_token)
        with args.events.open("a") as events:
            events.write(json.dumps({"refresh": "accepted" if found else "rejected"}) + "\n")
        return found


provider = Provider(
    base_url=f"http://127.0.0.1:{args.port}",
    client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=["read"]),
    required_scopes=["read"],
)
mcp = FastMCP("oauth", auth=provider)


@mcp.tool
def ping() -> str:
    return "pong"


@mcp.tool
def whoami() -> str:
    """The signed-in client's ID: each login registers its own client, never a token."""
    token = get_access_token()
    assert token is not None
    return token.client_id


@mcp.tool
def forget() -> str:
    """Revoke every refresh token, as a server does after reuse or a password change."""
    provider.refresh_tokens.clear()
    return "forgotten"


mcp.run(transport="http", host="127.0.0.1", port=args.port, show_banner=False)
