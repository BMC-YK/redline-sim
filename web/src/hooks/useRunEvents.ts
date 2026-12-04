import { useEffect, useRef, useState } from "react";
import { readRunEvents, StreamError, type AgentStepEvent, type RunEvent } from "../api/sse";
import { SPARK_SLOTS, STAGGER_MS, addMetric, releaseCount, type Reading } from "../console/consoleModel";

type Connection = "connecting" | "live" | "reconnecting" | "unavailable" | "ended";
// Feed events (logs, alerts, agent steps, gate). Metrics go to `readings` instead, so their
// once-a-second readings can't push the feed out.
const MAX_EVENTS = 1500;
const MAX_READINGS = SPARK_SLOTS; // about 90 s per service, for sparklines

/** Per service, its last readings (one per telemetry send), oldest first. */
export type ServiceReadings = Record<string, Reading[]>;

export function useRunEvents(runId: string, token: string) {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [steps, setSteps] = useState<AgentStepEvent[]>([]);
  const [readings, setReadings] = useState<ServiceReadings>({});
  const [connection, setConnection] = useState<Connection>("connecting");
  const [gap, setGap] = useState(false);
  const previousToken = useRef(token);
  const cursor = useRef<string | undefined>(undefined);
  const queue = useRef<RunEvent[]>([]);
  const pending = useRef<Record<string, Reading>>({}); // each service's send in progress
  const live = useRef(false);

  function show(batch: RunEvent[]) {
    if (!batch.length) return;
    const newSteps = batch.filter((event): event is AgentStepEvent => event.type === "agent-step");
    if (newSteps.length) setSteps((previous) => [...previous, ...newSteps]);
    setEvents((previous) => [...previous, ...batch].slice(-MAX_EVENTS));
  }

  useEffect(() => {
    const timer = window.setInterval(() => {
      const count = releaseCount(queue.current.length);
      if (count) show(queue.current.splice(0, count));
    }, STAGGER_MS);
    return () => window.clearInterval(timer);
  }, []);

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
      // Until the server says it has caught up, events are history: show them at once.
      live.current = false;
      try {
        const outcome = await readRunEvents(
          runId, credential, controller.signal,
          () => {
            if (!controller.signal.aborted) {
              live.current = true;
              setConnection("live");
              setGap(false);
            }
          },
          (event, id) => {
            if (controller.signal.aborted || cursor.current === id) return;
            cursor.current = id;
            delay = 1000;
            if (event.type === "telemetry" && event.data.kind === "metric") {
              const { service } = event;
              const { pending: next, done } = addMetric(
                pending.current[service] ?? {}, event.data.name, event.data.value);
              pending.current[service] = next;
              if (done.length) {
                setReadings((previous) => ({
                  ...previous,
                  [service]: [...(previous[service] ?? []), ...done].slice(-MAX_READINGS),
                }));
              }
              return;
            }
            if (live.current) queue.current.push(event);
            else show([...queue.current.splice(0), event]);
          },
          cursor.current,
        );
        if (outcome === "ended") {
          if (!controller.signal.aborted) {
            show(queue.current.splice(0));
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

  return { events, steps, connection, gap, readings };
}
