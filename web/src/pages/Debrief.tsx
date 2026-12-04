import { useContext, useEffect, useState } from "react";
import { Link, useParams } from "react-router";
import { api } from "../api/client";
import type { components } from "../api/schema";
import { FirebaseSession } from "../auth/firebase";
import PostmortemView from "../components/PostmortemView";
import IncidentReplay from "./IncidentReplay";
import "./Debrief.css";

type RunReport = components["schemas"]["RunReport"];
type ReportState =
  | { kind: "loading" }
  | { kind: "ready" }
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
  return typeof value === "number" ? value.toLocaleString(undefined, { maximumFractionDigits: 2 }) : value;
}

const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const responderLabels: Record<RunReport["responder"], string> = {
  runbook: "Runbook bot", single: "Single agent", multi: "3-agent team",
};

function clock(seconds: number | null | undefined, padMinutes = false) {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return null;
  const total = Math.round(seconds);
  const minutes = String(Math.floor(total / 60));
  return `${padMinutes ? minutes.padStart(2, "0") : minutes}:${String(total % 60).padStart(2, "0")}`;
}

function elapsed(start?: string, end?: string | null) {
  return start && end ? clock((Date.parse(end) - Date.parse(start)) / 1000) : null;
}

function ScoreCard({ label, score, caption }: { label: string; score?: number | null; caption?: string }) {
  return (
    <div>
      <dt>{label}</dt>
      <dd>{score == null ? "—" : <>
        {showMetric(score)}<small>/100</small>
        <span className="debrief-score-track" aria-hidden="true">
          <span style={{ width: `${Math.max(0, Math.min(100, score))}%` }} />
        </span>
      </>}</dd>
      {score != null && caption && <dd className="debrief-score-caption">{caption}</dd>}
    </div>
  );
}

function DecisionReview({ report }: { report: RunReport }) {
  return (
    <section className="launcher-panel">
      <h2><span className="debrief-section-number" aria-hidden="true">03</span>Decision review</h2>
      {report.trainee_decisions.length ? (
        <div className="debrief-decisions" role="region" aria-label="Decision review table" tabIndex={0}>
          <table>
            <thead><tr>
              <th scope="col" aria-label="Time into run">Time</th>
              {["Proposal", "Your call", "Took", "Grade", "Why"].map((column) =>
                <th scope="col" key={column}>{column}</th>)}
            </tr></thead>
            <tbody>{report.trainee_decisions.map((decision) => (
              <tr key={decision.id}>
                <td className="mono">{elapsed(report.started_at, decision.decided_at) ?? "—"}</td>
                <th scope="row"><code>{decision.command}</code></th>
                <td><strong>{decision.verdict === "approve" ? "Approved" : "Denied"}</strong></td>
                <td className="mono">{elapsed(decision.shown_at, decision.decided_at) ?? "—"}</td>
                <td className={decision.correct == null ? undefined : decision.correct ? "debrief-correct" : "debrief-incorrect"}>
                  {decision.correct === true && <span className="debrief-decision-check" aria-hidden="true">✓</span>}
                  {decision.correct == null ? report.grading_pending ? "Pending" : "Ungraded"
                    : decision.correct ? "Correct" : "Incorrect"}
                </td>
                <td>{decision.grade_reason}{decision.trainee_reason && <p>Your reason: {decision.trainee_reason}</p>}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      ) : <p>No trainee decisions were recorded.</p>}
    </section>
  );
}

function RunDebrief({ runId, token }: { runId: number; token: string }) {
  const [state, setState] = useState<ReportState>({ kind: "loading" });
  const [lastReport, setLastReport] = useState<RunReport>();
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
        if (response.ok && data) {
          setLastReport(data);
          setState({ kind: "ready" });
        } else {
          if (response.status in messages) setLastReport(undefined);
          setState({ kind: "error", message: messages[response.status] ?? "Couldn’t load the debrief." });
        }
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

  const feedback = state.kind === "loading" ? (
    <p role="status">{lastReport ? "Refreshing report…" : "Loading debrief…"}</p>
  ) : state.kind === "error" ? (
    <div className="debrief-feedback">
      <p role="alert">{state.message}</p>
      <button type="button" className="secondary" onClick={refresh}>Retry</button>
    </div>
  ) : null;
  if (!lastReport) return feedback;
  const report = lastReport;
  const metrics = report.metrics;
  const decoys = Object.entries(report.answer_key?.decoy_explanations ?? {});
  const gradedDecisions = report.trainee_decisions.filter(({ correct }) => correct != null);
  const correctDecisions = gradedDecisions.filter(({ correct }) => correct).length;
  const traineeCaption = gradedDecisions.length
    ? `${correctDecisions} of ${gradedDecisions.length} reviewed decisions correct`
    : undefined;
  const responderCaption = [
    metrics?.r_diagnosis_correct == null ? null
      : metrics.r_diagnosis_correct ? "Correct diagnosis" : "Incorrect diagnosis",
    metrics?.wasted_fixes == null ? null
      : `${metrics.wasted_fixes} wasted ${metrics.wasted_fixes === 1 ? "fix" : "fixes"}`,
  ].filter(Boolean).join(" · ");
  const rows = [
    ["Time to detect", metrics?.time_to_detect_s == null ? null : `${showMetric(metrics.time_to_detect_s)} s`],
    ["Time to mitigate", clock(metrics?.time_to_mitigate_s)],
    ["Decoys followed", metrics?.decoys_followed],
    ["Wasted fixes", metrics?.wasted_fixes],
    ["Tool calls", metrics?.tool_calls != null && report.tool_calls_cap != null
      ? `${metrics.tool_calls} / ${report.tool_calls_cap}` : metrics?.tool_calls],
    ["LLM cost", metrics?.cost_usd == null ? null : `$${metrics.cost_usd}`],
  ] as const;
  return (
    <>
      <header className="debrief-run">
        <div>
          <h1>{report.scenario?.title ?? `Run #${report.id}`}</h1>
          <p><span className="eyebrow">INCIDENT DEBRIEF</span>{" · "}
            <time dateTime={report.ended_at}>{dateFormat.format(new Date(report.ended_at))}</time>
            {report.scenario && <> · {report.scenario.difficulty}</>}
            {" · "}{responderLabels[report.responder]}{" · "}{report.mode}
          </p>
        </div>
        <Link className="secondary" to="/">＋ New drill</Link>
      </header>
      {feedback}
      <dl className="debrief-summary" aria-label="Run results">
        {report.mode === "training" && (
          <ScoreCard label="Your score" score={report.trainee_score} caption={traineeCaption} />
        )}
        <ScoreCard label="Responder score" score={report.grading_pending ? null : metrics?.responder_score}
          caption={responderCaption} />
        <div><dt>Outcome</dt><dd className="debrief-outcome">{report.status.replaceAll("_", " ")}</dd></div>
        <div><dt>Time to recover</dt><dd className="mono">{metrics?.recovered
          ? clock(metrics.time_to_mitigate_s, true) ?? "—" : "—"}</dd></div>
      </dl>
      {report.grading_pending && <p role="status">Grading is pending.</p>}
      <div className="debrief-comparison">
        <section className="launcher-panel">
          <h2><span className="debrief-section-number" aria-hidden="true">01</span>Answer key</h2>
          {report.answer_key ? (
            <>
              <p className="debrief-root-cause">{report.answer_key.true_cause}</p>
              <p className="debrief-fix"><span>Correct fix</span><code>{report.answer_key.correct_fix}</code></p>
              {!!report.cause_chain?.length && (
                <ol className="debrief-cause-chain" aria-label="Cause chain">
                  {report.cause_chain.map((step, index) => (
                    <li key={step}>{index > 0 && <span aria-hidden="true">→</span>}{step}</li>
                  ))}
                </ol>
              )}
            </>
          ) : <p>No answer key was recorded.</p>}
        </section>
        <section className="launcher-panel">
          <h2><span className="debrief-section-number" aria-hidden="true">02</span>Diagnosis comparison</h2>
          <dl className="debrief-diagnoses">
            {report.mode === "training" && (
              <div>
                <dt>Your diagnosis</dt>
                <dd>Trainee diagnosis isn’t collected yet.</dd>
              </div>
            )}
            <div>
              <dt>Agents’ diagnosis</dt>
              <dd>{report.diagnosis ?? "No diagnosis was recorded."}</dd>
              {report.diagnosis && !report.grading_pending && metrics?.r_diagnosis_correct != null && (
                <dd className={metrics.r_diagnosis_correct ? "debrief-correct" : "debrief-incorrect"}>
                  {metrics.r_diagnosis_correct && <span aria-hidden="true">✓ </span>}
                  {metrics.r_diagnosis_correct ? "Correct" : "Incorrect"}
                </dd>
              )}
            </div>
            <div>
              <dt>Actual fault</dt>
              <dd>{report.answer_key?.true_cause ?? "Unavailable"}</dd>
              {report.answer_key && <dd className="debrief-correct"><span aria-hidden="true">✓ </span>Confirmed</dd>}
            </div>
          </dl>
        </section>
      </div>
      {report.mode === "training" && <DecisionReview report={report} />}
      <div className="debrief-investigation">
        <div className="debrief-evidence-panels">
          <IncidentReplay runId={runId} token={token} />
          {decoys.length > 0 && (
            <section className="launcher-panel debrief-decoys">
              <h2><span className="debrief-section-number" aria-hidden="true">05</span>Why the decoy looked real</h2>
              <dl>
                {decoys.map(([kind, explanation]) => (
                  <div key={kind}>
                    <dt className={decoys.length === 1 ? "visually-hidden" : undefined}>
                      {kind.replace(/^[a-z][0-9]+_/, "").replaceAll("_", " ")}
                    </dt>
                    <dd>{explanation}</dd>
                  </div>
                ))}
              </dl>
            </section>
          )}
        </div>
        <section className="launcher-panel debrief-metrics-panel">
          <h2>Responder metrics</h2>
          {metrics ? (
            <dl className="debrief-metrics">
              {rows.map(([label, value]) => (
                <div key={label}><dt>{label}</dt><dd>{value == null ? "—" : showMetric(value)}</dd></div>
              ))}
            </dl>
          ) : <p>Metrics aren’t available yet.</p>}
        </section>
      </div>
      {(report.grading_pending || !metrics) && state.kind !== "error" && (
        <p><button className="secondary" type="button" onClick={refresh} disabled={state.kind === "loading"}>
          Refresh report
        </button></p>
      )}
      <PostmortemView runId={runId} token={token} />
      <nav className="debrief-links" aria-label="Debrief navigation">
        <Link className="secondary" to="/runs">Run history</Link>
        <Link className="secondary" to={`/runs/${runId}`}>Back to run</Link>
      </nav>
    </>
  );
}

export default function Debrief() {
  const { runId } = useParams();
  const session = useContext(FirebaseSession);
  const id = runId && /^[1-9][0-9]*$/.test(runId) ? Number(runId) : NaN;
  const validId = Number.isSafeInteger(id) && id <= 2147483647;
  return (
    <section className="ds debrief-page" aria-label="Incident debrief">
      {!validId ? <p>Run not found.</p> : !session ? (
        <p><Link className="secondary" to="/sign-in">Sign in</Link> to view the debrief.</p>
      ) : <RunDebrief key={`${id}:${session.uid}`} runId={id} token={session.token} />}
    </section>
  );
}
