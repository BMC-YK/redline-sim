import { useContext, useState } from "react";
import { useParams } from "react-router";
import { FirebaseSession } from "../auth/firebase";
import HealthTiles from "../components/HealthTiles";
import RunControls from "../components/RunControls";
import RunBudgets from "../components/RunBudgets";
import { useRunEvents } from "../hooks/useRunEvents";
import { usePendingActions } from "../hooks/usePendingActions";
import EvidenceCard from "../components/EvidenceCard";

const connectionLabels = {
  connecting: "Connecting to the live stream…",
  live: "Connected to the live stream.",
  reconnecting: "Reconnecting to the live stream…",
  unavailable: "The live stream is unavailable.",
  ended: "This run has ended.",
};

function EventFeed({ runId, token }: { runId: string; token: string }) {
  const { events, connection, gap, latestMetrics } = useRunEvents(runId, token);
  const { actions, error, complete } = usePendingActions(runId, token, connection === "ended");
  const [dismissed, setDismissed] = useState<number>();
  const [notice, setNotice] = useState("");
  const action = actions[0];

  return (
    <>
      <RunControls runId={runId} token={token} />
      <RunBudgets runId={runId} token={token} />
      <HealthTiles metrics={latestMetrics} stale={connection !== "live" || gap} />
      <section aria-label="Pending approvals">
        <p role="status">{notice}</p>
        {error && <p role="status">Pending approvals could not be refreshed. Retrying…</p>}
        {action && <button type="button" onClick={() => setDismissed(undefined)}>
          Review pending action #{action.id}{actions.length > 1 ? ` (${actions.length} waiting)` : ""}
        </button>}
      </section>
      {action && dismissed !== action.id && <EvidenceCard key={action.id} action={action}
        token={token} events={events} unavailable={error} onDismiss={() => setDismissed(action.id)}
        onDecision={(id, message) => { complete(id); setNotice(message); }} />}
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
