from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient
from requests import Response

from wavemonitor_backend import data_source_proxy, symbol_catalog
from wavemonitor_backend.app import AppRuntime, create_app
from wavemonitor_backend.data_source_proxy import DATA_SOURCE_SOCKS5_PROXY_ENV
from wavemonitor_backend.models import MarketType, Provider
from wavemonitor_backend.settings import Settings
from wavemonitor_backend.symbol_catalog import (
    BINANCE_TIMEOUT_SECONDS,
    DIRECTORY_RETRY_SECONDS,
    DIRECTORY_TTL_SECONDS,
    SymbolCatalog,
    SymbolOption,
    default_binance_futures_clients,
)


class FakeBinanceExchange:
    def __init__(self, symbols: list[str]) -> None:
        self.symbols = symbols
        self.calls = 0

    def exchange_info(self) -> dict[str, object]:
        self.calls += 1
        return {
            "symbols": [
                {"symbol": symbol, "status": "TRADING" if symbol != "HALTED" else "BREAK"}
                for symbol in self.symbols
            ]
        }


class UnavailableBinanceExchange:
    def exchange_info(self) -> dict[str, object]:
        raise RuntimeError("provider unavailable")


class FakeBinanceSdkClient:
    created_with: list[dict[str, object]] = []

    def __init__(self, **kwargs: object) -> None:
        self.created_with.append(kwargs)

    def exchange_info(self) -> dict[str, object]:
        return {"symbols": []}


class FakeHyperliquid:
    def __init__(
        self,
        mids: dict[str, str],
        dexs: list[dict[str, object] | None] | None = None,
        dex_mids: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self._mids = mids
        self._dexs = dexs or []
        self.dex_mids = dex_mids or {}
        self.failed_dexs: set[str] = set()
        self.mids_calls: list[str] = []
        self.dexs_calls = 0

    def all_mids(self, dex: str = "") -> dict[str, str]:
        self.mids_calls.append(dex)
        if dex in self.failed_dexs:
            raise RuntimeError("DEX unavailable")
        if not dex:
            return self._mids
        return self.dex_mids.get(dex, {})

    def perp_dexs(self) -> list[dict[str, object] | None]:
        self.dexs_calls += 1
        return self._dexs


@pytest.mark.parametrize("query", ["btc", " BTC ", "\t bTc\n"])
def test_binance_filters_trading_symbols_and_ranks_prefix_matches(query: str) -> None:
    catalog = SymbolCatalog(
        usd_m_client=FakeBinanceExchange(["ETHUSDT", "BTCUSDT", "HALTED", "WBTCUSDT"]),
    )
    options = catalog.search(Provider.BINANCE, MarketType.USD_M_FUTURES, query)
    assert [option.symbol for option in options] == ["BTCUSDT", "WBTCUSDT"]


def test_binance_falls_back_to_normalized_usd_m_symbol_when_catalog_is_unavailable() -> None:
    catalog = SymbolCatalog(usd_m_client=UnavailableBinanceExchange())

    options = catalog.search(Provider.BINANCE, MarketType.USD_M_FUTURES, "btcusdt")

    assert options == [
        SymbolOption(
            symbol="BTCUSDT",
            label="BTCUSDT",
            provider=Provider.BINANCE,
            market_type=MarketType.USD_M_FUTURES,
        )
    ]


def test_binance_fallback_appends_usdt_for_partial_usd_m_symbol() -> None:
    catalog = SymbolCatalog(usd_m_client=UnavailableBinanceExchange())

    options = catalog.search(Provider.BINANCE, MarketType.USD_M_FUTURES, "btc")

    assert options[0].symbol == "BTCUSDT"


def test_binance_fallback_preserves_coin_m_contract_query() -> None:
    catalog = SymbolCatalog(coin_m_client=UnavailableBinanceExchange())

    options = catalog.search(Provider.BINANCE, MarketType.COIN_M_FUTURES, "btcusd_perp")

    assert options[0].symbol == "BTCUSD_PERP"


def test_app_reuses_only_the_requested_market_directory_until_expiry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from binance import cm_futures, um_futures

    now = 1000.0
    monkeypatch.setattr(symbol_catalog, "monotonic", lambda: now)
    exchange = FakeBinanceExchange(["BTCUSDT", "ETHUSDT"])
    constructions: list[dict[str, object]] = []

    def make_usd_client(**kwargs: object) -> FakeBinanceExchange:
        constructions.append(kwargs)
        return exchange

    def unexpected_client(**_kwargs: object) -> None:
        pytest.fail("An unrelated provider client must not be constructed")

    monkeypatch.setattr(um_futures, "UMFutures", make_usd_client)
    monkeypatch.setattr(cm_futures, "CMFutures", unexpected_client)
    monkeypatch.setattr(symbol_catalog, "default_hyperliquid_info_client", unexpected_client)
    app = create_app(AppRuntime(settings=Settings(), database_url=f"sqlite:///{tmp_path}/app.db"))
    with TestClient(app) as client:

        def lookup(query: str) -> list[str]:
            response = client.get(
                "/api/symbols/query",
                params={"provider": "binance", "market_type": "usd_m_futures", "q": query},
            )
            assert response.status_code == 200
            return [option["symbol"] for option in response.json()["options"]]

        assert constructions == []
        assert lookup("btc") == ["BTCUSDT"]
        exchange.symbols = ["AAVEUSDT"]
        assert lookup("eth") == ["ETHUSDT"]
        assert lookup("aave") == []  # A cached directory miss is not a provider failure.
        assert exchange.calls == 1

        now += DIRECTORY_TTL_SECONDS
        assert lookup("aave") == ["AAVEUSDT"]
        assert exchange.calls == 2
        assert len(constructions) == 1


@pytest.mark.parametrize("fails", [False, True])
def test_concurrent_searches_share_even_a_failed_refresh_without_blocking_other_markets(
    fails: bool,
) -> None:
    started = Event()
    release = Event()
    second_search_started = Event()
    calls: list[None] = []

    class BlockingExchange:
        def exchange_info(self) -> dict[str, object]:
            calls.append(None)
            started.set()
            assert release.wait(timeout=5)
            if fails:
                raise RuntimeError("directory unavailable")
            return FakeBinanceExchange(["BTCUSDT", "ETHUSDT"]).exchange_info()

    catalog = SymbolCatalog(
        usd_m_client=BlockingExchange(),
        coin_m_client=FakeBinanceExchange(["BTCUSD_PERP"]),
    )

    def second_search() -> list[SymbolOption]:
        second_search_started.set()
        return catalog.search(Provider.BINANCE, MarketType.USD_M_FUTURES, "eth")

    with ThreadPoolExecutor(max_workers=3) as workers:
        first = workers.submit(catalog.search, Provider.BINANCE, MarketType.USD_M_FUTURES, "btc")
        try:
            assert started.wait(timeout=5)
            second = workers.submit(second_search)
            assert second_search_started.wait(timeout=5)
            coin_m = workers.submit(
                catalog.search, Provider.BINANCE, MarketType.COIN_M_FUTURES, "btc"
            )
            assert [option.symbol for option in coin_m.result(timeout=5)] == ["BTCUSD_PERP"]
            assert not second.done()
        finally:
            release.set()
        assert [option.symbol for option in first.result(timeout=5)] == ["BTCUSDT"]
        assert [option.symbol for option in second.result(timeout=5)] == ["ETHUSDT"]
    assert calls == [None]


def test_default_binance_clients_do_not_set_empty_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from binance import cm_futures, um_futures

    FakeBinanceSdkClient.created_with.clear()
    monkeypatch.delenv(DATA_SOURCE_SOCKS5_PROXY_ENV, raising=False)
    monkeypatch.setattr(um_futures, "UMFutures", FakeBinanceSdkClient)
    monkeypatch.setattr(cm_futures, "CMFutures", FakeBinanceSdkClient)

    default_binance_futures_clients()

    assert FakeBinanceSdkClient.created_with == [
        {"timeout": BINANCE_TIMEOUT_SECONDS},
        {"timeout": BINANCE_TIMEOUT_SECONDS},
    ]


def test_default_binance_clients_use_data_source_socks5_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from binance import cm_futures, um_futures

    FakeBinanceSdkClient.created_with.clear()
    monkeypatch.setenv(DATA_SOURCE_SOCKS5_PROXY_ENV, " socks5h://proxy.internal:1080 ")
    monkeypatch.setattr(um_futures, "UMFutures", FakeBinanceSdkClient)
    monkeypatch.setattr(cm_futures, "CMFutures", FakeBinanceSdkClient)

    default_binance_futures_clients()

    expected = {
        "timeout": BINANCE_TIMEOUT_SECONDS,
        "proxies": {
            "http": "socks5h://proxy.internal:1080",
            "https": "socks5h://proxy.internal:1080",
        },
    }
    assert FakeBinanceSdkClient.created_with == [expected, expected]


def test_hyperliquid_searches_all_mids() -> None:
    catalog = SymbolCatalog(hyperliquid_client=FakeHyperliquid({"BTC": "1", "ETH": "2"}))
    options = catalog.search(Provider.HYPERLIQUID, MarketType.PERPETUAL, "bt")
    assert options == [
        SymbolOption(
            symbol="BTC",
            label="BTC",
            provider=Provider.HYPERLIQUID,
            market_type=MarketType.PERPETUAL,
        )
    ]


def test_hyperliquid_searches_hip3_stock_contract_dexs() -> None:
    catalog = SymbolCatalog(
        hyperliquid_client=FakeHyperliquid(
            {"BTC": "1"},
            dexs=[{"name": "hip3-stocks"}],
            dex_mids={"hip3-stocks": {"hip3-stocks:AAPL": "1", "hip3-stocks:TSLA": "2"}},
        )
    )
    options = catalog.search(Provider.HYPERLIQUID, MarketType.PERPETUAL, "aa")
    assert options == [
        SymbolOption(
            symbol="hip3-stocks:AAPL",
            label="hip3-stocks:AAPL",
            provider=Provider.HYPERLIQUID,
            market_type=MarketType.PERPETUAL,
        )
    ]


def test_hyperliquid_searches_trade_xyz_assets_from_perp_dex_metadata() -> None:
    catalog = SymbolCatalog(
        hyperliquid_client=FakeHyperliquid(
            {"BTC": "1"},
            dexs=[
                None,
                {
                    "name": "xyz",
                    "fullName": "XYZ",
                    "assetToStreamingOiCap": [
                        ["xyz:AAPL", "100000000.0"],
                        ["xyz:CRCL", "100000000.0"],
                    ],
                },
            ],
        )
    )
    options = catalog.search(Provider.HYPERLIQUID, MarketType.PERPETUAL, "crcl")
    assert options == [
        SymbolOption(
            symbol="xyz:CRCL",
            label="xyz:CRCL",
            provider=Provider.HYPERLIQUID,
            market_type=MarketType.PERPETUAL,
        )
    ]


def test_hyperliquid_reuses_partial_directory_and_retries_after_short_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 1000.0
    monkeypatch.setattr(symbol_catalog, "monotonic", lambda: clock)
    client = FakeHyperliquid(
        {"BTC": "1"},
        dexs=[{"name": "xyz", "assetToStreamingOiCap": [["xyz:AAPL", "1000"]]}],
        dex_mids={"xyz": {"xyz:TSLA": "2"}},
    )
    client.failed_dexs.add("xyz")
    catalog = SymbolCatalog(hyperliquid_client=client)

    def search(query: str) -> list[str]:
        return [
            option.symbol
            for option in catalog.search(Provider.HYPERLIQUID, MarketType.PERPETUAL, query)
        ]

    assert search("btc") == ["BTC"]
    assert search("aapl") == ["xyz:AAPL"]
    client.failed_dexs.clear()
    assert search("tsla") == []
    assert client.mids_calls == ["", "xyz"]
    assert client.dexs_calls == 1

    clock += DIRECTORY_RETRY_SECONDS
    assert search("tsla") == ["xyz:TSLA"]
    clock += DIRECTORY_TTL_SECONDS - 1
    assert search("btc") == ["BTC"]
    assert client.mids_calls == ["", "xyz", "", "xyz"]
    assert client.dexs_calls == 2


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, b"not-json", []),
        (200, b'{"quotes": {}}', []),
        (429, b'{}', []),
        (
            200,
            json.dumps(
                {
                    "quotes": [
                        {"symbol": " aapl ", "shortname": "Apple Inc.", "longname": "Apple"},
                        {"symbol": "APC.F", "longname": "Apple Inc."},
                        {"symbol": "AAPB", "shortname": 42},
                        {"symbol": " "},
                        {"symbol": 123},
                        None,
                        {"shortname": "No symbol"},
                    ]
                }
            ).encode(),
            [("AAPL", "AAPL — Apple Inc."), ("APC.F", "APC.F — Apple Inc."), ("AAPB", "AAPB")],
        ),
    ],
)
def test_yahoo_search_parses_quotes_without_touching_exchange_clients(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: bytes,
    expected: list[tuple[str, str]],
) -> None:
    calls: list[str] = []

    def get(url: str, **kwargs: object) -> Response:
        calls.append(url)
        assert kwargs["params"] == {
            "q": "APPLE INC.",
            "quotesCount": 25,
            "quotesQueryId": "tss_match_phrase_query",
            "enableFuzzyQuery": "false",
            "newsCount": 0,
            "listsCount": 0,
            "recommendedCount": 0,
            "enableCb": "false",
        }
        response = Response()
        response.url = url
        response.status_code = status
        response._content = body
        return response

    def unexpected_client(*_args: object) -> None:
        pytest.fail("Yahoo search must not create an exchange client")

    monkeypatch.setattr(data_source_proxy.requests, "get", get)
    monkeypatch.setattr(symbol_catalog, "default_hyperliquid_info_client", unexpected_client)
    monkeypatch.setattr(symbol_catalog, "_default_binance_futures_client", unexpected_client)
    options = SymbolCatalog().search(Provider.YFINANCE, MarketType.EQUITY, " apple inc. ")

    assert calls == ["https://query2.finance.yahoo.com/v1/finance/search"]
    assert options == [
        SymbolOption(symbol, label, Provider.YFINANCE, MarketType.EQUITY)
        for symbol, label in expected
    ]


@pytest.mark.parametrize("query", ["aapl", " AaPl\t", "\u3000aapl\u3000"])
def test_yfinance_uses_injected_search_factory(query: str) -> None:
    def fake_search(query: str, limit: int) -> list[SymbolOption]:
        assert query == "AAPL"
        assert limit == 25
        return [
            SymbolOption(
                symbol="AAPL",
                label="AAPL — Apple Inc.",
                provider=Provider.YFINANCE,
                market_type=MarketType.EQUITY,
            )
        ]

    catalog = SymbolCatalog(yfinance_search=fake_search)
    options = catalog.search(Provider.YFINANCE, MarketType.EQUITY, query)
    assert len(options) == 1
    assert options[0].symbol == "AAPL"


@pytest.mark.parametrize("query", ["", " \t\n", "\u3000"])
def test_blank_query_does_not_call_provider(query: str) -> None:
    def unexpected_search(_query: str, _limit: int) -> list[SymbolOption]:
        pytest.fail("A blank query must not call the provider")

    catalog = SymbolCatalog(yfinance_search=unexpected_search)
    assert catalog.search(Provider.YFINANCE, MarketType.EQUITY, query) == []
