import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router";
import { isLauncherPreview } from "../api/client";
import { FirebaseSession } from "../auth/firebase";
import { formatDuration } from "../components/budgetMath";
import ActivityFeed from "../components/console/ActivityFeed";
import ApprovalPanel from "../components/console/ApprovalPanel";
import ServicePanel from "../components/console/ServicePanel";
import Icon from "../components/Icon";
import { agentBars, buildFeed, commandTitle, type Responder, type Thresholds } from "../console/consoleModel";
import { usePendingActions } from "../hooks/usePendingActions";
import { useRunEvents } from "../hooks/useRunEvents";
import { useRunProgress } from "../hooks/useRunProgress";
import { useRunState } from "../hooks/useRunState";

const PHASES: Record<string, string> = {
  starting: "Starting",
  running: "Running",
  stopping: "Stopping",
  cleaning: "Restoring the Environment",
  recovery_required: "Recovery Required",
  stopped: "Stopped",
  recovered: "Recovered",
  unresolved: "Unresolved",
  timed_out: "Timed Out",
};

const STREAM: Record<string, string> = {
  connecting: "Connecting to the live stream…",
  live: "Live",
  reconnecting: "Reconnecting… missed events will replay",
  unavailable: "The live stream is unavailable",
  ended: "This run has ended",
};

function Console({ runId, token }: { runId: string; token: string }) {
  const { run, phase, loadFailed, stopState, canStop, stop } = useRunState(runId, token);
  const { progress, elapsed, error: progressError } = useRunProgress(runId, token);
  const { events, steps, connection, gap, latestMetrics, history } = useRunEvents(runId, token);
  const ended = connection === "ended" || (run !== undefined && run.status !== "running");
  const { actions, error: approvalsError, complete } = usePendingActions(runId, token, ended);
  const [notice, setNotice] = useState("");
  const [confirmStop, setConfirmStop] = useState(false);
  const lastPending = useRef<{ id: number; command: string } | null>(null);

  // A fix still waiting when the run ends is cancelled. It isn't a feed event, but the card
  // shouldn't just vanish: say what happened to it.
  const pending = actions[0];
  useEffect(() => {
    if (pending) lastPending.current = { id: pending.id, command: pending.command };
  }, [pending]);
  useEffect(() => {
    const last = lastPending.current;
    if (!ended || !last) return;
    const decided = events.some((event) =>
      event.type === "gate" && event.action_id === last.id && event.stage !== "proposed");
    if (!decided) setNotice(`${commandTitle(last.command)} was cancelled because the run ended.`);
    lastPending.current = null;
  }, [ended, events]);

  useEffect(() => {
    if (!confirmStop) return;
    const cancel = (event: KeyboardEvent) => { if (event.key === "Escape") setConfirmStop(false); };
    document.addEventListener("keydown", cancel);
    return () => document.removeEventListener("keydown", cancel);
  }, [confirmStop]);

  const responder = run?.responder as Responder | undefined;
  const feed = useMemo(() => buildFeed(events), [events]);
  const agents = useMemo(
    () => (responder ? agentBars(responder, steps, actions.length > 0, ended) : []),
    [responder, steps, actions.length, ended],
  );
  const startedAt = progress ? Date.parse(progress.started_at) : NaN;
  const cap = progress?.time_cap_seconds ?? null;
  const released = run !== undefined && run.status !== "running" && run.phase === run.status;
  const stopping = stopState === "accepted" || stopState === "requesting";
  const phaseLabel = loadFailed ? "Status Unavailable"
    : !phase ? "Loading…"
    : stopping && (phase === "starting" || phase === "running") ? "Stopping"
    : PHASES[phase] ?? phase;

  return (
    <div className="console-page ds">
      <div className="console-bar">
        <div>
          <span className="incident-id mono">RUN #{runId}</span>
          <h1>{run?.title ?? "Loading the scenario…"}</h1>
          <span className={`run-phase ${phase ?? ""}`}>{phaseLabel}</span>
        </div>
        <div className="console-controls">
          <span className="elapsed">
            <small>Elapsed</small>
            <b className="mono" role="timer">
              {formatDuration(elapsed)}{cap ? ` / ${formatDuration(cap)}` : ""}
            </b>
          </span>
          {released ? (
            <Link className="primary console-action" to={`/runs/${runId}/debrief`}>
              Open Debrief <Icon name="arrow" />
            </Link>
          ) : confirmStop && canStop ? (
            <span className="stop-confirm" role="group" aria-label="Confirm stopping the run">
              <b>End this drill?</b>
              <button type="button" className="console-action" autoFocus onClick={() => setConfirmStop(false)}>
                Keep Running
              </button>
              <button
                type="button"
                className="console-action danger"
                onClick={() => { setConfirmStop(false); void stop(); }}
              >
                <Icon name="stop" /> Stop Run
              </button>
            </span>
          ) : (
            <button
              type="button"
              className="console-action"
              aria-disabled={!canStop}
              onClick={() => { if (canStop) setConfirmStop(true); }}
            >
              <Icon name="stop" /> {stopping ? "Stopping…" : "Stop Run"}
            </button>
          )}
        </div>
      </div>
      {(stopState === "failed" && canStop) || progressError ? (
        <p className="console-warning" role="alert">
          {stopState === "failed" ? "Couldn’t confirm the stop request. Try again." : "Timing updates are unavailable. Showing the last snapshot."}
        </p>
      ) : null}
      <div className="console-grid">
        <ServicePanel
          latest={latestMetrics}
          history={history}
          thresholds={(run?.alert_thresholds ?? {}) as Thresholds}
          stale={connection !== "live" || gap}
          responder={responder}
          toolCalls={{ used: progress?.tool_calls_used, cap: progress?.tool_calls_cap }}
          cost={progress?.cost_usd}
          detection={progress?.detection_seconds}
          mitigation={progress?.mitigation_seconds}
        />
        <ActivityFeed items={feed} startedAt={startedAt} status={STREAM[connection] ?? ""} agents={agents} />
        <ApprovalPanel
          action={actions[0]}
          waiting={actions.length}
          token={token}
          events={events}
          startedAt={startedAt}
          unavailable={approvalsError}
          autoApprove={responder === "runbook"}
          ended={ended}
          notice={notice}
          onDecision={(id, message) => { complete(id); setNotice(message); }}
        />
      </div>
    </div>
  );
}

export default function LiveConsole() {
  const { runId } = useParams();
  const session = useContext(FirebaseSession);
  // Preview mode has no sign-in; its fake API ignores the token.
  const token = isLauncherPreview ? "preview" : session?.token;

  if (!runId || !token) {
    return (
      <div className="ds page-title">
        <div>
          <h1>Live Console</h1>
          <p>Your session couldn’t be refreshed. Sign out and sign in again.</p>
        </div>
      </div>
    );
  }
  return <Console key={`${runId}:${session?.uid ?? "preview"}`} runId={runId} token={token} />;
}
