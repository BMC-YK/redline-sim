import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { components } from "../api/schema";

export type RunState = components["schemas"]["RunState"];
type StopState = "requesting" | "accepted" | "failed";

async function withDeadline<T>(
  lifecycle: AbortSignal,
  request: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  lifecycle.addEventListener("abort", abort, { once: true });
  if (lifecycle.aborted) abort();
  const timer = window.setTimeout(abort, 8000);
  try {
    return await request(controller.signal);
  } finally {
    window.clearTimeout(timer);
    lifecycle.removeEventListener("abort", abort);
  }
}

/** Polls GET /runs/{id} each second until the run's environment is released, and stops it. */
export function useRunState(runId: string, token: string) {
  const [run, setRun] = useState<RunState>();
  const [loadFailed, setLoadFailed] = useState(false);
  const [stopState, setStopState] = useState<StopState>();
  const connection = useRef<AbortController | null>(null);
  const stopping = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    connection.current = controller;
    let timer: number | undefined;
    if (stopping.current) {
      stopping.current = false;
      setStopState("failed");
    }

    async function refresh() {
      try {
        const { data, response } = await withDeadline(controller.signal, (signal) => api.GET("/runs/{run_id}", {
          params: { path: { run_id: Number(runId) } },
          headers: { Authorization: `Bearer ${token}` },
          signal,
        }));
        if (controller.signal.aborted) return;
        if (!response.ok || !data) {
          setLoadFailed(true);
          if ([401, 403, 404, 501].includes(response.status)) return;
        } else {
          setRun(data);
          setLoadFailed(false);
          // Keep polling through cleanup so the console knows when the debrief is ready.
          if (data.status !== "running" && data.phase === data.status) return;
        }
      } catch {
        if (controller.signal.aborted) return;
        setLoadFailed(true);
      }
      timer = window.setTimeout(() => void refresh(), 1000);
    }

    void refresh();
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [runId, token]);

  const phase = run?.status === "running" ? run.phase : run?.status;
  const canStop = !loadFailed && (phase === "starting" || phase === "running") &&
    stopState !== "accepted" && stopState !== "requesting";

  async function stop() {
    const controller = connection.current;
    if (!controller || controller.signal.aborted || stopping.current || !canStop) return;
    stopping.current = true;
    setStopState("requesting");
    try {
      const { response } = await withDeadline(controller.signal, (signal) => api.POST("/runs/{run_id}/stop", {
        params: { path: { run_id: Number(runId) } },
        headers: { Authorization: `Bearer ${token}` },
        signal,
        redirect: "error",
      }));
      if (!controller.signal.aborted) setStopState(response.ok ? "accepted" : "failed");
    } catch {
      if (!controller.signal.aborted) setStopState("failed");
    } finally {
      if (!controller.signal.aborted) stopping.current = false;
    }
  }

  return { run, phase, loadFailed, stopState, canStop, stop };
}
