import { useContext, useEffect, useState } from "react";
import { Link, useParams } from "react-router";
import { api } from "../api/client";
import type { components } from "../api/schema";
import { FirebaseSession } from "../auth/firebase";
import PostmortemView from "../components/PostmortemView";

type RunReport = components["schemas"]["RunReport"];
type ReportState =
  | { kind: "loading" }
  | { kind: "ready"; report: RunReport }
  | { kind: "error"; message: string };

const messages: Record<number, string> = {
  401: "Sign in to view this debrief.",
  403: "You don’t have access to this run.",
  404: "Run not found.",
  409: "The debrief is available after the run finishes.",
};

function showMetric(value: number | string | boolean | null | undefined): string {
  if (value == null) return "Unavailable";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return String(value);
}

function RunDebrief({ runId, token }: { runId: number; token: string }) {
  const [state, setState] = useState<ReportState>({ kind: "loading" });
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const deadline = window.setTimeout(() => {
      if (controller.signal.aborted) return;
      controller.abort();
      setState({ kind: "error", message: "The debrief request timed out." });
    }, 8000);

    async function load() {
      try {
        const { data, response } = await api.GET("/runs/{run_id}/report", {
          params: { path: { run_id: runId } },
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal,
          cache: "no-store",
          redirect: "error",
        });
        if (controller.signal.aborted) return;
        setState(response.ok && data
          ? { kind: "ready", report: data }
          : { kind: "error", message: messages[response.status] ?? "Couldn’t load the debrief." });
      } catch {
        if (!controller.signal.aborted) {
          setState({ kind: "error", message: "Couldn’t load the debrief." });
        }
      } finally {
        window.clearTimeout(deadline);
      }
    }

    void load();
    return () => {
      window.clearTimeout(deadline);
      controller.abort();
    };
  }, [runId, token, attempt]);

  function refresh() {
    setState({ kind: "loading" });
    setAttempt((previous) => previous + 1);
  }

  if (state.kind === "loading") return <p role="status">Loading debrief…</p>;
  if (state.kind === "error") {
    return (
      <>
        <p role="alert">{state.message}</p>
        <button type="button" onClick={refresh}>Retry</button>
      </>
    );
  }

  const { report } = state;
  const metrics = report.metrics;
  const decoys = Object.entries(report.answer_key?.decoy_explanations ?? {});
  const rows = [
    ["Responder score", metrics?.responder_score],
    ["Recovered", metrics?.recovered],
    ["Diagnosis correct", metrics?.r_diagnosis_correct],
    ["Time to detect (s)", metrics?.time_to_detect_s],
    ["Time to mitigate (s)", metrics?.time_to_mitigate_s],
    ["Decoys followed", metrics?.decoys_followed],
    ["Wasted fixes", metrics?.wasted_fixes],
    ["Tool calls", metrics?.tool_calls],
    ["Cost (USD)", metrics?.cost_usd],
  ] as const;
  return (
    <>
      <p>Run #{report.id} · {report.responder} · {report.status.replaceAll("_", " ")}</p>
      <div className="debrief-comparison">
        <section className="launcher-panel">
          <h2>Answer key</h2>
          {report.answer_key ? (
            <dl>
              <dt>Root cause</dt>
              <dd>{report.answer_key.true_cause}</dd>
              <dt>Expected fix</dt>
              <dd>{report.answer_key.correct_fix.replaceAll("_", " ")}</dd>
            </dl>
          ) : <p>No answer key was recorded.</p>}
        </section>
        <section className="launcher-panel">
          <h2>Responder diagnosis</h2>
          <p>{report.diagnosis ?? "No diagnosis was recorded."}</p>
        </section>
      </div>
      <section className="launcher-panel">
        <h2>Responder metrics</h2>
        {metrics ? (
          <dl className="debrief-metrics">
            {rows.map(([label, value]) => (
              <div key={label}><dt>{label}</dt><dd>{showMetric(value)}</dd></div>
            ))}
          </dl>
        ) : (
          <>
            <p>Metrics aren’t available yet.</p>
          </>
        )}
      </section>

      {report.mode === "training" && (
        <section className="launcher-panel debrief-section">
          <h2>Trainee decisions</h2>
          {report.trainee_decisions.length === 0 ? <p>No trainee decisions were recorded.</p> : (
            <ol>
              {report.trainee_decisions.map((decision) => (
                <li key={decision.id}>
                  <strong>{decision.command.replaceAll("_", " ")}</strong>
                  {" · "}{decision.verdict === "approve" ? "Approved" : "Denied"}
                  {" · "}{decision.correct == null
                    ? report.grading_pending ? "Pending" : "Ungraded"
                    : decision.correct ? "Correct" : "Incorrect"}
                  <p>{decision.grade_reason}</p>
                  {decision.trainee_reason && <p>Your reason: {decision.trainee_reason}</p>}
                </li>
              ))}
            </ol>
          )}
        </section>
      )}

      <section className="launcher-panel debrief-section">
        <h2>Decoy explanations</h2>
        {decoys.length > 0 ? (
          <dl>
            {decoys.map(([kind, explanation]) => (
              <div key={kind}>
                <dt>{kind.replace(/^[a-z][0-9]+_/, "").replaceAll("_", " ")}</dt>
                <dd>{explanation}</dd>
              </div>
            ))}
          </dl>
        ) : <p>{report.answer_key ? "No decoys were defined for this run." : "No explanations were recorded."}</p>}
      </section>

      {(report.grading_pending || !metrics) && (
        <p><button type="button" onClick={refresh}>Refresh report</button></p>
      )}
      <PostmortemView runId={runId} token={token} />
    </>
  );
}

export default function Debrief() {
  const { runId } = useParams();
  const session = useContext(FirebaseSession);
  const id = runId && /^[1-9][0-9]*$/.test(runId) ? Number(runId) : NaN;
  const validId = Number.isSafeInteger(id) && id <= 2147483647;

  return (
    <>
      <h1>Debrief</h1>
      {validId && <p><Link to={`/runs/${id}`}>Back to run</Link></p>}
      {!validId ? <p>Run not found.</p> : !session ? (
        <p><Link to="/sign-in">Sign in</Link> to view the debrief.</p>
      ) : <RunDebrief key={`${id}:${session.uid}`} runId={id} token={session.token} />}
    </>
  );
}
