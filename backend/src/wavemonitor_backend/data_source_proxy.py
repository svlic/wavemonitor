from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from typing import Final, Protocol

import requests

DATA_SOURCE_SOCKS5_PROXY_ENV: Final[str] = "WAVEMONITOR_SOCKS5_PROXY"
DATA_SOURCE_TIMEOUT_SECONDS: Final[float] = 5.0
_SOCKS5_SCHEMES: Final[tuple[str, ...]] = ("socks5://", "socks5h://")
_YAHOO_FINANCE_URL: Final[str] = "https://query2.finance.yahoo.com"


class ProxySession(Protocol):
    proxies: MutableMapping[str, str]


class HyperliquidInfoClient(Protocol):
    session: ProxySession

    def all_mids(self, dex: str = "") -> dict[str, str]: ...

    def perp_dexs(self) -> list[dict[str, object] | None]: ...


def data_source_socks5_proxy() -> str | None:
    proxy = os.getenv(DATA_SOURCE_SOCKS5_PROXY_ENV, "").strip()
    if not proxy:
        return None
    if not proxy.lower().startswith(_SOCKS5_SCHEMES):
        raise ValueError(
            f"{DATA_SOURCE_SOCKS5_PROXY_ENV} must use a socks5:// or socks5h:// URL"
        )
    return proxy


def proxy_mapping(proxy: str) -> dict[str, str]:
    return {"http": proxy, "https": proxy}


def yahoo_finance_get(path: str, *, params: Mapping[str, str | int]) -> object:
    proxy = data_source_socks5_proxy()
    response = requests.get(
        f"{_YAHOO_FINANCE_URL}{path}",
        params=params,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        proxies=proxy_mapping(proxy) if proxy is not None else None,
        timeout=DATA_SOURCE_TIMEOUT_SECONDS,
        allow_redirects=False,
    )
    response.raise_for_status()
    return response.json()


@contextmanager
def hyperliquid_proxy_environment() -> Iterator[str | None]:
    proxy = data_source_socks5_proxy()
    if proxy is None:
        yield None
        return

    previous = {name: os.environ.get(name) for name in ("ALL_PROXY", "all_proxy")}
    os.environ.update({name: proxy for name in previous})
    try:
        yield proxy
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def default_hyperliquid_info_client() -> HyperliquidInfoClient:
    from hyperliquid.info import Info

    with hyperliquid_proxy_environment() as proxy:
        client = Info(skip_ws=True, timeout=DATA_SOURCE_TIMEOUT_SECONDS)
    if proxy is not None:
        client.session.proxies.update(proxy_mapping(proxy))
    return client
