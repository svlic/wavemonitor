import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Dashboard } from "../src/pages/dashboard/Dashboard";
import { apiClient } from "../src/api/client";
import type { InstrumentWithMappings } from "../src/api/client";

vi.mock("../src/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api/client")>();
  return {
    ...actual,
    apiClient: {
      getRuntime: vi.fn(),
      getLatestPrices: vi.fn(),
      refreshPrices: vi.fn(),
      getInstruments: vi.fn(),
    },
  };
});

const emptyRuntime = {
  scheduler_ready: true,
  providers_ready: true,
  telegram_ready: false,
  enabled_sources: 0,
  polled_sources: 0,
  observations_written: 0,
  source_errors: 0,
  alert_events_created: 0,
  telegram_deliveries_attempted: 0,
  last_tick_started_at: null,
  last_tick_finished_at: null,
};

describe("Dashboard", () => {
  beforeEach(() => {
    vi.mocked(apiClient.getRuntime).mockClear();
    vi.mocked(apiClient.getLatestPrices).mockClear();
    vi.mocked(apiClient.getInstruments).mockClear();
    vi.mocked(apiClient.refreshPrices).mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("waits for a new polling tick before reading refreshed data", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    vi.mocked(apiClient.getRuntime).mockResolvedValue(emptyRuntime);
    vi.mocked(apiClient.getLatestPrices).mockResolvedValue([]);
    vi.mocked(apiClient.getInstruments).mockResolvedValue([]);
    let finish!: () => void;
    vi.mocked(apiClient.refreshPrices).mockImplementation(() => new Promise<void>((resolve) => {
      finish = resolve;
    }));
    render(<Dashboard />);
    fireEvent.click(await screen.findByRole("button", { name: "刷新数据" }));
    expect(screen.getByRole("button", { name: "刷新中..." })).toBeDisabled();

    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    fireEvent(document, new Event("visibilitychange"));
    visibility.mockReturnValue("visible");
    fireEvent(document, new Event("visibilitychange"));
    await act(async () => vi.advanceTimersByTime(120_000));
    expect(apiClient.getRuntime).toHaveBeenCalledTimes(1);
    expect(apiClient.getLatestPrices).toHaveBeenCalledTimes(1);
    expect(apiClient.getInstruments).toHaveBeenCalledTimes(1);

    vi.mocked(apiClient.getRuntime).mockResolvedValue({ ...emptyRuntime, enabled_sources: 7 });
    await act(async () => finish());
    expect(await screen.findByText("7")).toBeInTheDocument();
    expect(apiClient.getLatestPrices).toHaveBeenCalledTimes(2);
    expect(apiClient.getInstruments).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("button", { name: "刷新数据" })).toBeEnabled();
  });

  it("allows retry after a timeout and continues automatic reloads", async () => {
    vi.mocked(apiClient.getRuntime).mockResolvedValue(emptyRuntime);
    vi.mocked(apiClient.getLatestPrices).mockResolvedValue([]);
    vi.mocked(apiClient.getInstruments).mockResolvedValue([]);
    render(<Dashboard />);
    const button = await screen.findByRole("button", { name: "刷新数据" });
    const timeout = new AbortController();
    vi.spyOn(AbortSignal, "timeout").mockReturnValue(timeout.signal);
    vi.mocked(apiClient.refreshPrices).mockImplementation((signal) => new Promise((_, reject) => {
      signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
    }));
    fireEvent.click(button);
    await act(async () => timeout.abort(new DOMException("Timed out", "TimeoutError")));
    expect(screen.getByRole("alert")).toHaveTextContent("请求超时，请重试。");
    vi.mocked(AbortSignal.timeout).mockRestore();
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    // Retry the failed action, then verify periodic reads still continue.
    vi.mocked(apiClient.refreshPrices).mockResolvedValue();
    fireEvent.click(screen.getByRole("button", { name: "重试加载" }));
    await screen.findByRole("button", { name: "刷新数据" });
    vi.mocked(apiClient.getRuntime).mockResolvedValue({ ...emptyRuntime, enabled_sources: 9 });
    await act(async () => vi.advanceTimersByTime(120_000));
    expect(await screen.findByText("9")).toBeInTheDocument();
  });

  it("shows loading state initially", () => {
    vi.mocked(apiClient.getRuntime).mockImplementation(() => new Promise(() => {}));
    vi.mocked(apiClient.getLatestPrices).mockImplementation(() => new Promise(() => {}));
    vi.mocked(apiClient.getInstruments).mockImplementation(() => new Promise(() => {}));

    render(<Dashboard />);

    expect(screen.getByRole("status")).toHaveTextContent("正在加载仪表盘数据...");
  });

  it("shows error state when API fails", async () => {
    vi.mocked(apiClient.getRuntime).mockRejectedValue(new Error("Network error"));
    vi.mocked(apiClient.getLatestPrices).mockResolvedValue([]);
    vi.mocked(apiClient.getInstruments).mockResolvedValue([]);

    render(<Dashboard />);

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent("发生未知错误。");
    });
  });

  it("shows empty state when no price data exists", async () => {
    vi.mocked(apiClient.getRuntime).mockResolvedValue(emptyRuntime);
    vi.mocked(apiClient.getLatestPrices).mockResolvedValue([]);
    vi.mocked(apiClient.getInstruments).mockResolvedValue([]);

    render(<Dashboard />);

    await waitFor(() => {
      expect(screen.getByText("暂无价格数据。")).toBeInTheDocument();
    });
    expect(screen.getByText("轮询调度")).toBeInTheDocument();
    expect(screen.getByText("已运行")).toBeInTheDocument();
  });

  it("shows that the scheduler has not run yet", async () => {
    vi.mocked(apiClient.getRuntime).mockResolvedValue({ ...emptyRuntime, scheduler_ready: false });
    vi.mocked(apiClient.getLatestPrices).mockResolvedValue([]);
    vi.mocked(apiClient.getInstruments).mockResolvedValue([]);

    render(<Dashboard />);

    await waitFor(() => {
      expect(screen.getByText("等待首次轮询")).toBeInTheDocument();
    });
    expect(screen.queryByText("暂无最近告警。")).not.toBeInTheDocument();
  });

  it("renders latest prices in the full-width table when data exists", async () => {
    vi.mocked(apiClient.getRuntime).mockResolvedValue({
      ...emptyRuntime,
      telegram_ready: true,
    });
    vi.mocked(apiClient.getInstruments).mockResolvedValue([
      {
        id: 1,
        name: "Bitcoin",
        enabled: true,
        alert_mode: "static",
        supports: ["90000"],
        resistances: ["100000"],
        high_water: null,
        fixed_drawdown: null,
        near_support_threshold: "0.01",
        risk_reward_threshold: "2.0",
        source_mappings: [
          {
            id: 1,
            provider: "binance",
            market_type: "usd_m_futures",
            symbol: "BTCUSDT",
            enabled: true,
          },
        ],
      },
    ] satisfies readonly InstrumentWithMappings[]);
    vi.mocked(apiClient.getLatestPrices).mockResolvedValue([
      {
        instrument_id: 1,
        instrument_name: "Bitcoin",
        source_mapping_id: 1,
        provider: "binance",
        market_type: "usd_m_futures",
        symbol: "BTCUSDT",
        last_price: "95000.50",
        last_observed_at: "2026-06-30T12:00:00Z",
        last_error: null,
        effective_support: "90000",
        support_breached: false,
        resistance_broken: false,
        breached_supports: [],
        broken_resistances: [],
      },
    ]);

    render(<Dashboard />);

    await waitFor(() => {
      expect(screen.getByText("价格每 2 分钟自动刷新")).toBeInTheDocument();
      expect(screen.getByRole("heading", { name: /价格监控/ })).toBeInTheDocument();
      expect(screen.getByText("Bitcoin")).toBeInTheDocument();
      expect(screen.getByText("90000.00")).toBeInTheDocument();
      expect(screen.getByText("支撑")).toBeInTheDocument();
      expect(screen.getByText("Binance · USD-M 合约 · BTCUSDT")).toBeInTheDocument();
      expect(screen.getByText("95000.50")).toBeInTheDocument();
      expect(screen.getAllByText("5.26%").length).toBe(2);
      expect(screen.getByText("1.00")).toBeInTheDocument();
    });
    expect(screen.queryByText("接近支撑")).not.toBeInTheDocument();
  });

  it("uses current instrument config when latest price metadata is stale", async () => {
    vi.mocked(apiClient.getRuntime).mockResolvedValue(emptyRuntime);
    vi.mocked(apiClient.getInstruments).mockResolvedValue([
      {
        id: 1,
        name: "Bitcoin Updated",
        enabled: true,
        alert_mode: "static",
        supports: ["91000"],
        resistances: ["101000"],
        high_water: null,
        fixed_drawdown: null,
        near_support_threshold: "0.01",
        risk_reward_threshold: "2.0",
        source_mappings: [
          {
            id: 2,
            provider: "hyperliquid",
            market_type: "perpetual",
            symbol: "BTC",
            enabled: true,
          },
        ],
      },
    ] satisfies readonly InstrumentWithMappings[]);
    vi.mocked(apiClient.getLatestPrices).mockResolvedValue([
      {
        instrument_id: 1,
        instrument_name: "Bitcoin Old",
        source_mapping_id: 1,
        provider: "binance",
        market_type: "usd_m_futures",
        symbol: "BTCUSDT",
        last_price: "95000.50",
        last_observed_at: "2026-06-30T12:00:00Z",
        last_error: null,
        effective_support: "91000",
        support_breached: false,
        resistance_broken: false,
        breached_supports: [],
        broken_resistances: [],
      },
      {
        instrument_id: 1,
        instrument_name: "Bitcoin Old",
        source_mapping_id: 2,
        provider: "binance",
        market_type: "usd_m_futures",
        symbol: "BTCUSDT",
        last_price: "95010.50",
        last_observed_at: "2026-06-30T12:01:00Z",
        last_error: null,
        effective_support: "91000",
        support_breached: false,
        resistance_broken: false,
        breached_supports: [],
        broken_resistances: [],
      },
    ]);

    render(<Dashboard />);

    await waitFor(() => {
      expect(screen.getByText("Bitcoin Updated")).toBeInTheDocument();
      expect(screen.getByText("Hyperliquid · 永续合约 · BTC")).toBeInTheDocument();
      expect(screen.getByText("95010.50")).toBeInTheDocument();
    });
    expect(screen.queryByText("Bitcoin Old")).not.toBeInTheDocument();
    expect(screen.queryByText("Binance · USD-M 合约 · BTCUSDT")).not.toBeInTheDocument();
    expect(screen.queryByText("95000.50")).not.toBeInTheDocument();
  });

  it("picks up an instrument paused elsewhere on the next interval", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    vi.mocked(apiClient.getRuntime).mockResolvedValue(emptyRuntime);
    const bitcoin = {
      id: 1,
      name: "Bitcoin",
      enabled: true,
      alert_mode: "static",
      supports: ["90000"],
      resistances: ["100000"],
      high_water: null,
      fixed_drawdown: null,
      near_support_threshold: "0.01",
      risk_reward_threshold: "2.0",
      source_mappings: [
        {
          id: 1,
          provider: "binance",
          market_type: "usd_m_futures",
          symbol: "BTCUSDT",
          enabled: true,
        },
      ],
    } satisfies InstrumentWithMappings;
    vi.mocked(apiClient.getInstruments).mockResolvedValue([bitcoin]);
    vi.mocked(apiClient.getLatestPrices).mockResolvedValue([
      {
        instrument_id: 1,
        instrument_name: "Bitcoin",
        source_mapping_id: 1,
        provider: "binance",
        market_type: "usd_m_futures",
        symbol: "BTCUSDT",
        last_price: "95000.50",
        last_observed_at: "2026-06-30T12:00:00Z",
        last_error: null,
        effective_support: "90000",
        support_breached: false,
        resistance_broken: false,
        breached_supports: [],
        broken_resistances: [],
      },
    ]);

    render(<Dashboard />);
    expect(await screen.findByText("95000.50")).toBeInTheDocument();
    vi.mocked(apiClient.getInstruments).mockResolvedValue([{ ...bitcoin, enabled: false }]);

    await act(async () => vi.advanceTimersByTime(120_000));
    expect(apiClient.getInstruments).toHaveBeenCalledTimes(2);
    expect(screen.getByText("暂无价格数据。")).toBeInTheDocument();
    expect(screen.queryByText("95000.50")).not.toBeInTheDocument();
    expect(screen.queryByText("Binance · USD-M 合约 · BTCUSDT")).not.toBeInTheDocument();
  });

  it("skips hidden polls and resumes reads immediately on visibility", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    vi.mocked(apiClient.getRuntime).mockResolvedValue(emptyRuntime);
    vi.mocked(apiClient.getInstruments).mockResolvedValue([]);
    vi.mocked(apiClient.getLatestPrices).mockResolvedValue([]);
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");

    render(<Dashboard />);
    await screen.findByRole("button", { name: "刷新数据" });

    visibility.mockReturnValue("hidden");
    fireEvent(document, new Event("visibilitychange"));
    await act(async () => vi.advanceTimersByTime(240_000));
    expect(apiClient.getRuntime).toHaveBeenCalledTimes(1);
    expect(apiClient.getLatestPrices).toHaveBeenCalledTimes(1);
    expect(apiClient.getInstruments).toHaveBeenCalledTimes(1);

    visibility.mockReturnValue("visible");
    await act(async () => fireEvent(document, new Event("visibilitychange")));
    expect(apiClient.getRuntime).toHaveBeenCalledTimes(2);
    expect(apiClient.getLatestPrices).toHaveBeenCalledTimes(2);
    expect(apiClient.getInstruments).toHaveBeenCalledTimes(2);

    await act(async () => vi.advanceTimersByTime(120_000));
    expect(apiClient.getRuntime).toHaveBeenCalledTimes(3);
    expect(apiClient.getLatestPrices).toHaveBeenCalledTimes(3);
    expect(apiClient.getInstruments).toHaveBeenCalledTimes(3);
    expect(apiClient.refreshPrices).not.toHaveBeenCalled();
  });
});
