import { useEffect, useState } from "react";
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

  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]);

    checkControlPlane(signal).then(
      () => {
        if (!controller.signal.aborted) setStatus("connected");
      },
      () => {
        if (!controller.signal.aborted) setStatus("unavailable");
      },
    );

    return () => controller.abort();
  }, [attempt]);

  function retry() {
    setStatus("checking");
    setAttempt((previous) => previous + 1);
  }

  return (
    <>
      <h1>Launcher</h1>
      <section className="health" aria-labelledby="health-title">
        <h2 id="health-title">Control plane</h2>
        <div className="health-result">
          <span role="status" className="health-status" data-status={status}>
            {statusLabels[status]}
          </span>
          {status === "unavailable" && <button onClick={retry}>Retry</button>}
        </div>
      </section>
    </>
  );
}