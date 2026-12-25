"""Async HTTP client for the public Frankfurter ECB foreign exchange API."""

from __future__ import annotations

import datetime as dt
import math
import os
import re
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://api.frankfurter.dev/v1"
DEFAULT_TIMEOUT_SECONDS = 10.0

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class FXClientError(Exception):
    """Raised when FX input validation fails or the upstream API cannot be queried."""


def _normalize_currency(code: str) -> str:
    """Validate and normalize a 3-letter ISO 4217 currency code."""
    cleaned = code.strip().upper()
    if len(cleaned) != 3 or not cleaned.isalpha():
        raise FXClientError(
            f"Invalid currency code '{code}'. "
            "Expected a 3-letter ISO 4217 code (e.g., 'USD', 'EUR')."
        )
    return cleaned


def _normalize_symbols(symbols: str | None) -> list[str] | None:
    """Parse a comma-separated list of target currency codes."""
    if symbols is None or not symbols.strip():
        return None
    parsed: list[str] = []
    for raw in symbols.split(","):
        if not raw.strip():
            continue
        code = _normalize_currency(raw)
        if code not in parsed:
            parsed.append(code)
    return parsed or None


def _validate_iso_date(date_str: str) -> str:
    """Validate that date_str is a real calendar date in YYYY-MM-DD format."""
    cleaned = date_str.strip()
    if not _ISO_DATE_RE.match(cleaned):
        raise FXClientError(
            f"Invalid date '{date_str}'. Expected YYYY-MM-DD format (e.g., '2024-01-15')."
        )
    try:
        dt.date.fromisoformat(cleaned)
    except ValueError as exc:
        raise FXClientError(f"Invalid calendar date '{date_str}': {exc}") from exc
    return cleaned


class FrankfurterClient:
    """Async client for querying live and historical ECB FX rates via Frankfurter."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_url = base_url or os.getenv("FRANKFURTER_API_URL") or DEFAULT_BASE_URL
        self.base_url = resolved_url.rstrip("/")
        self.timeout = timeout
        self._external_client = http_client is not None
        self._client = http_client

    async def __aenter__(self) -> FrankfurterClient:
        self._get_client()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or (not self._external_client and self._client.is_closed):
            self._client = httpx.AsyncClient(
                base_url=f"{self.base_url}/",
                timeout=httpx.Timeout(self.timeout),
                follow_redirects=True,
                headers={"Accept": "application/json"},
            )
        return self._client

    async def aclose(self) -> None:
        """Close the internally managed AsyncClient, if open."""
        if self._client is not None and not self._external_client and not self._client.is_closed:
            await self._client.aclose()

    async def _request(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a GET request against Frankfurter and translate errors into FXClientError."""
        client = self._get_client()
        relative_path = path.lstrip("/")
        try:
            response = await client.get(relative_path, params=params)
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise FXClientError(
                f"Upstream FX API request timed out after {self.timeout:.1f}s."
            ) from exc
        except httpx.HTTPStatusError as exc:
            detail = exc.response.reason_phrase or "HTTP error"
            try:
                body = exc.response.json()
                if isinstance(body, dict) and "message" in body:
                    detail = str(body["message"])
            except ValueError:
                pass
            raise FXClientError(
                f"Upstream FX API returned HTTP {exc.response.status_code}: {detail}"
            ) from exc
        except httpx.RequestError as exc:
            raise FXClientError(f"Failed to connect to upstream FX API: {exc}") from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise FXClientError("Upstream FX API returned malformed JSON.") from exc

        if not isinstance(payload, dict):
            raise FXClientError("Upstream FX API returned an unexpected payload format.")
        return payload

    async def get_latest_rates(
        self,
        base: str = "USD",
        symbols: str | None = None,
    ) -> dict[str, Any]:
        """Fetch the latest ECB foreign exchange rates for a base currency."""
        base_code = _normalize_currency(base)
        symbol_list = _normalize_symbols(symbols)

        if symbol_list == [base_code]:
            data = await self._request("latest", params={"base": base_code})
            return {
                "base": base_code,
                "date": data.get("date"),
                "rates": {base_code: 1.0},
            }

        params: dict[str, Any] = {"base": base_code}
        include_base_rate = False
        if symbol_list is not None:
            filtered = [code for code in symbol_list if code != base_code]
            include_base_rate = len(filtered) != len(symbol_list)
            params["symbols"] = ",".join(filtered)

        data = await self._request("latest", params=params)
        rates = dict(data.get("rates", {}))
        if include_base_rate:
            rates[base_code] = 1.0

        return {
            "base": data.get("base", base_code),
            "date": data.get("date"),
            "rates": rates,
        }

    async def convert_currency(
        self,
        amount: float,
        from_currency: str,
        to_currency: str,
    ) -> dict[str, Any]:
        """Convert a positive monetary amount from one currency to another."""
        if isinstance(amount, bool) or not isinstance(amount, int | float):
            raise FXClientError("Amount must be a numeric value greater than 0.")
        if not math.isfinite(amount) or amount <= 0:
            raise FXClientError("Amount must be a finite number greater than 0.")

        source = _normalize_currency(from_currency)
        target = _normalize_currency(to_currency)

        if source == target:
            return {
                "amount": float(amount),
                "from_currency": source,
                "to_currency": target,
                "converted_amount": float(amount),
                "rate": 1.0,
                "date": dt.date.today().isoformat(),
            }

        data = await self._request(
            "latest",
            params={"base": source, "symbols": target},
        )
        rates = data.get("rates", {})
        if target not in rates:
            raise FXClientError(
                f"Conversion rate for '{target}' was not returned by the upstream API."
            )

        rate = float(rates[target])
        converted = round(float(amount) * rate, 6)
        return {
            "amount": float(amount),
            "from_currency": source,
            "to_currency": target,
            "converted_amount": converted,
            "rate": rate,
            "date": data.get("date"),
        }

    async def get_historical_rate(
        self,
        date: str,
        base: str = "USD",
        target: str = "EUR",
    ) -> dict[str, Any]:
        """Fetch the ECB foreign exchange rate for a specific historical date (YYYY-MM-DD)."""
        clean_date = _validate_iso_date(date)
        base_code = _normalize_currency(base)
        target_code = _normalize_currency(target)

        if base_code == target_code:
            return {
                "requested_date": clean_date,
                "effective_date": clean_date,
                "base": base_code,
                "target": target_code,
                "rate": 1.0,
            }

        data = await self._request(
            clean_date,
            params={"base": base_code, "symbols": target_code},
        )
        rates = data.get("rates", {})
        if target_code not in rates:
            raise FXClientError(
                f"Historical rate for '{target_code}' on '{clean_date}' "
                "was not returned by the upstream API."
            )

        return {
            "requested_date": clean_date,
            "effective_date": data.get("date"),
            "base": data.get("base", base_code),
            "target": target_code,
            "rate": float(rates[target_code]),
        }
