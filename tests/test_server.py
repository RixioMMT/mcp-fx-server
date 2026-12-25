"""Unit and integration tests for BearerAuthMiddleware and the MCP Streamable HTTP server."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src.client import FXClientError
from src.server import (
    BearerAuthMiddleware,
    build_transport_security,
    convert_currency,
    create_app,
    create_mcp_server,
    get_historical_rate,
    get_latest_rates,
    health_check,
    parse_bool_env,
)


def _build_middleware_test_app(api_key: str | None = None) -> BearerAuthMiddleware:
    """Create a minimal Starlette app wrapped in BearerAuthMiddleware for unit tests."""

    async def mcp_echo(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "endpoint": "/mcp"})

    inner = Starlette(
        routes=[
            Route("/health", health_check, methods=["GET"]),
            Route("/mcp", mcp_echo, methods=["GET", "POST", "DELETE"]),
        ]
    )
    return BearerAuthMiddleware(inner, api_key=api_key)


async def test_health_returns_200_without_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    app = _build_middleware_test_app()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_mcp_returns_401_without_authorization_header() -> None:
    app = _build_middleware_test_app(api_key="super-secret-token")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        response = await client.post("/mcp", json={})

    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"
    assert response.json() == {"error": "Unauthorized"}


async def test_mcp_returns_401_with_wrong_bearer_token() -> None:
    app = _build_middleware_test_app(api_key="super-secret-token")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        response = await client.post(
            "/mcp",
            headers={"Authorization": "Bearer wrong-token"},
            json={},
        )

    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"


@pytest.mark.parametrize(
    "header_value",
    [
        "",
        "Basic dXNlcjpwYXNz",
        "Bearer",
        "Bearer ",
        "super-secret-token",
    ],
)
async def test_mcp_rejects_malformed_auth_headers(header_value: str) -> None:
    app = _build_middleware_test_app(api_key="super-secret-token")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        response = await client.post(
            "/mcp",
            headers={"Authorization": header_value},
            json={},
        )

    assert response.status_code == 401


async def test_mcp_returns_500_when_api_key_is_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    app = _build_middleware_test_app()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        response = await client.post(
            "/mcp",
            headers={"Authorization": "Bearer any-token"},
            json={},
        )

    assert response.status_code == 500
    assert response.json() == {"error": "Server authentication is misconfigured."}


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
async def test_mcp_allows_valid_bearer_token(scheme: str) -> None:
    app = _build_middleware_test_app(api_key="super-secret-token")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        response = await client.post(
            "/mcp",
            headers={"Authorization": f"{scheme} super-secret-token"},
            json={},
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "endpoint": "/mcp"}


async def test_middleware_passes_through_non_http_scopes() -> None:
    called = False

    async def dummy_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
        nonlocal called
        called = scope["type"] == "lifespan"

    middleware = BearerAuthMiddleware(dummy_asgi, api_key="secret")
    await middleware({"type": "lifespan"}, None, None)

    assert called is True


def test_streamable_http_app_integration() -> None:
    """Verify /health, 401 enforcement, and authorized MCP initialize over Streamable HTTP."""
    app = create_app(api_key="integration-test-key")
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest-client", "version": "1.0.0"},
        },
    }

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json() == {"status": "ok"}

        unauth_resp = client.post("/mcp", json=init_payload)
        assert unauth_resp.status_code == 401

        wrong_resp = client.post(
            "/mcp",
            headers={"Authorization": "Bearer incorrect-key"},
            json=init_payload,
        )
        assert wrong_resp.status_code == 401

        auth_resp = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer integration-test-key",
                "Accept": "application/json, text/event-stream",
            },
            json=init_payload,
        )
        assert auth_resp.status_code == 200
        assert "mcp-fx-server" in auth_resp.text


def test_build_transport_security_defaults_and_custom_hosts() -> None:
    default_sec = build_transport_security("")
    assert default_sec.enable_dns_rebinding_protection is True
    assert "localhost:*" in default_sec.allowed_hosts
    assert "127.0.0.1:*" in default_sec.allowed_hosts

    cloud_sec = build_transport_security(
        "https://mcp-fx-server.onrender.com/, api.example.com:8443"
    )
    assert cloud_sec.enable_dns_rebinding_protection is True
    assert "mcp-fx-server.onrender.com" in cloud_sec.allowed_hosts
    assert "mcp-fx-server.onrender.com:*" in cloud_sec.allowed_hosts
    assert "https://mcp-fx-server.onrender.com" in cloud_sec.allowed_origins
    assert "api.example.com:8443" in cloud_sec.allowed_hosts
    assert "https://api.example.com:8443" in cloud_sec.allowed_origins

    wildcard_sec = build_transport_security("*")
    assert wildcard_sec.enable_dns_rebinding_protection is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("0", False),
        ("", False),
    ],
)
def test_parse_bool_env(monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool) -> None:
    monkeypatch.setenv("MCP_STATELESS_HTTP", raw)
    assert parse_bool_env("MCP_STATELESS_HTTP", default=False) is expected


def test_create_mcp_server_reads_stateless_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_STATELESS_HTTP", "true")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "mcp-fx-server.onrender.com")
    server = create_mcp_server()
    assert server.settings.stateless_http is True
    assert server.settings.transport_security is not None
    assert "mcp-fx-server.onrender.com" in server.settings.transport_security.allowed_hosts


def test_cloud_host_header_and_stateless_http_integration() -> None:
    """Verify Host header allowlisting (421 vs 200) and stateless Streamable HTTP mode."""
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "cloud-client", "version": "1.0.0"},
        },
    }
    headers = {
        "Authorization": "Bearer cloud-secret",
        "Accept": "application/json, text/event-stream",
    }

    cloud_app = create_app(
        api_key="cloud-secret",
        stateless_http=True,
        allowed_hosts="mcp-fx-server.onrender.com",
    )

    with TestClient(cloud_app, base_url="https://mcp-fx-server.onrender.com") as client:
        allowed_resp = client.post("/mcp", headers=headers, json=init_payload)
        assert allowed_resp.status_code == 200
        assert "mcp-fx-server" in allowed_resp.text

        blocked_resp = client.post(
            "/mcp",
            headers={**headers, "Host": "evil.example.com"},
            json=init_payload,
        )
        assert blocked_resp.status_code == 421


class _StubFXClient:
    """Stub async context manager replacing FrankfurterClient in tool unit tests."""

    def __init__(self, should_fail: bool = False) -> None:
        self.should_fail = should_fail

    async def __aenter__(self) -> _StubFXClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def get_latest_rates(
        self,
        base: str = "USD",
        symbols: str | None = None,
    ) -> dict[str, Any]:
        if self.should_fail:
            raise FXClientError("upstream failure")
        return {"base": base, "date": "2026-01-15", "rates": {"EUR": 0.91}}

    async def convert_currency(
        self,
        amount: float,
        from_currency: str,
        to_currency: str,
    ) -> dict[str, Any]:
        if self.should_fail:
            raise FXClientError("upstream failure")
        return {
            "amount": amount,
            "from_currency": from_currency,
            "to_currency": to_currency,
            "converted_amount": amount * 0.91,
            "rate": 0.91,
            "date": "2026-01-15",
        }

    async def get_historical_rate(
        self,
        date: str,
        base: str = "USD",
        target: str = "EUR",
    ) -> dict[str, Any]:
        if self.should_fail:
            raise FXClientError("upstream failure")
        return {
            "requested_date": date,
            "effective_date": date,
            "base": base,
            "target": target,
            "rate": 0.91,
        }


async def test_mcp_tool_wrappers_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.server.FrankfurterClient", lambda: _StubFXClient())

    latest = await get_latest_rates(base="USD", symbols="EUR")
    assert latest["rates"] == {"EUR": 0.91}

    converted = await convert_currency(amount=100, from_currency="USD", to_currency="EUR")
    assert converted["converted_amount"] == 91.0

    historical = await get_historical_rate(date="2024-01-15", base="USD", target="EUR")
    assert historical["rate"] == 0.91


async def test_mcp_tool_wrappers_translate_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.server.FrankfurterClient", lambda: _StubFXClient(should_fail=True))

    with pytest.raises(ValueError, match="greater than 0"):
        await convert_currency(amount=0, from_currency="USD", to_currency="EUR")

    with pytest.raises(ValueError, match="upstream failure"):
        await get_latest_rates(base="USD")

    with pytest.raises(ValueError, match="upstream failure"):
        await convert_currency(amount=10, from_currency="USD", to_currency="EUR")

    with pytest.raises(ValueError, match="upstream failure"):
        await get_historical_rate(date="2024-01-15")
