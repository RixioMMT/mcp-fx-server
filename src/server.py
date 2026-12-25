"""FastMCP server exposing ECB FX tools over Streamable HTTP with Bearer token auth."""

from __future__ import annotations

import hmac
import logging
import os
from typing import Any

import uvicorn
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from src.client import FrankfurterClient, FXClientError

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("mcp_fx_server")

mcp = FastMCP(
    "mcp-fx-server",
    streamable_http_path="/mcp",
)


@mcp.tool()
async def get_latest_rates(base: str = "USD", symbols: str | None = None) -> dict[str, Any]:
    """Get the latest European Central Bank foreign exchange rates.

    Args:
        base: 3-letter ISO 4217 base currency code (default: "USD").
        symbols: Optional comma-separated target currency codes (e.g., "EUR,GBP,JPY").
    """
    async with FrankfurterClient() as client:
        try:
            return await client.get_latest_rates(base=base, symbols=symbols)
        except FXClientError as exc:
            raise ValueError(str(exc)) from exc


@mcp.tool()
async def convert_currency(
    amount: float,
    from_currency: str,
    to_currency: str,
) -> dict[str, Any]:
    """Convert a positive monetary amount between two currencies using live ECB rates.

    Args:
        amount: Monetary amount to convert (must be strictly greater than 0).
        from_currency: Source 3-letter ISO 4217 currency code (e.g., "USD").
        to_currency: Target 3-letter ISO 4217 currency code (e.g., "EUR").
    """
    if isinstance(amount, bool) or amount <= 0:
        raise ValueError("amount must be greater than 0.")

    async with FrankfurterClient() as client:
        try:
            return await client.convert_currency(
                amount=amount,
                from_currency=from_currency,
                to_currency=to_currency,
            )
        except FXClientError as exc:
            raise ValueError(str(exc)) from exc


@mcp.tool()
async def get_historical_rate(
    date: str,
    base: str = "USD",
    target: str = "EUR",
) -> dict[str, Any]:
    """Get the historical European Central Bank exchange rate for a specific date.

    Args:
        date: Historical date in YYYY-MM-DD format (e.g., "2024-01-15").
        base: 3-letter ISO 4217 base currency code (default: "USD").
        target: 3-letter ISO 4217 target currency code (default: "EUR").
    """
    async with FrankfurterClient() as client:
        try:
            return await client.get_historical_rate(date=date, base=base, target=target)
        except FXClientError as exc:
            raise ValueError(str(exc)) from exc


class BearerAuthMiddleware:
    """Pure ASGI middleware enforcing Bearer token auth via constant-time comparison.

    Protects the Streamable HTTP endpoint (/mcp) and all other non-public routes
    while keeping GET /health unauthenticated. Implemented directly against the
    ASGI interface (instead of Starlette's BaseHTTPMiddleware) so streaming
    responses are never buffered and lifespan events pass through untouched.
    """

    def __init__(
        self,
        app: ASGIApp,
        api_key: str | None = None,
        public_paths: frozenset[str] = frozenset({"/health"}),
    ) -> None:
        self.app = app
        self._explicit_api_key = api_key
        self.public_paths = public_paths

    def _get_expected_api_key(self) -> str:
        if self._explicit_api_key is not None:
            return self._explicit_api_key.strip()
        return os.getenv("MCP_API_KEY", "").strip()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "").upper()
        if method == "GET" and path in self.public_paths:
            await self.app(scope, receive, send)
            return

        expected_key = self._get_expected_api_key()
        if not expected_key:
            logger.error("MCP_API_KEY is not configured; rejecting request with HTTP 500.")
            response = JSONResponse(
                {"error": "Server authentication is misconfigured."},
                status_code=500,
            )
            await response(scope, receive, send)
            return

        auth_header = ""
        for header_name, header_value in scope.get("headers", []):
            if header_name.lower() == b"authorization":
                auth_header = header_value.decode("latin-1")
                break

        scheme, separator, token = auth_header.partition(" ")
        is_valid = (
            bool(separator)
            and scheme.lower() == "bearer"
            and bool(token)
            and hmac.compare_digest(token.encode("utf-8"), expected_key.encode("utf-8"))
        )

        if not is_valid:
            response = JSONResponse(
                {"error": "Unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


async def health_check(_request: Request) -> JSONResponse:
    """Minimal unauthenticated liveness endpoint for container healthchecks."""
    return JSONResponse({"status": "ok"})


def create_app(api_key: str | None = None) -> ASGIApp:
    """Build the Starlette Streamable HTTP ASGI app wrapped with BearerAuthMiddleware."""
    starlette_app = mcp.streamable_http_app()
    starlette_app.add_route("/health", health_check, methods=["GET"])
    return BearerAuthMiddleware(starlette_app, api_key=api_key)


app = create_app()


def main() -> None:
    """Run the MCP FX Server via Uvicorn."""
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))

    if not os.getenv("MCP_API_KEY", "").strip():
        logger.warning(
            "MCP_API_KEY is empty or unset. "
            "Authenticated endpoints will return HTTP 500 until configured."
        )

    logger.info("Starting mcp-fx-server (Streamable HTTP) on http://%s:%d/mcp", host, port)
    uvicorn.run(app, host=host, port=port, log_level=os.getenv("LOG_LEVEL", "info").lower())


if __name__ == "__main__":
    main()
