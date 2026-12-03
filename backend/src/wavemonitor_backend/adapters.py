from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Protocol, TypeAlias
from urllib.parse import quote

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, Timeout
from urllib3.exceptions import ReadTimeoutError

from wavemonitor_backend.data_source_proxy import (
    default_hyperliquid_info_client,
    yahoo_finance_get,
)
from wavemonitor_backend.models import MarketType, Provider

RawMetadata: TypeAlias = dict[str, object]
PriceAdapterResult: TypeAlias = "PriceResult | AdapterError"
Clock: TypeAlias = Callable[[], datetime]


class AdapterErrorKind(StrEnum):
    MISSING_SYMBOL = "missing_symbol"
    MALFORMED_PRICE = "malformed_price"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    PROVIDER_ERROR = "provider_error"


@dataclass(frozen=True, slots=True)
class PriceResult:
    source: Provider
    market_type: MarketType
    symbol: str
    price: Decimal
    timestamp: datetime
    raw_metadata: RawMetadata


@dataclass(frozen=True, slots=True)
class AdapterError:
    source: Provider
    market_type: MarketType
    symbol: str
    kind: AdapterErrorKind
    message: str
    raw_metadata: RawMetadata


@dataclass(frozen=True, slots=True)
class PriceIdentity:
    source: Provider
    market_type: MarketType
    symbol: str


@dataclass(frozen=True, slots=True)
class MalformedProviderPriceError(Exception):
    path: str
    raw_price: object

    def __str__(self) -> str:
        return f"{self.path} was not a finite decimal string"


class BinanceFuturesClient(Protocol):
    def mark_price(self, symbol: str) -> dict[str, object]: ...

    def ticker_price(self, symbol: str) -> dict[str, object]: ...


class HyperliquidInfoClient(Protocol):
    def all_mids(self, dex: str = "") -> dict[str, str]: ...

    def perp_dexs(self) -> list[dict[str, object] | None]: ...


__all__ = [
    "AdapterError",
    "AdapterErrorKind",
    "BinanceFuturesAdapter",
    "HyperliquidAdapter",
    "PriceResult",
    "YFinanceAdapter",
]


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _normalize_symbol(symbol: str) -> str:
    return symbol.strip().upper()


def _normalize_hyperliquid_symbol(symbol: str) -> str:
    normalized = symbol.strip()
    if ":" not in normalized:
        return normalized.upper()
    dex, coin = normalized.split(":", maxsplit=1)
    return f"{dex.lower()}:{coin.upper()}"


def _parse_price(raw_price: object, path: str) -> Decimal | None:
    if raw_price is None:
        return None
    if isinstance(raw_price, Decimal):
        price = raw_price
    elif isinstance(raw_price, bool):
        raise MalformedProviderPriceError(path, raw_price)
    elif isinstance(raw_price, int):
        price = Decimal(raw_price)
    elif isinstance(raw_price, float):
        if not math.isfinite(raw_price):
            raise MalformedProviderPriceError(path, raw_price)
        price = Decimal(str(raw_price))
    elif isinstance(raw_price, str):
        try:
            price = Decimal(raw_price)
        except InvalidOperation as exc:
            raise MalformedProviderPriceError(path, raw_price) from exc
    else:
        try:
            as_float = float(raw_price)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise MalformedProviderPriceError(path, raw_price) from None
        if not math.isfinite(as_float):
            raise MalformedProviderPriceError(path, raw_price)
        price = Decimal(str(as_float))
    if not price.is_finite():
        raise MalformedProviderPriceError(path, raw_price)
    return price


def _error_kind_from_exception(exc: Exception) -> AdapterErrorKind:
    status = getattr(exc, "status_code", None)
    if isinstance(exc, HTTPError) and exc.response is not None:
        status = exc.response.status_code
    if status == 429:
        return AdapterErrorKind.RATE_LIMITED
    if isinstance(exc, (TimeoutError, Timeout)):
        return AdapterErrorKind.TIMEOUT
    # Requests wraps a timeout while consuming the response body as a connection error.
    if isinstance(exc, RequestsConnectionError) and isinstance(exc.__context__, ReadTimeoutError):
        return AdapterErrorKind.TIMEOUT
    return AdapterErrorKind.PROVIDER_ERROR


def _adapter_error(identity: PriceIdentity, exc: Exception) -> AdapterError:
    if isinstance(exc, MalformedProviderPriceError):
        return AdapterError(
            source=identity.source,
            market_type=identity.market_type,
            symbol=identity.symbol,
            kind=AdapterErrorKind.MALFORMED_PRICE,
            message=str(exc),
            raw_metadata={"path": exc.path, "raw_price": exc.raw_price},
        )
    return AdapterError(
        source=identity.source,
        market_type=identity.market_type,
        symbol=identity.symbol,
        kind=_error_kind_from_exception(exc),
        message=str(exc),
        raw_metadata={"exception_type": type(exc).__name__},
    )


def _price_result(
    identity: PriceIdentity,
    raw_price: object,
    path: str,
    clock: Clock,
) -> PriceResult | None:
    price = _parse_price(raw_price, path)
    if price is None:
        return None
    return PriceResult(
        source=identity.source,
        market_type=identity.market_type,
        symbol=identity.symbol,
        price=price,
        timestamp=clock(),
        raw_metadata={"path": path, "raw_price": raw_price},
    )


class YFinanceAdapter:
    def __init__(self, *, clock: Clock = _utc_now) -> None:
        self._clock = clock

    def get_latest_price(self, symbol: str, market_type: MarketType) -> PriceAdapterResult:
        _ = market_type
        identity = PriceIdentity(Provider.YFINANCE, MarketType.EQUITY, _normalize_symbol(symbol))
        chart_path = f"/v8/finance/chart/{quote(identity.symbol, safe='')}"
        try:
            payload = yahoo_finance_get(
                chart_path,
                params={"range": "5d", "interval": "1d", "includePrePost": "false"},
            )
            chart_prices = _yahoo_chart_prices(payload)
            if chart_prices is not None:
                closes, regular_market_price = chart_prices
                # An empty latest bar does not make an older close newer than the live quote.
                if regular_market_price is not None and (not closes or closes[-1] is None):
                    raw_price, path = regular_market_price, "chart.meta.regularMarketPrice"
                else:
                    raw_price = next((p for p in reversed(closes) if p is not None), None)
                    path = "chart.indicators.quote.close"
                if raw_price is None:
                    intraday = _yahoo_chart_prices(
                        yahoo_finance_get(
                            chart_path,
                            params={"range": "1d", "interval": "1m", "includePrePost": "false"},
                        )
                    )
                    if intraday is not None:
                        raw_price = next((p for p in reversed(intraday[0]) if p is not None), None)
                        path = "chart.intraday.quote.close"
                result = _price_result(identity, raw_price, path, self._clock)
                if result is not None:
                    return result
        except HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404:
                return _adapter_error(identity, exc)
        except Exception as exc:
            return _adapter_error(identity, exc)
        return AdapterError(
            identity.source,
            identity.market_type,
            identity.symbol,
            AdapterErrorKind.MISSING_SYMBOL,
            f"{identity.symbol} price was not present in the Yahoo Finance chart",
            {
                "paths": [
                    "chart.indicators.quote.close",
                    "chart.meta.regularMarketPrice",
                    "chart.intraday.quote.close",
                ],
            },
        )


def _yahoo_chart_prices(payload: object) -> tuple[list[object], object] | None:
    chart = payload.get("chart") if isinstance(payload, dict) else None
    if not isinstance(chart, dict):
        raise ValueError("Yahoo Finance response did not contain a chart")
    error = chart.get("error")
    if error is not None:
        if isinstance(error, dict) and error.get("code") == "Not Found":
            return None
        raise ValueError("Yahoo Finance returned a chart error")
    results = chart.get("result")
    if results is None or results == []:
        return None
    if not isinstance(results, list) or not isinstance(results[0], dict):
        raise ValueError("Yahoo Finance chart result was malformed")
    result = results[0]
    meta = result.get("meta")
    regular_market_price = meta.get("regularMarketPrice") if isinstance(meta, dict) else None
    indicators = result.get("indicators")
    quotes = indicators.get("quote") if isinstance(indicators, dict) else None
    if not isinstance(quotes, list) or not quotes or not isinstance(quotes[0], dict):
        return [], regular_market_price
    closes = quotes[0].get("close")
    if closes is None:
        return [], regular_market_price
    if not isinstance(closes, list):
        raise MalformedProviderPriceError("chart.indicators.quote.close", closes)
    return closes, regular_market_price


class BinanceFuturesAdapter:
    def __init__(
        self,
        *,
        usd_m_client: BinanceFuturesClient,
        coin_m_client: BinanceFuturesClient,
        clock: Clock = _utc_now,
    ) -> None:
        self._usd_m_client = usd_m_client
        self._coin_m_client = coin_m_client
        self._clock = clock

    def get_latest_price(self, symbol: str, market_type: MarketType) -> PriceAdapterResult:
        identity = PriceIdentity(Provider.BINANCE, market_type, _normalize_symbol(symbol))
        client = self._client_for_market(market_type)
        try:
            mark_result = _price_result(
                identity,
                client.mark_price(identity.symbol).get("markPrice"),
                "mark_price.markPrice",
                self._clock,
            )
            if mark_result is not None:
                return mark_result
            ticker_result = _price_result(
                identity,
                client.ticker_price(identity.symbol).get("price"),
                "ticker_price.price",
                self._clock,
            )
        except Exception as exc:
            return _adapter_error(identity, exc)
        if ticker_result is not None:
            return ticker_result
        return AdapterError(
            identity.source,
            identity.market_type,
            identity.symbol,
            AdapterErrorKind.MISSING_SYMBOL,
            f"{identity.symbol} price was not present in Binance mark or latest ticker payloads",
            {"paths": ["mark_price.markPrice", "ticker_price.price"]},
        )

    def _client_for_market(self, market_type: MarketType) -> BinanceFuturesClient:
        if market_type == MarketType.USD_M_FUTURES:
            return self._usd_m_client
        if market_type == MarketType.COIN_M_FUTURES:
            return self._coin_m_client
        raise ValueError(f"unsupported Binance market type: {market_type.value}")


class HyperliquidAdapter:
    def __init__(
        self,
        *,
        info_client: HyperliquidInfoClient | None = None,
        clock: Clock = _utc_now,
    ) -> None:
        self._info_client = info_client
        self._clock = clock

    def get_latest_price(self, symbol: str, market_type: MarketType) -> PriceAdapterResult:
        return self.get_latest_prices(hyperliquid_dex(symbol), (symbol,))[symbol]

    def get_latest_prices(
        self, dex: str, symbols: tuple[str, ...]
    ) -> dict[str, PriceAdapterResult]:
        identities = {
            symbol: PriceIdentity(
                Provider.HYPERLIQUID, MarketType.PERPETUAL, _normalize_hyperliquid_symbol(symbol)
            )
            for symbol in symbols
        }
        try:
            # Info construction fetches metadata. Do it inside the bounded polling
            # request so a provider outage cannot prevent application startup.
            if self._info_client is None:
                self._info_client = default_hyperliquid_info_client()
            mids = self._info_client.all_mids(dex)
            observed_at = self._clock()
        except Exception as exc:
            return {
                symbol: _adapter_error(identity, exc) for symbol, identity in identities.items()
            }

        results: dict[str, PriceAdapterResult] = {}
        for symbol, identity in identities.items():
            path = f"all_mids.{dex}.{identity.symbol}" if dex else f"all_mids.{identity.symbol}"
            try:
                result = _price_result(
                    identity, mids.get(identity.symbol), path, lambda: observed_at
                )
            except Exception as exc:
                results[symbol] = _adapter_error(identity, exc)
                continue
            results[symbol] = result or AdapterError(
                identity.source,
                identity.market_type,
                identity.symbol,
                AdapterErrorKind.MISSING_SYMBOL,
                f"{identity.symbol} price was not present in Hyperliquid all_mids",
                {"path": path},
            )
        return results


def hyperliquid_dex(symbol: str) -> str:
    dex, separator, _ = symbol.strip().partition(":")
    return dex.lower() if separator else ""
