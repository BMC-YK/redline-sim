import { apiBaseUrl } from "./client";

const METRICS = [
  "checkout_error_rate",
  "checkout_p95_latency_ms",
  "memory_mb",
  "request_count",
  "error_count",
] as const;
export type Metric = (typeof METRICS)[number];
type Sample =
  | { kind: "metric"; name: Metric; value: number }
  | { kind: "log"; level: string; message: string };

export type TelemetryEvent = {
  type: "telemetry"; service: string; id: number; recorded_at: string; data: Sample;
};
export type AlertEvent = {
  type: "alert"; service: string; telemetry_id: number; metric: Metric; value: number;
  threshold: number; recorded_at: string; message: string | null;
};
export type AgentStepEvent = {
  type: "agent-step"; step_id: number; agent: string; phase: string; tool: string;
  summary: string | null; recorded_at: string;
};
export type GateStage = "proposed" | "approve" | "deny" | "timeout" | "auto_approve";
export type GateEvent = {
  type: "gate"; action_id: number; stage: GateStage; command: string; risk: string;
  reasoning: string | null; reason: string | null; recorded_at: string;
};
export type RunEvent = TelemetryEvent | AlertEvent | AgentStepEvent | GateEvent;

const STAGES: readonly GateStage[] = ["proposed", "approve", "deny", "timeout", "auto_approve"];
// run:telemetry:alert:step:action:decision (see control-plane app/api/events_sse.py).
const EVENT_ID = /^[0-9]+:[0-9]+:[01]:[0-9]+:[0-9]+:[0-9]+$/;

export class StreamError extends Error {
  constructor(readonly retryable: boolean) {
    super("Could not connect to the event stream");
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function isText(value: unknown): value is string {
  return typeof value === "string";
}

function isOptionalText(value: unknown): value is string | null | undefined {
  return value === null || value === undefined || typeof value === "string";
}

function isMetric(value: unknown): value is Metric {
  return METRICS.some((metric) => metric === value);
}

function isRunEvent(value: unknown): value is RunEvent {
  if (!isRecord(value) || !isText(value.recorded_at)) return false;
  switch (value.type) {
    case "alert":
      return isText(value.service) && isNumber(value.telemetry_id) && isMetric(value.metric) &&
        isNumber(value.value) && isNumber(value.threshold) && isOptionalText(value.message);
    case "agent-step":
      return isNumber(value.step_id) && isText(value.agent) && isText(value.phase) &&
        isText(value.tool) && isOptionalText(value.summary);
    case "gate":
      return isNumber(value.action_id) && STAGES.some((stage) => stage === value.stage) &&
        isText(value.command) && isText(value.risk) && isOptionalText(value.reasoning) &&
        isOptionalText(value.reason);
    case "telemetry": {
      if (!isText(value.service) || !isNumber(value.id) || !isRecord(value.data)) return false;
      const data = value.data;
      return (data.kind === "metric" && isMetric(data.name) && isNumber(data.value)) ||
        (data.kind === "log" && isText(data.level) && isText(data.message));
    }
    default:
      return false;
  }
}

export async function readRunEvents(
  runId: string,
  token: string,
  signal: AbortSignal,
  onCaughtUp: () => void,
  onEvent: (event: RunEvent, cursor: string) => void,
  lastEventId?: string,
): Promise<"ended" | "disconnected"> {
  const attempt = new AbortController();
  const cancel = () => attempt.abort();
  let timeout: number | undefined;
  const resetWatchdog = () => {
    window.clearTimeout(timeout);
    // The server normally sends a heartbeat every 15 seconds.
    timeout = window.setTimeout(cancel, 35000);
  };
  signal.addEventListener("abort", cancel, { once: true });
  if (signal.aborted) cancel();
  resetWatchdog();
  try {
    return await readStream(
      runId, token, attempt.signal, onCaughtUp, onEvent, resetWatchdog, lastEventId,
    );
  } finally {
    window.clearTimeout(timeout);
    signal.removeEventListener("abort", cancel);
  }
}

async function readStream(
  runId: string,
  token: string,
  signal: AbortSignal,
  onCaughtUp: () => void,
  onEvent: (event: RunEvent, cursor: string) => void,
  resetWatchdog: () => void,
  lastEventId?: string,
): Promise<"ended" | "disconnected"> {
  const response = await fetch(`${apiBaseUrl}/runs/${encodeURIComponent(runId)}/events`, {
    headers: {
      Accept: "text/event-stream",
      Authorization: `Bearer ${token}`,
      ...(lastEventId ? { "Last-Event-ID": lastEventId } : {}),
    },
    redirect: "error",
    signal,
  });

  if (response.status === 410) {
    await response.body?.cancel();
    return "ended";
  }
  if (!response.ok) {
    await response.body?.cancel();
    throw new StreamError(response.status === 408 || response.status === 429 || response.status >= 500 && response.status !== 501);
  }
  if (!response.body || !response.headers.get("content-type")?.startsWith("text/event-stream")) {
    await response.body?.cancel();
    throw new StreamError(false);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let pending = "";
  let data = "";
  let type = "";
  let id = "";
  try {
    resetWatchdog();
    while (true) {
      const { done, value } = await reader.read();
      if (done) return "disconnected";
      if (!value.byteLength) continue;
      resetWatchdog();
      pending += decoder.decode(value, { stream: true });
      let newline = pending.indexOf("\n");
      while (newline !== -1) {
        const line = pending.slice(0, newline).replace(/\r$/, "");
        pending = pending.slice(newline + 1);
        newline = pending.indexOf("\n");
        if (line === "") {
          if (data) {
            if (type === "run-ended") return "ended";
            if (type === "caught-up") onCaughtUp();
            let event: unknown;
            try { event = JSON.parse(data); } catch { event = null; }
            if (isRunEvent(event) && event.type === type && EVENT_ID.test(id)) {
              onEvent(event, id);
            }
          }
          data = "";
          type = "";
          id = "";
        } else if (line.startsWith("event:")) {
          type = line.slice(6).trimStart();
        } else if (line.startsWith("id:")) {
          id = line.slice(3).trimStart();
        } else if (line.startsWith("data:")) {
          data += line.slice(5).trimStart() + "\n";
          if (data.length > 65_536) throw new StreamError(false);
        }
      }
      if (pending.length > 65_536) throw new StreamError(false);
    }
  } finally {
    try {
      await reader.cancel();
    } catch {
      // Fetch can already have aborted the body while reading it.
    } finally {
      reader.releaseLock();
    }
  }
}
