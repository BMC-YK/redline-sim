import { useContext } from "react";
import { useParams } from "react-router";
import { FirebaseSession } from "../auth/firebase";
import HealthTiles from "../components/HealthTiles";
import RunControls from "../components/RunControls";
import RunBudgets from "../components/RunBudgets";
import { useRunEvents } from "../hooks/useRunEvents";

const connectionLabels = {
  connecting: "Connecting to the live stream…",
  live: "Connected to the live stream.",
  reconnecting: "Reconnecting to the live stream…",
  unavailable: "The live stream is unavailable.",
  ended: "This run has ended.",
};

function EventFeed({ runId, token }: { runId: string; token: string }) {
  const { events, connection, gap, latestMetrics } = useRunEvents(runId, token);

  return (
    <>
      <RunControls runId={runId} token={token} />
      <RunBudgets runId={runId} token={token} />
      <HealthTiles metrics={latestMetrics} stale={connection !== "live" || gap} />
      <section aria-labelledby="run-events-heading">
      <h2 id="run-events-heading">Run events</h2>
      <p role="status">{connectionLabels[connection]}</p>
      {gap && <p>Replaying missed events when the stream reconnects.</p>}
      <ol>
        {events.map((event) => (
          <li key={event.type === "alert" ? `alert-${event.telemetry_id}` : `sample-${event.id}`}>
            <strong>{event.service}</strong>{" "}
            {event.type === "alert"
              ? `Alert: ${event.metric} is ${event.value}, above ${event.threshold}`
              : event.data.kind === "metric"
                ? `${event.data.name}: ${event.data.value}`
                : `${event.data.level}: ${event.data.message}`}
          </li>
        ))}
      </ol>
      </section>
    </>
  );
}

export default function LiveConsole() {
  const { runId } = useParams();
  const session = useContext(FirebaseSession);

  return (
    <>
      <h1>Live Console</h1>
      {runId && session
        ? <EventFeed key={`${runId}:${session.uid}`} runId={runId} token={session.token} />
        : <p>Sign in to view live run events.</p>}
    </>
  );
}
