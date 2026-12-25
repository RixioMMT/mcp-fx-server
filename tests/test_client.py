"""Unit tests for FrankfurterClient using httpx.MockTransport (no live network)."""

from __future__ import annotations

import httpx
import pytest

from src.client import DEFAULT_BASE_URL, DEFAULT_TIMEOUT_SECONDS, FrankfurterClient, FXClientError


def _make_client(handler) -> FrankfurterClient:
    """Create a FrankfurterClient backed by an in-memory httpx.MockTransport."""
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(
        base_url=f"{DEFAULT_BASE_URL}/",
        transport=transport,
        follow_redirects=True,
    )
    return FrankfurterClient(http_client=http_client)


async def test_get_latest_rates_success() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["base"] = request.url.params.get("base", "")
        captured["symbols"] = request.url.params.get("symbols", "")
        return httpx.Response(
            200,
            json={
                "amount": 1.0,
                "base": "USD",
                "date": "2026-01-15",
                "rates": {"EUR": 0.915, "GBP": 0.785},
            },
        )

    client = _make_client(handler)
    result = await client.get_latest_rates(base=" usd ", symbols=" eur, gbp, eur ")

    assert captured == {"path": "/v1/latest", "base": "USD", "symbols": "EUR,GBP"}
    assert result == {
        "base": "USD",
        "date": "2026-01-15",
        "rates": {"EUR": 0.915, "GBP": 0.785},
    }


async def test_get_latest_rates_only_base_symbol() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/latest"
        assert request.url.params.get("base") == "USD"
        assert "symbols" not in request.url.params
        return httpx.Response(
            200,
            json={"base": "USD", "date": "2026-01-15", "rates": {"EUR": 0.915}},
        )

    client = _make_client(handler)
    result = await client.get_latest_rates(base="USD", symbols="USD")

    assert result == {"base": "USD", "date": "2026-01-15", "rates": {"USD": 1.0}}


async def test_get_latest_rates_symbols_includes_base() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("symbols") == "EUR"
        return httpx.Response(
            200,
            json={"base": "USD", "date": "2026-01-15", "rates": {"EUR": 0.915}},
        )

    client = _make_client(handler)
    result = await client.get_latest_rates(base="USD", symbols="USD,EUR")

    assert result["rates"] == {"EUR": 0.915, "USD": 1.0}


async def test_convert_currency_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/latest"
        assert request.url.params.get("base") == "USD"
        assert request.url.params.get("symbols") == "EUR"
        return httpx.Response(
            200,
            json={"base": "USD", "date": "2026-01-15", "rates": {"EUR": 0.915}},
        )

    client = _make_client(handler)
    result = await client.convert_currency(amount=100, from_currency="usd", to_currency="eur")

    assert result == {
        "amount": 100.0,
        "from_currency": "USD",
        "to_currency": "EUR",
        "converted_amount": 91.5,
        "rate": 0.915,
        "date": "2026-01-15",
    }


async def test_convert_currency_same_currency_skips_network() -> None:
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected upstream request: {request.url}")

    client = _make_client(fail_if_called)
    result = await client.convert_currency(amount=42.5, from_currency="eur", to_currency="EUR")

    assert result["amount"] == 42.5
    assert result["converted_amount"] == 42.5
    assert result["rate"] == 1.0
    assert result["from_currency"] == "EUR"
    assert result["to_currency"] == "EUR"


@pytest.mark.parametrize(
    "bad_amount",
    [0, -1, -0.01, float("nan"), float("inf"), float("-inf"), True],
)
async def test_convert_currency_rejects_non_positive_or_invalid_amounts(
    bad_amount: float,
) -> None:
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected upstream request: {request.url}")

    client = _make_client(fail_if_called)
    with pytest.raises(FXClientError, match="greater than 0"):
        await client.convert_currency(amount=bad_amount, from_currency="USD", to_currency="EUR")


async def test_get_historical_rate_success_with_weekend_fallback() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/2024-01-14"
        assert request.url.params.get("base") == "USD"
        assert request.url.params.get("symbols") == "EUR"
        return httpx.Response(
            200,
            json={"base": "USD", "date": "2024-01-12", "rates": {"EUR": 0.9125}},
        )

    client = _make_client(handler)
    result = await client.get_historical_rate(date="2024-01-14", base="usd", target="eur")

    assert result == {
        "requested_date": "2024-01-14",
        "effective_date": "2024-01-12",
        "base": "USD",
        "target": "EUR",
        "rate": 0.9125,
    }


async def test_get_historical_rate_same_currency_skips_network() -> None:
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected upstream request: {request.url}")

    client = _make_client(fail_if_called)
    result = await client.get_historical_rate(date="2024-01-15", base="USD", target="usd")

    assert result == {
        "requested_date": "2024-01-15",
        "effective_date": "2024-01-15",
        "base": "USD",
        "target": "USD",
        "rate": 1.0,
    }


@pytest.mark.parametrize("bad_code", ["", "US", "USDX", "12A", "$US", "   "])
async def test_invalid_currency_codes_raise_fx_client_error(bad_code: str) -> None:
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected upstream request: {request.url}")

    client = _make_client(fail_if_called)
    with pytest.raises(FXClientError, match="Invalid currency code"):
        await client.get_latest_rates(base=bad_code)


@pytest.mark.parametrize(
    "bad_date",
    ["2024/01/15", "15-01-2024", "2024-02-30", "20240115", "not-a-date", ""],
)
async def test_invalid_dates_raise_fx_client_error(bad_date: str) -> None:
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected upstream request: {request.url}")

    client = _make_client(fail_if_called)
    with pytest.raises(FXClientError, match="Invalid"):
        await client.get_historical_rate(date=bad_date, base="USD", target="EUR")


async def test_upstream_http_404_extracts_message() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "not found"})

    client = _make_client(handler)
    with pytest.raises(FXClientError, match=r"HTTP 404: not found"):
        await client.get_latest_rates(base="ZZZ")


async def test_upstream_http_500_non_json() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal Server Error")

    client = _make_client(handler)
    with pytest.raises(FXClientError, match=r"HTTP 500"):
        await client.get_latest_rates(base="USD")


async def test_upstream_timeout_raises_fx_client_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = _make_client(handler)
    with pytest.raises(FXClientError, match="timed out"):
        await client.get_latest_rates(base="USD")


async def test_upstream_network_error_raises_fx_client_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = _make_client(handler)
    with pytest.raises(FXClientError, match="Failed to connect"):
        await client.get_latest_rates(base="USD")


async def test_upstream_malformed_json_raises_fx_client_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    client = _make_client(handler)
    with pytest.raises(FXClientError, match="malformed JSON"):
        await client.get_latest_rates(base="USD")


async def test_follows_upstream_redirect() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/latest":
            return httpx.Response(
                301,
                headers={"Location": "https://api.frankfurter.dev/v1/latest-redirected"},
            )
        if request.url.path == "/v1/latest-redirected":
            return httpx.Response(
                200,
                json={"base": "USD", "date": "2026-01-15", "rates": {"EUR": 0.91}},
            )
        return httpx.Response(404)

    client = _make_client(handler)
    result = await client.get_latest_rates(base="USD", symbols="EUR")

    assert result["rates"] == {"EUR": 0.91}


async def test_default_client_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRANKFURTER_API_URL", raising=False)
    async with FrankfurterClient() as client:
        inner = client._get_client()
        assert client.base_url == DEFAULT_BASE_URL
        assert client.timeout == DEFAULT_TIMEOUT_SECONDS
        assert inner.follow_redirects is True
        assert str(inner.base_url) == f"{DEFAULT_BASE_URL}/"
