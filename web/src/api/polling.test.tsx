import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_POLLING, usePolling } from "./polling";

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => state,
  });
  document.dispatchEvent(new Event("visibilitychange"));
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("usePolling", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    delete (document as unknown as Record<string, unknown>).visibilityState;
  });

  it("polls at the configured interval and aborts the last request on unmount", async () => {
    const signals: AbortSignal[] = [];
    const load = vi.fn(async (signal: AbortSignal) => {
      signals.push(signal);
      return 1;
    });

    const { unmount } = renderHook(() =>
      usePolling(load, { intervalMs: 1000, deps: [] }),
    );
    await advance(0);
    expect(load).toHaveBeenCalledTimes(1);

    await advance(999);
    expect(load).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(load).toHaveBeenCalledTimes(2);

    unmount();
    expect(signals.at(-1)?.aborted).toBe(true);
    await advance(5000);
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("backs off exponentially from 2 s up to a 15 s ceiling", async () => {
    const load = vi.fn().mockRejectedValue(new Error("offline"));
    renderHook(() => usePolling(load, { intervalMs: 1000, deps: [] }));

    await advance(0);
    expect(load).toHaveBeenCalledTimes(1);

    // First failure schedules the documented 2 s minimum.
    await advance(DEFAULT_POLLING.minBackoffMs - 1);
    expect(load).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(load).toHaveBeenCalledTimes(2);

    // 4 s, then 8 s.
    await advance(3999);
    expect(load).toHaveBeenCalledTimes(2);
    await advance(1);
    expect(load).toHaveBeenCalledTimes(3);

    await advance(7999);
    expect(load).toHaveBeenCalledTimes(3);
    await advance(1);
    expect(load).toHaveBeenCalledTimes(4);

    // 16 s is capped at the 15 s maximum and stays there.
    await advance(DEFAULT_POLLING.maxBackoffMs - 1);
    expect(load).toHaveBeenCalledTimes(4);
    await advance(1);
    expect(load).toHaveBeenCalledTimes(5);

    await advance(DEFAULT_POLLING.maxBackoffMs - 1);
    expect(load).toHaveBeenCalledTimes(5);
    await advance(1);
    expect(load).toHaveBeenCalledTimes(6);
  });

  it("resets the backoff after a successful poll", async () => {
    const load = vi
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue(1);
    const { result } = renderHook(() =>
      usePolling(load, { intervalMs: 1000, deps: [] }),
    );

    await advance(0);
    expect(result.current.error).toBeInstanceOf(Error);
    expect(result.current.loading).toBe(false);

    await advance(2000); // second failure, schedules 4 s
    await advance(4000); // third call succeeds
    expect(load).toHaveBeenCalledTimes(3);
    expect(result.current.error).toBeNull();
    expect(result.current.data).toBe(1);

    // Success returns to the normal 1 s interval, not the 8 s backoff.
    await advance(999);
    expect(load).toHaveBeenCalledTimes(3);
    await advance(1);
    expect(load).toHaveBeenCalledTimes(4);
  });

  it("does not poll while the tab is hidden and resumes immediately", async () => {
    const load = vi.fn().mockResolvedValue(1);
    renderHook(() => usePolling(load, { intervalMs: 1000, deps: [] }));

    await advance(0);
    expect(load).toHaveBeenCalledTimes(1);

    setVisibility("hidden");
    await advance(10000);
    expect(load).toHaveBeenCalledTimes(1);

    setVisibility("visible");
    await advance(0);
    expect(load).toHaveBeenCalledTimes(2);

    // The normal interval is restored after the visibility pause.
    await advance(1000);
    expect(load).toHaveBeenCalledTimes(3);
  });

  it("starts without a request when mounted while hidden", async () => {
    setVisibility("hidden");
    const load = vi.fn().mockResolvedValue(1);
    renderHook(() => usePolling(load, { intervalMs: 1000, deps: [] }));

    await advance(5000);
    expect(load).not.toHaveBeenCalled();

    setVisibility("visible");
    await advance(0);
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("reloads immediately when refresh is called", async () => {
    const load = vi.fn().mockResolvedValue(1);
    const { result } = renderHook(() =>
      usePolling(load, { intervalMs: 1000, deps: [] }),
    );

    await advance(0);
    expect(load).toHaveBeenCalledTimes(1);

    act(() => result.current.refresh());
    await advance(0);
    expect(load).toHaveBeenCalledTimes(2);
  });
});
