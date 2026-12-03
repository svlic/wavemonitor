from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from requests import Response

from wavemonitor_backend import data_source_proxy
from wavemonitor_backend.data_source_proxy import (
    DATA_SOURCE_SOCKS5_PROXY_ENV,
    data_source_socks5_proxy,
    default_hyperliquid_info_client,
    yahoo_finance_get,
)


def test_proxy_rejects_non_socks5_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DATA_SOURCE_SOCKS5_PROXY_ENV, "http://proxy.internal:8080")

    with pytest.raises(ValueError, match="must use a socks5:// or socks5h:// URL"):
        data_source_socks5_proxy()


@pytest.mark.parametrize("proxy", [None, "socks5://proxy:1080", "socks5h://proxy:1080"])
def test_yahoo_finance_uses_bounded_request_and_optional_socks5_proxy(
    monkeypatch: pytest.MonkeyPatch,
    proxy: str | None,
) -> None:
    if proxy is None:
        monkeypatch.delenv(DATA_SOURCE_SOCKS5_PROXY_ENV, raising=False)
    else:
        monkeypatch.setenv(DATA_SOURCE_SOCKS5_PROXY_ENV, f" {proxy} ")
    params = {"q": "AAPL", "quotesCount": 25}

    def get(url: str, **kwargs: object) -> Response:
        assert url == "https://query2.finance.yahoo.com/v1/finance/search"
        assert kwargs["params"] == params
        assert kwargs["timeout"] == 5.0
        assert kwargs["proxies"] == ({"http": proxy, "https": proxy} if proxy else None)
        assert kwargs["allow_redirects"] is False
        response = Response()
        response.status_code = 200
        response._content = b'{"quotes": []}'
        return response

    monkeypatch.setattr(data_source_proxy.requests, "get", get)
    assert yahoo_finance_get("/v1/finance/search", params=params) == {"quotes": []}


def test_hyperliquid_uses_proxy_during_construction_and_for_rest_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hyperliquid import info

    observed: dict[str, object] = {}

    class FakeInfo:
        def __init__(self, *, skip_ws: bool, timeout: float) -> None:
            observed["skip_ws"] = skip_ws
            observed["timeout"] = timeout
            observed["constructor_proxy"] = os.environ.get("ALL_PROXY")
            self.session = SimpleNamespace(proxies={})

        def all_mids(self, dex: str = "") -> dict[str, str]:
            return {}

        def perp_dexs(self) -> list[dict[str, object] | None]:
            return []

    lower_proxy_env = "all_proxy"
    monkeypatch.setenv(DATA_SOURCE_SOCKS5_PROXY_ENV, "socks5://proxy.internal:1080")
    monkeypatch.setenv("ALL_PROXY", "http://existing.internal:8080")
    monkeypatch.setenv(lower_proxy_env, "http://existing-lower.internal:8080")
    monkeypatch.setattr(info, "Info", FakeInfo)

    client = default_hyperliquid_info_client()

    assert observed == {
        "skip_ws": True,
        "timeout": 5.0,
        "constructor_proxy": "socks5://proxy.internal:1080",
    }
    assert client.session.proxies == {
        "http": "socks5://proxy.internal:1080",
        "https": "socks5://proxy.internal:1080",
    }
    assert os.environ["ALL_PROXY"] == "http://existing.internal:8080"
    assert os.environ[lower_proxy_env] == "http://existing-lower.internal:8080"
