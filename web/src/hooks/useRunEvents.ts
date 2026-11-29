import { useEffect, useRef, useState } from "react";
import { readRunEvents, StreamError, type RunEvent } from "../api/sse";

type MetricReading = { value: number; service: string };

export type CheckoutMetrics = Partial<
  Record<"checkout_error_rate" | "checkout_p95_latency_ms", MetricReading>
>;

type Connection = "connecting" | "live" | "reconnecting" | "unavailable" | "ended";
const MAX_EVENTS = 100;

export function useRunEvents(runId: string, token: string) {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [latestMetrics, setLatestMetrics] = useState<CheckoutMetrics>({});
  const [connection, setConnection] = useState<Connection>("connecting");
  const [gap, setGap] = useState(false);
  const previousToken = useRef(token);
  const cursor = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (previousToken.current !== token) {
      previousToken.current = token;
      setConnection("reconnecting");
      setGap(true);
    }
    const controller = new AbortController();
    let timer: number | undefined;
    let delay = 1000;

    async function connect(credential: string) {
      try {
        const outcome = await readRunEvents(
          runId, credential, controller.signal,
          () => {
            if (!controller.signal.aborted) {
              setConnection("live");
              setGap(false);
            }
          },
          (event, id) => {
            if (controller.signal.aborted || cursor.current === id) return;
            cursor.current = id;
            delay = 1000;
            setEvents((previous) => [...previous.slice(1 - MAX_EVENTS), event]);
            if (event.type === "telemetry" && event.data.kind === "metric") {
              const { name, value } = event.data;
              setLatestMetrics((previous) => ({
                ...previous,
                [name]: { value, service: event.service },
              }));
            }
          },
          cursor.current,
        );
        if (outcome === "ended") {
          if (!controller.signal.aborted) {
            setConnection("ended");
            setGap(false);
          }
          return;
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof StreamError && !error.retryable) {
          setConnection("unavailable");
          return;
        }
      }
      if (controller.signal.aborted) return;
      setGap(true);
      setConnection("reconnecting");
      timer = window.setTimeout(() => void connect(credential), delay);
      delay = Math.min(delay * 2, 15000);
    }

    void connect(token);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [runId, token]);

  return { events, connection, gap, latestMetrics };
}
