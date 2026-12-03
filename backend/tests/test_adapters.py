from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import NoReturn

import pytest
from requests import Response
from requests.exceptions import ReadTimeout
from urllib3.exceptions import ReadTimeoutError

import wavemonitor_backend.adapters as adapters
from wavemonitor_backend import data_source_proxy
from wavemonitor_backend.adapters import (
    AdapterError,
    AdapterErrorKind,
    BinanceFuturesAdapter,
    HyperliquidAdapter,
    PriceResult,
    YFinanceAdapter,
)
from wavemonitor_backend.models import MarketType, Provider


class YahooChartResponse:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.status_code = 200
        self.body: object = None
        self.error: Exception | None = None

    def get(self, url: str, **kwargs: object) -> Response:
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        response = Response()
        response.url = url
        response.status_code = self.status_code
        response._content = json.dumps(self.body).encode()
        return response


@pytest.fixture
def yahoo_chart(monkeypatch: pytest.MonkeyPatch) -> YahooChartResponse:
    fixture = YahooChartResponse()
    monkeypatch.setattr(data_source_proxy.requests, "get", fixture.get)
    return fixture


def _chart_payload(closes: object, *, regular_market_price: object = None) -> dict[str, object]:
    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "regularMarketPrice": regular_market_price,
                        "chartPreviousClose": 54.10,
                    },
                    "indicators": {
                        "quote": [{"close": closes}],
                        "adjclose": [{"adjclose": [55.10, 56.20]}],
                    },
                }
            ],
            "error": None,
        }
    }


class FakeBinanceClient:
    def __init__(
        self,
        *,
        mark_payload: dict[str, object] | BaseException | None = None,
        ticker_payload: dict[str, object] | BaseException | None = None,
    ) -> None:
        self.mark_payload = mark_payload
        self.ticker_payload = ticker_payload
        self.mark_calls: list[str] = []
        self.ticker_calls: list[str] = []

    def mark_price(self, symbol: str) -> dict[str, object]:
        self.mark_calls.append(symbol)
        if isinstance(self.mark_payload, BaseException):
            raise self.mark_payload
        if self.mark_payload is None:
            return {}
        return self.mark_payload

    def ticker_price(self, symbol: str) -> dict[str, object]:
        self.ticker_calls.append(symbol)
        if isinstance(self.ticker_payload, BaseException):
            raise self.ticker_payload
        if self.ticker_payload is None:
            return {}
        return self.ticker_payload


class FakeHyperliquidInfo:
    def __init__(
        self,
        mids: dict[str, str] | BaseException,
        dex_mids: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.mids = mids
        self.dex_mids = dex_mids or {}
        self.calls: list[str] = []

    def all_mids(self, dex: str = "") -> dict[str, str]:
        self.calls.append(dex)
        if isinstance(self.mids, BaseException):
            raise self.mids
        if dex:
            return self.dex_mids.get(dex, {})
        return self.mids


class RateLimitedProviderError(Exception):
    status_code = 429


def test_yahoo_chart_uses_unadjusted_regular_session_close(yahoo_chart: YahooChartResponse) -> None:
    observed_at = datetime(2026, 6, 30, 12, 0, tzinfo=UTC)
    yahoo_chart.body = _chart_payload([61.75, 62.22990036010742], regular_market_price=64.33)
    adapter = YFinanceAdapter(clock=lambda: observed_at)

    result = adapter.get_latest_price(" ^gspc ", MarketType.EQUITY)

    assert result == PriceResult(
        source=Provider.YFINANCE,
        market_type=MarketType.EQUITY,
        symbol="^GSPC",
        price=Decimal("62.22990036010742"),
        timestamp=observed_at,
        raw_metadata={"path": "chart.indicators.quote.close", "raw_price": 62.22990036010742},
    )
    [(url, kwargs)] = yahoo_chart.calls
    assert url == "https://query2.finance.yahoo.com/v8/finance/chart/%5EGSPC"
    assert kwargs["params"] == {"range": "5d", "interval": "1d", "includePrePost": "false"}


@pytest.mark.parametrize(
    ("closes", "regular_price", "price", "path"),
    [
        ([], "213.11", "213.11", "chart.meta.regularMarketPrice"),
        (["212.34", None], "213.11", "213.11", "chart.meta.regularMarketPrice"),
        (["211.11", "212.3400", None, None], None, "212.3400", "chart.indicators.quote.close"),
    ],
)
def test_yahoo_chart_falls_back_for_missing_latest_bar(
    yahoo_chart: YahooChartResponse,
    closes: object,
    regular_price: object,
    price: str,
    path: str,
) -> None:
    yahoo_chart.body = _chart_payload(closes, regular_market_price=regular_price)

    result = YFinanceAdapter().get_latest_price("AAPL", MarketType.EQUITY)

    assert isinstance(result, PriceResult)
    assert result.price == Decimal(price)
    assert result.raw_metadata == {"path": path, "raw_price": price}
    assert len(yahoo_chart.calls) == 1


def test_yahoo_chart_keeps_intraday_fallback_when_daily_chart_has_no_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = YahooChartResponse()

    def get(url: str, **kwargs: object) -> Response:
        if not response.calls:
            response.body = _chart_payload([None, None])
        else:
            response.body = _chart_payload(["183.91", "183.9700", None])
        return response.get(url, **kwargs)

    monkeypatch.setattr(data_source_proxy.requests, "get", get)

    result = YFinanceAdapter().get_latest_price("AAPL", MarketType.EQUITY)

    assert isinstance(result, PriceResult)
    assert result.price == Decimal("183.9700")
    assert [kwargs["params"] for _, kwargs in response.calls] == [
        {"range": "5d", "interval": "1d", "includePrePost": "false"},
        {"range": "1d", "interval": "1m", "includePrePost": "false"},
    ]


@pytest.mark.parametrize("raw_price", ["not-a-decimal", "Infinity", True, {"price": 2}])
def test_yahoo_chart_returns_typed_malformed_price(
    yahoo_chart: YahooChartResponse,
    raw_price: object,
) -> None:
    yahoo_chart.body = _chart_payload([61.75, raw_price], regular_market_price="64.33")

    result = YFinanceAdapter().get_latest_price("AAPL", MarketType.EQUITY)

    assert isinstance(result, AdapterError)
    assert result.kind == AdapterErrorKind.MALFORMED_PRICE
    assert result.raw_metadata == {"path": "chart.indicators.quote.close", "raw_price": raw_price}


@pytest.mark.parametrize(
    ("status", "body", "kind", "request_count"),
    [
        (200, _chart_payload([None]), AdapterErrorKind.MISSING_SYMBOL, 2),
        (200, {"chart": {"error": {"code": "Not Found"}}}, AdapterErrorKind.MISSING_SYMBOL, 1),
        (200, {"chart": {"error": {"code": "Bad Request"}}}, AdapterErrorKind.PROVIDER_ERROR, 1),
        (200, {"notChart": {}}, AdapterErrorKind.PROVIDER_ERROR, 1),
        (404, {}, AdapterErrorKind.MISSING_SYMBOL, 1),
        (429, {}, AdapterErrorKind.RATE_LIMITED, 1),
        (503, {}, AdapterErrorKind.PROVIDER_ERROR, 1),
    ],
)
def test_yahoo_chart_distinguishes_missing_rate_limit_and_provider_errors(
    yahoo_chart: YahooChartResponse,
    status: int,
    body: object,
    kind: AdapterErrorKind,
    request_count: int,
) -> None:
    yahoo_chart.status_code = status
    yahoo_chart.body = body

    result = YFinanceAdapter().get_latest_price("AAPL", MarketType.EQUITY)

    assert isinstance(result, AdapterError)
    assert result.kind == kind
    assert result.source == Provider.YFINANCE
    assert len(yahoo_chart.calls) == request_count


def test_yahoo_chart_maps_requests_timeout(yahoo_chart: YahooChartResponse) -> None:
    yahoo_chart.error = ReadTimeout("slow")

    result = YFinanceAdapter().get_latest_price("AAPL", MarketType.EQUITY)

    assert isinstance(result, AdapterError)
    assert result.kind == AdapterErrorKind.TIMEOUT
    assert result.message == "slow"


def test_yahoo_chart_maps_wrapped_body_read_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    class SlowBody:
        def stream(self, _chunk_size: int, *, decode_content: bool) -> NoReturn:
            raise ReadTimeoutError(None, "https://query2.finance.yahoo.com", "slow body")

    def get(url: str, **_kwargs: object) -> Response:
        response = Response()
        response.url = url
        response.status_code = 200
        response.raw = SlowBody()
        _ = response.content  # Requests reads and wraps errors from the body before returning.
        return response

    monkeypatch.setattr(data_source_proxy.requests, "get", get)

    result = YFinanceAdapter().get_latest_price("AAPL", MarketType.EQUITY)

    assert isinstance(result, AdapterError)
    assert result.kind == AdapterErrorKind.TIMEOUT


def test_binance_usd_m_adapter_prefers_mark_price_and_uses_usd_m_client():
    # Given: separate USD-M and COIN-M fake clients expose different routes.
    usd_client = FakeBinanceClient(
        mark_payload={"symbol": "BTCUSDT", "markPrice": "60321.42", "time": 1},
    )
    coin_client = FakeBinanceClient(mark_payload={"symbol": "BTCUSD_PERP", "markPrice": "60320"})
    adapter = BinanceFuturesAdapter(usd_m_client=usd_client, coin_m_client=coin_client)

    # When: a USD-M latest price is requested.
    result = adapter.get_latest_price("BTCUSDT", MarketType.USD_M_FUTURES)

    # Then: mark price is preferred and only the USD-M route is used.
    assert isinstance(result, PriceResult)
    assert result.source == Provider.BINANCE
    assert result.market_type == MarketType.USD_M_FUTURES
    assert result.symbol == "BTCUSDT"
    assert result.price == Decimal("60321.42")
    assert result.raw_metadata == {"path": "mark_price.markPrice", "raw_price": "60321.42"}
    assert usd_client.mark_calls == ["BTCUSDT"]
    assert coin_client.mark_calls == []


def test_binance_coin_m_adapter_uses_coin_m_route_for_perpetual_symbol():
    # Given: a COIN-M representative symbol has a mark price on the COIN-M client.
    usd_client = FakeBinanceClient(mark_payload={"symbol": "BTCUSDT", "markPrice": "1"})
    coin_client = FakeBinanceClient(mark_payload={"symbol": "BTCUSD_PERP", "markPrice": "60319.5"})
    adapter = BinanceFuturesAdapter(usd_m_client=usd_client, coin_m_client=coin_client)

    # When: a COIN-M latest price is requested.
    result = adapter.get_latest_price("BTCUSD_PERP", MarketType.COIN_M_FUTURES)

    # Then: only the COIN-M route is used for BTCUSD_PERP.
    assert isinstance(result, PriceResult)
    assert result.market_type == MarketType.COIN_M_FUTURES
    assert result.symbol == "BTCUSD_PERP"
    assert result.price == Decimal("60319.5")
    assert coin_client.mark_calls == ["BTCUSD_PERP"]
    assert usd_client.mark_calls == []


def test_binance_adapter_falls_back_to_latest_ticker_price_when_mark_absent():
    # Given: Binance mark price payload lacks markPrice but latest ticker price is available.
    client = FakeBinanceClient(
        mark_payload={"symbol": "BTCUSDT"},
        ticker_payload={"symbol": "BTCUSDT", "price": "60322.01"},
    )
    adapter = BinanceFuturesAdapter(usd_m_client=client, coin_m_client=FakeBinanceClient())

    # When: a USD-M latest price is requested.
    result = adapter.get_latest_price("BTCUSDT", MarketType.USD_M_FUTURES)

    # Then: latest ticker price is a fallback after mark-price preference.
    assert isinstance(result, PriceResult)
    assert result.price == Decimal("60322.01")
    assert result.raw_metadata == {"path": "ticker_price.price", "raw_price": "60322.01"}
    assert client.mark_calls == ["BTCUSDT"]
    assert client.ticker_calls == ["BTCUSDT"]


def test_binance_adapter_maps_rate_limit_response_to_typed_error():
    # Given: the provider client raises an HTTP-429-like exception.
    client = FakeBinanceClient(mark_payload=RateLimitedProviderError("too many requests"))
    adapter = BinanceFuturesAdapter(usd_m_client=client, coin_m_client=FakeBinanceClient())

    # When: the latest price is requested.
    result = adapter.get_latest_price("BTCUSDT", MarketType.USD_M_FUTURES)

    # Then: HTTP 429/rate-limit mapping is explicit.
    assert isinstance(result, AdapterError)
    assert result.kind == AdapterErrorKind.RATE_LIMITED
    assert result.message == "too many requests"


def test_binance_adapter_returns_malformed_price_error_for_bad_decimal_string():
    # Given: Binance returns a non-decimal mark price.
    client = FakeBinanceClient(mark_payload={"symbol": "BTCUSDT", "markPrice": "NaNish"})
    adapter = BinanceFuturesAdapter(usd_m_client=client, coin_m_client=FakeBinanceClient())

    # When: the latest price is requested.
    result = adapter.get_latest_price("BTCUSDT", MarketType.USD_M_FUTURES)

    # Then: Decimal string parsing rejects malformed exchange data.
    assert isinstance(result, AdapterError)
    assert result.kind == AdapterErrorKind.MALFORMED_PRICE
    assert result.raw_metadata == {"path": "mark_price.markPrice", "raw_price": "NaNish"}


def test_hyperliquid_adapter_looks_up_all_mids_coin_and_parses_decimal_string():
    # Given: Hyperliquid all_mids returns string prices keyed by coin.
    info = FakeHyperliquidInfo({"BTC": "60324.125", "ETH": "3400.1"})
    adapter = HyperliquidAdapter(info_client=info)

    # When: BTC latest price is requested.
    result = adapter.get_latest_price("BTC", MarketType.PERPETUAL)

    # Then: all_mids lookup returns a Decimal-safe perpetual price.
    assert isinstance(result, PriceResult)
    assert result.source == Provider.HYPERLIQUID
    assert result.market_type == MarketType.PERPETUAL
    assert result.symbol == "BTC"
    assert result.price == Decimal("60324.125")
    assert result.raw_metadata == {"path": "all_mids.BTC", "raw_price": "60324.125"}
    assert info.calls == [""]


def test_hyperliquid_adapter_looks_up_dex_prefixed_hip3_symbols():
    # Given: a HIP-3 contract deployed under trade.xyz uses a dex-prefixed coin.
    info = FakeHyperliquidInfo(
        {"BTC": "60324.125"},
        dex_mids={"xyz": {"xyz:CRCL": "63.31"}},
    )
    adapter = HyperliquidAdapter(info_client=info)

    # When: the dex-prefixed latest price is requested.
    result = adapter.get_latest_price("xyz:CRCL", MarketType.PERPETUAL)

    # Then: the adapter routes to that DEX and preserves the lowercase dex prefix.
    assert isinstance(result, PriceResult)
    assert result.symbol == "xyz:CRCL"
    assert result.price == Decimal("63.31")
    assert result.raw_metadata == {"path": "all_mids.xyz.xyz:CRCL", "raw_price": "63.31"}
    assert info.calls == ["xyz"]


def test_hyperliquid_adapter_returns_missing_symbol_for_absent_coin():
    # Given: Hyperliquid all_mids lacks DOGE.
    adapter = HyperliquidAdapter(info_client=FakeHyperliquidInfo({"BTC": "60324.125"}))

    # When: DOGE latest price is requested.
    result = adapter.get_latest_price("DOGE", MarketType.PERPETUAL)

    # Then: missing symbol is typed rather than raising KeyError.
    assert isinstance(result, AdapterError)
    assert result.kind == AdapterErrorKind.MISSING_SYMBOL
    assert result.symbol == "DOGE"


def test_hyperliquid_adapter_maps_provider_errors_to_typed_error():
    # Given: Hyperliquid SDK raises a provider exception.
    adapter = HyperliquidAdapter(info_client=FakeHyperliquidInfo(RuntimeError("sdk unavailable")))

    # When: BTC latest price is requested.
    result = adapter.get_latest_price("BTC", MarketType.PERPETUAL)

    # Then: future scheduler callers receive a typed provider error.
    assert isinstance(result, AdapterError)
    assert result.kind == AdapterErrorKind.PROVIDER_ERROR
    assert result.message == "sdk unavailable"


def test_hyperliquid_initialization_is_lazy_and_recovers_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: list[None] = []

    def create_client() -> FakeHyperliquidInfo:
        attempts.append(None)
        if len(attempts) == 1:
            raise TimeoutError("metadata request timed out")
        return FakeHyperliquidInfo({"BTC": "42.5"})

    monkeypatch.setattr(adapters, "default_hyperliquid_info_client", create_client)
    adapter = HyperliquidAdapter()
    assert attempts == []
    failure = adapter.get_latest_price("BTC", MarketType.PERPETUAL)
    assert isinstance(failure, AdapterError)
    assert failure.kind == AdapterErrorKind.TIMEOUT
    for _ in range(2):
        result = adapter.get_latest_price("BTC", MarketType.PERPETUAL)
        assert isinstance(result, PriceResult)
        assert result.price == Decimal("42.5")
    assert len(attempts) == 2
