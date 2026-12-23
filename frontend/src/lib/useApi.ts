import { useCallback, useEffect, useRef, useState } from "react";

interface ApiState<T> {
  key: string;
  data: T | null;
  error: unknown;
  loading: boolean;
}

/**
 * Load data for `key`, and reload every `pollMs(data)` milliseconds when it is given.
 *
 * Only the newest request may update the state, so a slow answer for an earlier
 * key, or one sent before a refresh, is dropped. A failed reload keeps the last data.
 */
export function useApi<T>(
  key: string,
  load: () => Promise<T>,
  pollMs?: (data: T | null) => number,
) {
  const [state, setState] = useState<ApiState<T>>({ key, data: null, error: null, loading: true });
  const latest = useRef({ load, pollMs });
  latest.current = { load, pollMs };
  const request = useRef(0);
  const timer = useRef<number | undefined>(undefined);

  const refresh = useCallback(async () => {
    const id = ++request.current;
    window.clearTimeout(timer.current);
    setState((old) =>
      old.key === key ? { ...old, loading: true } : { key, data: null, error: null, loading: true },
    );
    let data: T | null = null;
    let error: unknown = null;
    try {
      data = await latest.current.load();
    } catch (caught) {
      error = caught;
    }
    if (id !== request.current) return;
    setState((old) => ({ key, data: error ? old.data : data, error, loading: false }));
    const wait = latest.current.pollMs?.(data);
    if (wait) timer.current = window.setTimeout(() => void refresh(), wait);
  }, [key]);

  useEffect(() => {
    void refresh();
    return () => {
      request.current++;
      window.clearTimeout(timer.current);
    };
  }, [refresh]);

  // Never show the previous key's data for the one render before the effect runs.
  const current = state.key === key;
  return {
    data: current ? state.data : null,
    error: current ? state.error : null,
    loading: current ? state.loading : true,
    refresh,
  };
}
