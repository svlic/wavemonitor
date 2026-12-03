from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Final, Protocol

from wavemonitor_backend.adapters import BinanceFuturesClient, HyperliquidInfoClient
from wavemonitor_backend.data_source_proxy import (
    data_source_socks5_proxy,
    default_hyperliquid_info_client,
    proxy_mapping,
    yahoo_finance_get,
)
from wavemonitor_backend.models import MarketType, Provider

SYMBOL_QUERY_MAX_RESULTS: Final[int] = 25
BINANCE_TIMEOUT_SECONDS: Final[int] = 5
DIRECTORY_TTL_SECONDS: Final[float] = 300.0
DIRECTORY_RETRY_SECONDS: Final[float] = 15.0

DirectorySnapshot = tuple[tuple[str, ...] | None, bool]


@dataclass(frozen=True, slots=True)
class SymbolOption:
    symbol: str
    label: str
    provider: Provider
    market_type: MarketType


class BinanceExchangeListing(BinanceFuturesClient, Protocol):
    def exchange_info(self) -> dict[str, object]: ...


YFinanceSearchFactory = Callable[[str, int], list[SymbolOption]]


class _MarketDirectory:
    def __init__(self, load: Callable[[], DirectorySnapshot]) -> None:
        self._load = load
        self._lock = Lock()
        self._expires_at = float("-inf")
        self._symbols: tuple[str, ...] | None = None

    def symbols(self) -> tuple[str, ...] | None:
        # One in-flight refresh per market, even when the provider is unavailable.
        with self._lock:
            if monotonic() >= self._expires_at:
                self._symbols, complete = self._load()
                ttl = DIRECTORY_TTL_SECONDS if complete else DIRECTORY_RETRY_SECONDS
                self._expires_at = monotonic() + ttl
            return self._symbols


def _rank_key(symbol: str, query: str) -> tuple[int, str]:
    upper = symbol.upper()
    if upper.startswith(query):
        return (0, upper)
    if upper.endswith(query):
        return (1, upper)
    return (2, upper)


def _filter_symbols(
    symbols: Iterable[str],
    *,
    query: str,
    provider: Provider,
    market_type: MarketType,
    limit: int,
) -> list[SymbolOption]:
    matches = list({symbol for symbol in symbols if query in symbol.upper()})
    matches.sort(key=lambda symbol: _rank_key(symbol, query))
    return [
        SymbolOption(symbol=symbol, label=symbol, provider=provider, market_type=market_type)
        for symbol in matches[:limit]
    ]


def _binance_trading_symbols(payload: object) -> tuple[str, ...] | None:
    raw_symbols = payload.get("symbols") if isinstance(payload, dict) else None
    if not isinstance(raw_symbols, list):
        return None
    symbols: list[str] = []
    for entry in raw_symbols:
        if not isinstance(entry, dict):
            continue
        if entry.get("status") != "TRADING":
            continue
        symbol = entry.get("symbol")
        if isinstance(symbol, str) and symbol:
            symbols.append(symbol)
    return tuple(symbols)


def _binance_fallback_option(
    query: str,
    *,
    provider: Provider,
    market_type: MarketType,
) -> list[SymbolOption]:
    symbol = query
    if market_type is MarketType.USD_M_FUTURES and not symbol.endswith("USDT"):
        symbol = f"{symbol}USDT"
    return [
        SymbolOption(
            symbol=symbol,
            label=symbol,
            provider=provider,
            market_type=market_type,
        )
    ]


class SymbolCatalog:
    def __init__(
        self,
        *,
        usd_m_client: BinanceExchangeListing | None = None,
        coin_m_client: BinanceExchangeListing | None = None,
        hyperliquid_client: HyperliquidInfoClient | None = None,
        yfinance_search: YFinanceSearchFactory | None = None,
    ) -> None:
        self._binance_clients = {
            MarketType.USD_M_FUTURES: usd_m_client,
            MarketType.COIN_M_FUTURES: coin_m_client,
        }
        self._hyperliquid_client = hyperliquid_client
        self._yfinance_search = yfinance_search or _default_yfinance_search
        self._directories = {
            (Provider.BINANCE, MarketType.USD_M_FUTURES): _MarketDirectory(
                lambda: self._load_binance_symbols(MarketType.USD_M_FUTURES)
            ),
            (Provider.BINANCE, MarketType.COIN_M_FUTURES): _MarketDirectory(
                lambda: self._load_binance_symbols(MarketType.COIN_M_FUTURES)
            ),
            (Provider.HYPERLIQUID, MarketType.PERPETUAL): _MarketDirectory(
                self._load_hyperliquid_symbols
            ),
        }

    def search(self, provider: Provider, market_type: MarketType, query: str) -> list[SymbolOption]:
        normalized = query.strip().upper()
        if not normalized:
            return []
        key = (provider, market_type)
        if key == (Provider.YFINANCE, MarketType.EQUITY):
            return self._yfinance_search(normalized, SYMBOL_QUERY_MAX_RESULTS)
        directory = self._directories.get(key)
        if directory is None:
            return []
        symbols = directory.symbols()
        if symbols is None:
            if provider is Provider.BINANCE:
                return _binance_fallback_option(
                    normalized, provider=provider, market_type=market_type
                )
            return []
        return _filter_symbols(
            symbols,
            query=normalized,
            provider=provider,
            market_type=market_type,
            limit=SYMBOL_QUERY_MAX_RESULTS,
        )

    def _load_binance_symbols(self, market_type: MarketType) -> DirectorySnapshot:
        try:
            client = self._binance_clients[market_type]
            if client is None:
                client = _default_binance_futures_client(market_type)
                self._binance_clients[market_type] = client
            symbols = _binance_trading_symbols(client.exchange_info())
        except Exception:
            return None, False
        return symbols, symbols is not None

    def _load_hyperliquid_symbols(self) -> DirectorySnapshot:
        try:
            if self._hyperliquid_client is None:
                self._hyperliquid_client = default_hyperliquid_info_client()
            client = self._hyperliquid_client
        except Exception:
            return None, False

        complete = True
        try:
            dexs = client.perp_dexs()
        except Exception:
            dexs = None
        if not isinstance(dexs, list):
            complete = False
            dexs = []

        symbols: list[str] = []
        names = {""}
        for dex in dexs:
            if not isinstance(dex, dict):
                continue
            name = dex.get("name")
            if isinstance(name, str) and name:
                names.add(name)
            symbols.extend(_hyperliquid_dex_assets(dex))
        for name in sorted(names):
            try:
                mids = client.all_mids(name)
            except Exception:
                complete = False
                continue
            if not isinstance(mids, dict) or "error" in mids:
                complete = False
                continue
            symbols.extend(symbol for symbol in mids if isinstance(symbol, str) and symbol)
        return tuple(symbols), complete


def _hyperliquid_dex_assets(dex: dict[str, object]) -> list[str]:
    assets: list[str] = []
    for key in ("assetToStreamingOiCap", "assetToFundingMultiplier", "assetToFundingInterestRate"):
        entries = dex.get(key)
        if not isinstance(entries, list):
            continue
        assets.extend(_hyperliquid_asset_names(entries))
    return assets


def _hyperliquid_asset_names(entries: list[object]) -> list[str]:
    names: list[str] = []
    for entry in entries:
        if not isinstance(entry, list) or not entry:
            continue
        asset = entry[0]
        if isinstance(asset, str) and asset:
            names.append(asset)
    return names


def _default_yfinance_search(query: str, limit: int) -> list[SymbolOption]:
    try:
        payload = yahoo_finance_get(
            "/v1/finance/search",
            params={
                "q": query,
                "quotesCount": limit,
                "quotesQueryId": "tss_match_phrase_query",
                "enableFuzzyQuery": "false",
                "newsCount": 0,
                "listsCount": 0,
                "recommendedCount": 0,
                "enableCb": "false",
            },
        )
    except Exception:
        return []
    quotes = payload.get("quotes") if isinstance(payload, dict) else None
    if not isinstance(quotes, list):
        return []
    options: list[SymbolOption] = []
    for quote in quotes:
        if not isinstance(quote, dict):
            continue
        symbol = quote.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            continue
        symbol = symbol.strip().upper()
        label = quote.get("shortname") or quote.get("longname") or symbol
        if not isinstance(label, str):
            label = symbol
        options.append(
            SymbolOption(
                symbol=symbol,
                label=f"{symbol} — {label}" if label != symbol else symbol,
                provider=Provider.YFINANCE,
                market_type=MarketType.EQUITY,
            )
        )
    return options[:limit]


def _default_binance_futures_client(market_type: MarketType) -> BinanceExchangeListing:
    kwargs: dict[str, object] = {"timeout": BINANCE_TIMEOUT_SECONDS}
    socks5_proxy = data_source_socks5_proxy()
    if socks5_proxy is not None:
        kwargs["proxies"] = proxy_mapping(socks5_proxy)
    if market_type is MarketType.USD_M_FUTURES:
        from binance.um_futures import UMFutures

        return UMFutures(**kwargs)
    from binance.cm_futures import CMFutures

    return CMFutures(**kwargs)


def default_binance_futures_clients() -> tuple[BinanceExchangeListing, BinanceExchangeListing]:
    return (
        _default_binance_futures_client(MarketType.USD_M_FUTURES),
        _default_binance_futures_client(MarketType.COIN_M_FUTURES),
    )
