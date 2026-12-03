import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { components } from "../api/schema";

export type PendingAction = components["schemas"]["PendingActionOut"];

export function usePendingActions(runId: string, token: string, ended: boolean) {
  const [actions, setActions] = useState<PendingAction[]>([]);
  const [error, setError] = useState(false);
  const completed = useRef(new Set<number>());

  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    if (ended) { setActions([]); return; }
    async function refresh() {
      try {
        const { data, response } = await api.GET("/actions", {
          params: { query: { run_id: Number(runId) } },
          headers: { Authorization: `Bearer ${token}` },
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]),
          redirect: "error",
        });
        if (controller.signal.aborted) return;
        if (!response.ok || !data) throw new Error("Pending actions unavailable");
        setActions(data.filter((action) => !completed.current.has(action.id)));
        setError(false);
      } catch {
        if (controller.signal.aborted) return;
        setError(true);
      }
      timer = window.setTimeout(() => void refresh(), 1000);
    }
    void refresh();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [runId, token, ended]);

  function complete(id: number) {
    completed.current.add(id);
    setActions((previous) => previous.filter((action) => action.id !== id));
  }
  return { actions, error, complete };
}
