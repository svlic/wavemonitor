from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from threading import Thread
from typing import Final, Protocol, TypeAlias, assert_never

from sqlmodel import Session

from wavemonitor_backend.adapters import (
    AdapterError,
    AdapterErrorKind,
    HyperliquidAdapter,
    PriceAdapterResult,
    PriceResult,
    hyperliquid_dex,
)
from wavemonitor_backend.db import enabled_sources
from wavemonitor_backend.latest_prices import LatestPriceStore
from wavemonitor_backend.models import (
    Instrument,
    MarketType,
    Provider,
    SourceMapping,
)
from wavemonitor_backend.notifier import (
    MessageKind,
    TelegramAlert,
    TelegramSendResult,
    message_for_kind,
)
from wavemonitor_backend.rule_persistence import evaluate_and_persist_rules, require_id
from wavemonitor_backend.telegram_delivery import record_telegram_delivery

SOURCE_ERROR_MAX_LENGTH: Final[int] = 500


class PollingPriceAdapter(Protocol):
    def get_latest_price(self, symbol: str, market_type: MarketType) -> PriceAdapterResult: ...


class AlertNotifier(Protocol):
    def send_text(self, text: str) -> TelegramSendResult | None: ...


Clock: TypeAlias = Callable[[], datetime]


@dataclass(frozen=True, slots=True)
class RuntimeMetrics:
    scheduler_ready: bool
    providers_ready: bool
    enabled_sources: int
    polled_sources: int
    observations_written: int
    source_errors: int
    alert_events_created: int
    telegram_deliveries_attempted: int
    last_tick_started_at: datetime | None
    last_tick_finished_at: datetime | None


class RuntimeMetricsStore:
    def __init__(self) -> None:
        self._metrics = RuntimeMetrics(
            scheduler_ready=False,
            providers_ready=False,
            enabled_sources=0,
            polled_sources=0,
            observations_written=0,
            source_errors=0,
            alert_events_created=0,
            telegram_deliveries_attempted=0,
            last_tick_started_at=None,
            last_tick_finished_at=None,
        )

    @property
    def metrics(self) -> RuntimeMetrics:
        return self._metrics

    def update(self, metrics: RuntimeMetrics) -> None:
        self._metrics = metrics


class AdapterRegistry:
    def __init__(
        self,
        adapters: Mapping[tuple[Provider, MarketType], PollingPriceAdapter],
        *,
        poll_timeout_seconds: float = 20.0,
    ) -> None:
        self._adapters = dict(adapters)
        self._poll_timeout_seconds = poll_timeout_seconds
        self._inflight: dict[Provider, Future[dict[str, PriceAdapterResult]]] = {}

    def poll_sources(self, sources: Iterable[SourceMapping]) -> Iterator[PriceAdapterResult]:
        self._inflight = {
            provider: future for provider, future in self._inflight.items() if not future.done()
        }
        keys: list[tuple[Provider, MarketType, str, str]] = []
        groups: dict[tuple[Provider, MarketType, str], set[str]] = {}
        for source in sources:
            provider, market_type, symbol = source.provider, source.market_type, source.symbol
            adapter = self._adapters.get((provider, market_type))
            group = hyperliquid_dex(symbol) if isinstance(adapter, HyperliquidAdapter) else symbol
            keys.append((provider, market_type, group, symbol))
            groups.setdefault((provider, market_type, group), set()).add(symbol)

        results: dict[tuple[Provider, MarketType, str], dict[str, PriceAdapterResult]] = {}
        for provider, market_type, group, symbol in keys:
            key = (provider, market_type, group)
            if key not in results:
                results[key] = self._poll_group(provider, market_type, group, tuple(groups[key]))
            yield results[key][symbol]

    def _poll_group(
        self, provider: Provider, market_type: MarketType, group: str, symbols: tuple[str, ...]
    ) -> dict[str, PriceAdapterResult]:
        def errors(kind: AdapterErrorKind, message: str) -> dict[str, PriceAdapterResult]:
            return {
                symbol: AdapterError(provider, market_type, symbol, kind, message, {})
                for symbol in symbols
            }

        adapter = self._adapters.get((provider, market_type))
        if adapter is None:
            return errors(
                AdapterErrorKind.PROVIDER_ERROR, "No price adapter is registered for source mapping"
            )
        # The scheduler is the sole caller. Keep at most one SDK call per provider,
        # including after a timeout: abandoning an unkillable thread must not leak
        # more threads every tick or concurrently reuse the provider's HTTP client.
        previous = self._inflight.get(provider)
        if previous is not None and not previous.done():
            return errors(
                AdapterErrorKind.TIMEOUT,
                "Previous provider request is still running; skipping until it finishes",
            )
        future: Future[dict[str, PriceAdapterResult]] = Future()
        self._inflight[provider] = future

        def fetch() -> None:
            try:
                if isinstance(adapter, HyperliquidAdapter):
                    future.set_result(adapter.get_latest_prices(group, symbols))
                else:
                    symbol = symbols[0]
                    future.set_result({symbol: adapter.get_latest_price(symbol, market_type)})
            except Exception as exc:
                future.set_exception(exc)

        Thread(target=fetch, name=f"price-{provider.value}", daemon=True).start()
        try:
            return future.result(timeout=self._poll_timeout_seconds)
        except Exception as exc:
            return errors(
                AdapterErrorKind.TIMEOUT if isinstance(exc, TimeoutError)
                else AdapterErrorKind.PROVIDER_ERROR,
                str(exc) or f"Provider request exceeded {self._poll_timeout_seconds:g}s",
            )
        finally:
            if future.done():
                self._inflight.pop(provider)


class MonitoringScheduler:
    def __init__(
        self,
        poller: AdapterRegistry,
        notifier: AlertNotifier,
        *,
        clock: Clock | None = None,
        metrics_store: RuntimeMetricsStore | None = None,
        price_store: LatestPriceStore | None = None,
    ) -> None:
        self._poller = poller
        self._notifier = notifier
        self._clock = clock or utc_now
        self._metrics_store = metrics_store or RuntimeMetricsStore()
        self._price_store = price_store or LatestPriceStore()

    @property
    def metrics(self) -> RuntimeMetrics:
        return self._metrics_store.metrics

    @property
    def price_store(self) -> LatestPriceStore:
        return self._price_store

    def run_tick(self, session: Session) -> RuntimeMetrics:
        started_at = self._clock()
        sources = enabled_sources(session)
        counts = TickCounts(enabled_sources=len(sources))
        results = self._poller.poll_sources(source for _, source in sources)
        for (instrument, source), result in zip(sources, results, strict=True):
            counts = self._handle_result(session, instrument, source, result, counts)
        finished_at = self._clock()
        metrics = RuntimeMetrics(
            scheduler_ready=True,
            providers_ready=counts.providers_ready,
            enabled_sources=counts.enabled_sources,
            polled_sources=counts.polled_sources,
            observations_written=counts.observations_written,
            source_errors=counts.source_errors,
            alert_events_created=counts.alert_events_created,
            telegram_deliveries_attempted=counts.telegram_deliveries_attempted,
            last_tick_started_at=started_at,
            last_tick_finished_at=finished_at,
        )
        self._metrics_store.update(metrics)
        return metrics

    def record_tick_failure(self) -> None:
        previous = self._metrics_store.metrics
        self._metrics_store.update(
            replace(
                previous,
                scheduler_ready=False,
                providers_ready=False,
                last_tick_finished_at=self._clock(),
            )
        )

    def _handle_result(
        self,
        session: Session,
        instrument: Instrument,
        source: SourceMapping,
        result: PriceAdapterResult,
        counts: TickCounts,
    ) -> TickCounts:
        match result:
            case PriceResult() as price_result:
                return self._handle_price(session, instrument, source, price_result, counts)
            case AdapterError() as error:
                self._price_store.record_error(
                    require_id(source.id),
                    error=f"{error.kind.value}: {error.message}"[:SOURCE_ERROR_MAX_LENGTH],
                    observed_at=self._clock(),
                )
                return counts.with_error()
            case unreachable:
                assert_never(unreachable)

    def _handle_price(
        self,
        session: Session,
        instrument: Instrument,
        source: SourceMapping,
        result: PriceResult,
        counts: TickCounts,
    ) -> TickCounts:
        self._price_store.record_success(
            require_id(source.id),
            price=result.price,
            observed_at=result.timestamp,
        )
        if not instrument.enabled:
            return counts.with_success(0, 0)
        evaluation = evaluate_and_persist_rules(
            session=session,
            instrument=instrument,
            source_mapping=source,
            price=result.price,
            observed_at=result.timestamp,
        )
        deliveries = 0
        for alert in evaluation.alerts:
            message = message_for_kind(
                MessageKind.ALERT,
                TelegramAlert(
                    instrument=instrument.name,
                    source=source.identity_key,
                    rule=alert.kind,
                    price=alert.price,
                    support=alert.support,
                    resistance=alert.resistance,
                    threshold=alert.threshold,
                    metric=alert.metric,
                    triggered_at=alert.triggered_at,
                    supports=tuple(instrument.supports),
                ),
            )
            send_result = self._notifier.send_text(message)
            if send_result is None:
                continue
            record_telegram_delivery(
                session,
                message_kind=MessageKind.ALERT.value,
                message_text=message,
                result=send_result,
            )
            deliveries += 1
        return counts.with_success(len(evaluation.alerts), deliveries)


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class TickCounts:
    enabled_sources: int
    polled_sources: int = 0
    observations_written: int = 0
    source_errors: int = 0
    alert_events_created: int = 0
    telegram_deliveries_attempted: int = 0

    @property
    def providers_ready(self) -> bool:
        if self.enabled_sources == 0:
            return True
        if self.polled_sources != self.enabled_sources:
            return False
        return self.source_errors == 0

    def with_success(self, alerts: int, deliveries: int) -> TickCounts:
        return replace(
            self,
            polled_sources=self.polled_sources + 1,
            observations_written=self.observations_written + 1,
            alert_events_created=self.alert_events_created + alerts,
            telegram_deliveries_attempted=self.telegram_deliveries_attempted + deliveries,
        )

    def with_error(self) -> TickCounts:
        return replace(
            self,
            polled_sources=self.polled_sources + 1,
            source_errors=self.source_errors + 1,
        )
