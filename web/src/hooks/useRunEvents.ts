import { useEffect, useRef, useState } from "react";
import { readRunEvents, StreamError, type RunEvent } from "../api/sse";

type Connection = "connecting" | "live" | "reconnecting" | "unavailable" | "ended";
const MAX_EVENTS = 100;

export function useRunEvents(runId: string, token: string) {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [connection, setConnection] = useState<Connection>("connecting");
  const [gap, setGap] = useState(false);
  const previousToken = useRef(token);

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
            if (!controller.signal.aborted) setConnection("live");
          },
          (event) => {
            if (controller.signal.aborted) return;
            delay = 1000;
            setEvents((previous) => [...previous.slice(1 - MAX_EVENTS), event]);
          },
        );
        if (outcome === "ended") {
          if (!controller.signal.aborted) setConnection("ended");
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

  return { events, connection, gap };
}
