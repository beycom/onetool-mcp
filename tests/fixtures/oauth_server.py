"""Test-only MCP server that is its own OAuth server. It rotates refresh tokens: an
exchanged one is revoked. Each refresh grant is appended to --events, never a token.

The client is told an access token lasts --expiry seconds, so it refreshes by its own
clock, while the server accepts the token for the provider's default hour. A server-side
expiry as short as the client's is a race: the provider truncates it to whole seconds, so
a refreshed token can lapse within milliseconds, and the MCP SDK answers that 401 with a
full browser login rather than a refresh."""

import argparse
import json
from pathlib import Path

import fastmcp.server.auth.providers.in_memory as in_memory
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from mcp.server.auth.settings import ClientRegistrationOptions

parser = argparse.ArgumentParser()
parser.add_argument("--port", type=int, required=True)
parser.add_argument("--expiry", type=int, required=True, help="seconds told to the client")
parser.add_argument("--events", type=Path, required=True)
args = parser.parse_args()


class Provider(in_memory.InMemoryOAuthProvider):
    async def load_refresh_token(self, client, refresh_token):  # type: ignore[no-untyped-def]
        found = await super().load_refresh_token(client, refresh_token)
        with args.events.open("a") as events:
            events.write(json.dumps({"refresh": "accepted" if found else "rejected"}) + "\n")
        return found

    async def exchange_authorization_code(self, client, authorization_code):  # type: ignore[no-untyped-def]
        token = await super().exchange_authorization_code(client, authorization_code)
        return token.model_copy(update={"expires_in": args.expiry})

    async def exchange_refresh_token(self, client, refresh_token, scopes):  # type: ignore[no-untyped-def]
        token = await super().exchange_refresh_token(client, refresh_token, scopes)
        return token.model_copy(update={"expires_in": args.expiry})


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
