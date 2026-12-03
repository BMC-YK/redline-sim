import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { api } from "../api/client";
import type { components } from "../api/schema";

type RunState = components["schemas"]["RunState"];

const labels: Record<string, string> = {
  starting: "Starting",
  running: "Running",
  stopping: "Stopping",
  cleaning: "Restoring the environment",
  recovery_required: "Recovery required",
  stopped: "Stopped",
  recovered: "Recovered",
  unresolved: "Unresolved",
  timed_out: "Timed out",
};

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

export default function RunControls({ runId, token }: { runId: string; token: string }) {
  const [run, setRun] = useState<RunState>();
  const [loadFailed, setLoadFailed] = useState(false);
  const [stopState, setStopState] = useState<"requesting" | "accepted" | "failed">();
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
          setRun(undefined);
          setLoadFailed(true);
          if ([401, 403, 404, 501].includes(response.status)) return;
        } else {
          setRun(data);
          setLoadFailed(false);
          if (data.status !== "running") return;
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

  const phase = run?.status === "running" ? run.phase : run?.status;
  const canStop = !loadFailed && (phase === "starting" || phase === "running") &&
    stopState !== "accepted" && stopState !== "requesting";

  return (
    <section aria-labelledby="run-status-heading">
      <h2 id="run-status-heading">Run status</h2>
      <p role="status">
        {loadFailed ? "Couldn’t load run status." : !phase ? "Loading run status…" :
          (stopState === "accepted" || stopState === "requesting") &&
            (phase === "starting" || phase === "running")
            ? "Stopping"
            : labels[phase] ?? phase}
      </p>
      <button type="button" aria-disabled={!canStop} onClick={() => void stop()}>
        Stop
      </button>
      {run && run.status !== "running" && <Link to={`/runs/${runId}/debrief`}>View debrief</Link>}
      {stopState === "failed" && canStop && <p role="alert">Couldn’t confirm the stop request.</p>}
    </section>
  );
}
