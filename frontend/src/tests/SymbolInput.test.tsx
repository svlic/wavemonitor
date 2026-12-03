import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiClient } from "../api/client";
import type { SymbolOption } from "../api/client";
import { SymbolInput } from "../pages/instruments/SymbolInput";

vi.mock("../api/client", async () => {
  const actual = await vi.importActual("../api/client");
  return {
    ...actual,
    apiClient: {
      querySymbols: vi.fn(),
    },
  };
});

const bitcoin = {
  symbol: "BTCUSDT",
  label: "BTCUSDT",
  provider: "binance",
  market_type: "usd_m_futures",
} satisfies SymbolOption;

function EditableSymbolInput({ initialValue = "" }: { initialValue?: string }) {
  const [value, setValue] = useState(initialValue);
  return (
    <SymbolInput
      id="symbol-0"
      provider="binance"
      marketType="usd_m_futures"
      value={value}
      onChange={setValue}
    />
  );
}

describe("SymbolInput", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.mocked(apiClient.querySymbols).mockReset().mockResolvedValue([bitcoin]);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("keeps existing symbol suggestions closed until the input is focused", async () => {
    render(<EditableSymbolInput initialValue="BTCUSDT" />);
    const input = screen.getByRole("combobox", { name: "" });
    await act(async () => vi.advanceTimersByTime(250));

    expect(apiClient.querySymbols).not.toHaveBeenCalled();
    expect(input).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("listbox", { name: "Symbol 候选项" })).not.toBeInTheDocument();

    fireEvent.focus(input);
    await act(async () => vi.advanceTimersByTime(250));

    expect(apiClient.querySymbols).toHaveBeenCalledWith(
      "binance", "usd_m_futures", "BTCUSDT", expect.any(AbortSignal),
    );
    expect(screen.getByRole("listbox", { name: "Symbol 候选项" })).toBeInTheDocument();
    expect(input).toHaveAttribute("aria-expanded", "true");
  });

  it("debounces rapid typing and keeps unmatched manual input", async () => {
    vi.mocked(apiClient.querySymbols).mockResolvedValue([]);
    render(<EditableSymbolInput />);
    const input = screen.getByRole("combobox");

    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "C" } });
    await act(async () => vi.advanceTimersByTime(100));
    fireEvent.change(input, { target: { value: "CU" } });
    await act(async () => vi.advanceTimersByTime(100));
    fireEvent.change(input, { target: { value: " CUSTOM " } });
    await act(async () => vi.advanceTimersByTime(249));
    expect(apiClient.querySymbols).not.toHaveBeenCalled();

    await act(async () => vi.advanceTimersByTime(1));
    expect(apiClient.querySymbols).toHaveBeenCalledExactlyOnceWith(
      "binance", "usd_m_futures", "CUSTOM", expect.any(AbortSignal),
    );
    expect(screen.getByText("没有匹配的 Symbol，可继续手动输入。")).toBeInTheDocument();
    expect(input).toHaveValue(" CUSTOM ");
    expect(input).toHaveAttribute("aria-expanded", "false");
  });

  it("aborts superseded requests and ignores a late response for the old market", async () => {
    let respondToOldQuery!: (options: readonly SymbolOption[]) => void;
    const query = vi.mocked(apiClient.querySymbols);
    query.mockImplementationOnce(() => new Promise((resolve) => {
      respondToOldQuery = resolve;
    }));
    query.mockResolvedValue([{ symbol: "BTC", label: "BTC", provider: "hyperliquid", market_type: "perpetual" }]);
    const props = { id: "symbol-0", value: "btc", onChange: vi.fn() };
    const { rerender } = render(<SymbolInput {...props} provider="binance" marketType="usd_m_futures" />);

    fireEvent.focus(screen.getByRole("combobox"));
    await act(async () => vi.advanceTimersByTime(250));
    const oldSignal = query.mock.calls[0]?.[3];
    expect(oldSignal?.aborted).toBe(false);

    rerender(<SymbolInput {...props} provider="hyperliquid" marketType="perpetual" />);
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => vi.advanceTimersByTime(250));
    expect(query).toHaveBeenLastCalledWith("hyperliquid", "perpetual", "btc", expect.any(AbortSignal));
    expect(screen.getByRole("option", { name: "BTC" })).toBeInTheDocument();

    await act(async () => respondToOldQuery([bitcoin]));
    expect(screen.getByRole("option", { name: "BTC" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "BTCUSDT" })).not.toBeInTheDocument();
  });

  it("cancels a pending debounce on blur and an active request on unmount", async () => {
    const query = vi.mocked(apiClient.querySymbols).mockReturnValue(new Promise(() => {}));
    const { unmount } = render(<EditableSymbolInput initialValue="BTC" />);
    const input = screen.getByRole("combobox");

    fireEvent.focus(input);
    fireEvent.blur(input);
    await act(async () => vi.advanceTimersByTime(250));
    expect(query).not.toHaveBeenCalled();

    fireEvent.focus(input);
    await act(async () => vi.advanceTimersByTime(250));
    const signal = query.mock.calls[0]?.[3];
    expect(signal?.aborted).toBe(false);
    unmount();
    expect(signal?.aborted).toBe(true);
  });
});
