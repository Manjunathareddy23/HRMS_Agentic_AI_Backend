import sys

from mcp.server.auth.settings import AuthSettings

from ..config import get_settings
from .auth import JwtVerifier
from .server import build_server, server


def main() -> None:
    if "--http" in sys.argv:
        issuer = get_settings().oidc_issuer or "http://localhost:8010"
        build_server(
            token_verifier=JwtVerifier(),
            auth=AuthSettings(issuer_url=issuer, resource_server_url="http://localhost:8001/mcp"),
        ).run("streamable-http", port=8001)
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
