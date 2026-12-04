import { useEffect, useState } from "react";
import { api } from "../api/client";
import type { components } from "../api/schema";
import { elapsedSeconds } from "../components/budgetMath";

type Progress = components["schemas"]["RunProgress"];
type Snapshot = { data: Progress; received: number };

/**
 * Polls GET /runs/{id}/progress each second and ticks the clock between polls, anchored to
 * server time and advanced with a monotonic clock rather than browser wall time.
 */
export function useRunProgress(runId: string, token: string) {
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [error, setError] = useState(false);
  const [now, setNow] = useState(() => performance.now());

  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    async function refresh() {
      try {
        const { data, response } = await api.GET("/runs/{run_id}/progress", {
          params: { path: { run_id: Number(runId) } }, headers: { Authorization: `Bearer ${token}` },
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]), redirect: "error",
        });
        if (controller.signal.aborted) return;
        if (!response.ok || !data) throw new Error("Progress unavailable");
        const received = performance.now();
        setSnapshot((previous) => ({ data: {
          ...data,
          time_cap_seconds: data.time_cap_seconds ?? previous?.data.time_cap_seconds ?? null,
        }, received }));
        setNow(received);
        setError(false);
      } catch {
        if (controller.signal.aborted) return;
        setError(true);
      }
      timer = window.setTimeout(() => void refresh(), 1000);
    }
    void refresh();
    const tick = window.setInterval(() => setNow(performance.now()), 250);
    return () => { controller.abort(); window.clearTimeout(timer); window.clearInterval(tick); };
  }, [runId, token]);

  const data = snapshot?.data;
  const running = data?.status === "running" && !data.execution_ended_at;
  const current = snapshot ? Date.parse(snapshot.data.server_time) +
    (running && !error ? Math.max(0, now - snapshot.received) : 0) : NaN;
  const elapsed = data && data.status !== "running" && !data.execution_ended_at ? null
    : elapsedSeconds(data?.started_at, data?.execution_ended_at, current);
  return { progress: data, elapsed, running: Boolean(running), error };
}
