import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router";
import { isLauncherPreview } from "../api/client";
import { resetEnvironment } from "../api/launcher";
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
  const { events, steps, connection, gap, readings } = useRunEvents(runId, token);
  const ended = connection === "ended" || (run !== undefined && run.status !== "running");
  const { actions, error: approvalsError, complete } = usePendingActions(runId, token, ended);
  const [notice, setNotice] = useState("");
  const [confirmStop, setConfirmStop] = useState(false);
  const [resetState, setResetState] = useState<"idle" | "resetting" | "failed">("idle");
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
  // Cleanup couldn't restore the environment, so the run still holds it and Stop has nothing
  // left to do. Reset (POST /environment/reset) ends the run and returns every service to
  // baseline; it is the way out, since the navigation lock keeps the Launcher's Reset away.
  const needsReset = phase === "recovery_required" && !released;
  async function reset() {
    setResetState("resetting");
    try {
      await resetEnvironment(AbortSignal.timeout(60000), isLauncherPreview ? undefined : token);
      setResetState("idle");
    } catch {
      setResetState("failed");
    }
  }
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
            // replace: the Debrief takes the console's place in history, so Back can't return to it.
            <Link className="primary console-action" to={`/runs/${runId}/debrief`} replace>
              Open Debrief <Icon name="arrow" />
            </Link>
          ) : needsReset ? (
            <button
              type="button"
              className="console-action danger"
              aria-disabled={resetState === "resetting"}
              onClick={() => { if (resetState !== "resetting") void reset(); }}
            >
              {resetState === "resetting" ? "Resetting…" : "Reset Environment"}
            </button>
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
      {needsReset && (
        <p className="console-warning" role="alert">
          {resetState === "failed"
            ? "The environment isn’t back to normal yet. Wait a few seconds and reset again."
            : "Cleanup couldn’t restore the environment after this run. Reset it to end the run and free the environment."}
        </p>
      )}
      {(stopState === "failed" && canStop) || progressError ? (
        <p className="console-warning" role="alert">
          {stopState === "failed" ? "Couldn’t confirm the stop request. Try again." : "Timing updates are unavailable. Showing the last snapshot."}
        </p>
      ) : null}
      <div className="console-grid">
        <ServicePanel
          readings={readings}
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
          runId={Number(runId)}
          diagnosis={run === undefined ? undefined : run.diagnosis ?? null}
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
