/**
 * Polling primitives.
 *
 * - Active jobs are refreshed every second and GPU status every two seconds
 *   (see docs/API_SPEC.md).
 * - A failed request backs off exponentially between 2 s and 15 s.
 * - Polling is suspended while the tab is hidden and resumes on visibility.
 *   One-shot resources use `useResource` and never poll.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { isAbortError } from "../api/client";

export interface PollingSettings {
  jobsMs: number;
  gpuMs: number;
  minBackoffMs: number;
  maxBackoffMs: number;
}

export const DEFAULT_POLLING: PollingSettings = {
  jobsMs: 1000,
  gpuMs: 2000,
  minBackoffMs: 2000,
  maxBackoffMs: 15000,
};

export interface ResourceState<T> {
  data: T | null;
  error: Error | null;
  loading: boolean;
  refresh: () => void;
}

function asError(error: unknown): Error {
  return error instanceof Error ? error : new Error("The request failed.");
}

function visibilityHidden(): boolean {
  return (
    typeof document !== "undefined" && document.visibilityState === "hidden"
  );
}

export function usePolling<T>(
  load: (signal: AbortSignal) => Promise<T>,
  options: {
    intervalMs: number;
    enabled?: boolean;
    deps: readonly unknown[];
    minBackoffMs?: number;
    maxBackoffMs?: number;
  },
): ResourceState<T> {
  const {
    intervalMs,
    enabled = true,
    deps,
    minBackoffMs = DEFAULT_POLLING.minBackoffMs,
    maxBackoffMs = DEFAULT_POLLING.maxBackoffMs,
  } = options;

  const loadRef = useRef(load);
  loadRef.current = load;

  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<Error | null>(null);
  const [loading, setLoading] = useState(true);
  const [reloadToken, setReloadToken] = useState(0);
  const depsKey = JSON.stringify(deps);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | null = null;
    let backoff = minBackoffMs;
    let running = false;

    const clearTimer = () => {
      if (timer !== undefined) {
        clearTimeout(timer);
        timer = undefined;
      }
    };

    const schedule = (delay: number) => {
      clearTimer();
      if (cancelled || visibilityHidden()) return;
      timer = setTimeout(run, delay);
    };

    const run = async () => {
      if (cancelled || running) return;
      running = true;
      controller = new AbortController();
      try {
        const value = await loadRef.current(controller.signal);
        if (cancelled) return;
        setData(value);
        setError(null);
        setLoading(false);
        backoff = minBackoffMs;
        schedule(intervalMs);
      } catch (caught) {
        if (cancelled || isAbortError(caught)) return;
        setError(asError(caught));
        setLoading(false);
        schedule(backoff);
        backoff = Math.min(backoff * 2, maxBackoffMs);
      } finally {
        running = false;
      }
    };

    const onVisibility = () => {
      if (visibilityHidden()) {
        clearTimer();
        return;
      }
      backoff = minBackoffMs;
      void run();
    };

    document.addEventListener("visibilitychange", onVisibility);
    // A hidden tab does not poll at all; the visibility handler starts the
    // first request when the tab becomes visible.
    if (!visibilityHidden()) {
      void run();
    }

    return () => {
      cancelled = true;
      clearTimer();
      controller?.abort();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [
    enabled,
    intervalMs,
    minBackoffMs,
    maxBackoffMs,
    reloadToken,
    depsKey,
  ]);

  const refresh = useCallback(() => setReloadToken((token) => token + 1), []);

  return { data, error, loading, refresh };
}

export function useResource<T>(
  load: (signal: AbortSignal) => Promise<T>,
  deps: readonly unknown[],
): ResourceState<T> {
  const loadRef = useRef(load);
  loadRef.current = load;
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<Error | null>(null);
  const [loading, setLoading] = useState(true);
  const [reloadToken, setReloadToken] = useState(0);
  const depsKey = JSON.stringify(deps);

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    setLoading(true);
    loadRef
      .current(controller.signal)
      .then((value) => {
        if (cancelled) return;
        setData(value);
        setError(null);
        setLoading(false);
      })
      .catch((caught: unknown) => {
        if (cancelled || isAbortError(caught)) return;
        setError(asError(caught));
        setLoading(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [depsKey, reloadToken]);

  const refresh = useCallback(() => setReloadToken((token) => token + 1), []);

  return { data, error, loading, refresh };
}
