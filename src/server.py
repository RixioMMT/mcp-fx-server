"""FastMCP server exposing ECB FX tools over Streamable HTTP with Bearer token auth."""

from __future__ import annotations

import hmac
import logging
import os
from typing import Any

import uvicorn
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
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

_DEFAULT_ALLOWED_HOSTS = [
    "127.0.0.1",
    "127.0.0.1:*",
    "localhost",
    "localhost:*",
    "[::1]",
    "[::1]:*",
]
_DEFAULT_ALLOWED_ORIGINS = [
    "http://127.0.0.1",
    "http://127.0.0.1:*",
    "http://localhost",
    "http://localhost:*",
    "http://[::1]",
    "http://[::1]:*",
]
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})


def parse_bool_env(name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable safely."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUTHY_VALUES


def _clean_host_entry(raw_entry: str) -> str:
    """Normalize a host entry by stripping optional URL scheme, path, and whitespace."""
    cleaned = raw_entry.strip()
    if "://" in cleaned:
        cleaned = cleaned.split("://", 1)[1]
    cleaned = cleaned.split("/", 1)[0].strip()
    return cleaned


def build_transport_security(
    allowed_hosts_raw: str | None = None,
) -> TransportSecuritySettings:
    """Build FastMCP DNS rebinding protection settings from MCP_ALLOWED_HOSTS.

    Always preserves localhost defaults and adds any comma-separated cloud or
    reverse-proxy hostnames configured in MCP_ALLOWED_HOSTS. Setting
    MCP_ALLOWED_HOSTS="*" explicitly disables Host/Origin DNS rebinding checks
    (BearerAuthMiddleware still enforces authentication).
    """
    raw = os.getenv("MCP_ALLOWED_HOSTS", "") if allowed_hosts_raw is None else allowed_hosts_raw
    entries = [_clean_host_entry(item) for item in raw.split(",") if _clean_host_entry(item)]

    if "*" in entries:
        logger.warning(
            "MCP_ALLOWED_HOSTS includes '*'; disabling DNS rebinding Host/Origin checks. "
            "Prefer explicit hostnames in production."
        )
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    allowed_hosts = list(_DEFAULT_ALLOWED_HOSTS)
    allowed_origins = list(_DEFAULT_ALLOWED_ORIGINS)

    for entry in entries:
        if entry not in allowed_hosts:
            allowed_hosts.append(entry)

        # Bare hostnames (without explicit port) also allow wildcard ports so
        # requests work whether proxies omit or include :443 / internal ports.
        has_port = entry.endswith(":*") or (
            ":" in entry and not (entry.startswith("[") and entry.endswith("]"))
        )
        if not has_port:
            wildcard_entry = f"{entry}:*"
            if wildcard_entry not in allowed_hosts:
                allowed_hosts.append(wildcard_entry)
            for origin in (f"https://{entry}", f"https://{wildcard_entry}"):
                if origin not in allowed_origins:
                    allowed_origins.append(origin)
        else:
            origin = f"https://{entry}"
            if origin not in allowed_origins:
                allowed_origins.append(origin)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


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


def create_mcp_server(
    *,
    stateless_http: bool | None = None,
    allowed_hosts: str | None = None,
) -> FastMCP:
    """Create a configured FastMCP instance with FX tools registered."""
    resolved_stateless = (
        parse_bool_env("MCP_STATELESS_HTTP", default=False)
        if stateless_http is None
        else stateless_http
    )
    transport_security = build_transport_security(allowed_hosts_raw=allowed_hosts)
    server = FastMCP(
        "mcp-fx-server",
        streamable_http_path="/mcp",
        stateless_http=resolved_stateless,
        transport_security=transport_security,
    )
    server.tool()(get_latest_rates)
    server.tool()(convert_currency)
    server.tool()(get_historical_rate)
    return server


mcp = create_mcp_server()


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


def create_app(
    api_key: str | None = None,
    *,
    stateless_http: bool | None = None,
    allowed_hosts: str | None = None,
) -> ASGIApp:
    """Build the Starlette Streamable HTTP ASGI app wrapped with BearerAuthMiddleware."""
    server = (
        mcp
        if stateless_http is None and allowed_hosts is None
        else create_mcp_server(stateless_http=stateless_http, allowed_hosts=allowed_hosts)
    )
    starlette_app = server.streamable_http_app()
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

    logger.info(
        "Starting mcp-fx-server (Streamable HTTP, stateless=%s) on http://%s:%d/mcp",
        mcp.settings.stateless_http,
        host,
        port,
    )
    uvicorn.run(app, host=host, port=port, log_level=os.getenv("LOG_LEVEL", "info").lower())


if __name__ == "__main__":
    main()
