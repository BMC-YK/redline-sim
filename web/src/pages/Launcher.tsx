import { useEffect, useRef, useState } from "react";
import { checkControlPlane } from "../api/client";

type Status = "checking" | "connected" | "unavailable";

const statusLabels: Record<Status, string> = {
  checking: "Checking…",
  connected: "Connected",
  unavailable: "Couldn’t connect",
};

export default function Launcher() {
  const [status, setStatus] = useState<Status>("checking");
  const [attempt, setAttempt] = useState(0);
  const statusRef = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 5000);
    let active = true;

    async function check() {
      try {
        await checkControlPlane(controller.signal);
        if (active) setStatus("connected");
      } catch {
        if (active) setStatus("unavailable");
      } finally {
        window.clearTimeout(timeout);
      }
    }

    void check();
    return () => {
      active = false;
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [attempt]);

  function retry() {
    statusRef.current?.focus();
    setStatus("checking");
    setAttempt((previous) => previous + 1);
  }

  return (
    <>
      <h1>Launcher</h1>
      <section className="health" aria-labelledby="health-title">
        <h2 id="health-title">Control plane</h2>
        <div className="health-result">
          <span
            ref={statusRef}
            tabIndex={-1}
            role="status"
            className="health-status"
            data-status={status}
          >
            {statusLabels[status]}
          </span>
          {status === "unavailable" && <button onClick={retry}>Retry</button>}
        </div>
      </section>
    </>
  );
}
