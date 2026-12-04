import { useContext, useEffect, useState } from "react";
import { Link, useLocation, useParams } from "react-router";
import { api, isLauncherPreview } from "../api/client";
import { listResponders } from "../api/launcher";
import type { components } from "../api/schema";
import { FirebaseSession } from "../auth/firebase";
import IncidentTimeline from "../components/debrief/IncidentTimeline";
import PostmortemView from "../components/PostmortemView";
import { commandTitle } from "../console/consoleModel";
import { letterGrade } from "../debrief/grades";
import { debriefEntry } from "../navigation";
import {
  DIFFICULTY_NAMES,
  MODE_NAMES,
  OUTCOME_NAMES,
  RESPONDER_NAMES,
} from "../labels";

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

// Whose diagnosis the responder's is, by responder.
const RESPONDER_DIAGNOSIS: Record<RunReport["responder"], string> = {
  runbook: "Runbook’s Diagnosis",
  single: "Agent’s Diagnosis",
  multi: "Team’s Diagnosis",
};

const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });

function clock(seconds: number | null | undefined, padMinutes = false) {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return null;
  const total = Math.round(seconds);
  const minutes = String(Math.floor(total / 60));
  return `${padMinutes ? minutes.padStart(2, "0") : minutes}:${String(total % 60).padStart(2, "0")}`;
}

function elapsed(start?: string, end?: string | null) {
  return start && end ? clock((Date.parse(end) - Date.parse(start)) / 1000) : null;
}

function number(value: number) {
  return value.toLocaleString(undefined, { maximumFractionDigits: 2 });
}

function Verdict({ correct, pending }: { correct: boolean | null | undefined; pending: boolean }) {
  if (correct == null) return pending ? <dd className="debrief-pending">Grading Pending</dd> : null;
  return (
    <dd className={correct ? "debrief-correct" : "debrief-incorrect"}>
      {correct && <span aria-hidden="true">✓ </span>}{correct ? "Correct" : "Incorrect"}
    </dd>
  );
}

function ScoreCard({ label, score, caption, graded = false }: {
  label: string; score?: number | null; caption?: string; graded?: boolean;
}) {
  const grade = letterGrade(score);
  return (
    <div>
      <dt>{label}</dt>
      <dd>{score == null ? "—" : <>
        {number(score)}<small>/100</small>
        <span className="debrief-score-track" aria-hidden="true">
          <span style={{ width: `${Math.max(0, Math.min(100, score))}%` }} />
        </span>
      </>}</dd>
      {grade && (
        <dd className="debrief-grade">
          <b>{grade.letter}</b>{graded && <> · {grade.caption}</>}
        </dd>
      )}
      {score != null && caption && <dd className="debrief-score-caption">{caption}</dd>}
    </div>
  );
}

function DecisionReview({ report, number: sectionNumber }: { report: RunReport; number: string }) {
  return (
    <section className="launcher-panel">
      <h2><span className="debrief-section-number" aria-hidden="true">{sectionNumber}</span>Decision Review</h2>
      {report.trainee_decisions.length ? (
        <div className="debrief-decisions" role="region" aria-label="Decision review table" tabIndex={0}>
          <table>
            <thead><tr>
              <th scope="col" aria-label="Time into run">Time</th>
              {["Proposal", "Your Call", "Took", "Grade", "Why"].map((column) =>
                <th scope="col" key={column}>{column}</th>)}
            </tr></thead>
            <tbody>{report.trainee_decisions.map((decision) => (
              <tr key={decision.id}>
                <td className="mono">{elapsed(report.started_at, decision.decided_at) ?? "—"}</td>
                <th scope="row">{commandTitle(decision.command)}<code>{decision.command}</code></th>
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
      ) : <p>You didn’t decide on any proposed fixes in this run.</p>}
    </section>
  );
}

function RunDebrief({ runId, token }: { runId: number; token: string }) {
  // Opened from Run History (later, Benchmark), the header offers a way back to it.
  const entry = debriefEntry(useLocation().state);
  const [state, setState] = useState<ReportState>({ kind: "loading" });
  const [lastReport, setLastReport] = useState<RunReport>();
  const [attempt, setAttempt] = useState(0);
  const [scribeOn, setScribeOn] = useState<boolean>();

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

  // The Scribe is an AI responder too: without the AI responders there's no postmortem.
  useEffect(() => {
    const controller = new AbortController();
    listResponders(AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]), isLauncherPreview ? undefined : token)
      .then((available) => setScribeOn(available.includes("single")))
      .catch(() => {});
    return () => controller.abort();
  }, [token]);

  function refresh() {
    setState({ kind: "loading" });
    setAttempt((previous) => previous + 1);
  }

  const feedback = state.kind === "loading" ? (
    <p role="status">{lastReport ? "Refreshing the report…" : "Loading the debrief…"}</p>
  ) : state.kind === "error" ? (
    <div className="debrief-feedback">
      <p role="alert">{state.message}</p>
      <button type="button" className="secondary" onClick={refresh}>Retry</button>
    </div>
  ) : null;
  if (!lastReport) return feedback;
  const report = lastReport;
  const metrics = report.metrics;
  const pending = report.grading_pending;
  // The runbook is the special case: it approves its own fixes, so there are no decisions to
  // review or score. Its only LLM cost is the postmortem.
  const runbook = report.responder === "runbook";
  const reviewsDecisions = report.mode === "training" && !runbook;
  const decoys = Object.entries(report.answer_key?.decoy_explanations ?? {});
  const gradedDecisions = report.trainee_decisions.filter(({ correct }) => correct != null);
  const correctDecisions = gradedDecisions.filter(({ correct }) => correct).length;
  const traineeCaption = gradedDecisions.length
    ? `${correctDecisions} of ${gradedDecisions.length} graded decisions correct` +
      (report.trainee_diagnosis?.correct ? " · +10 diagnosis bonus" : "")
    : undefined;
  const responderCaption = [
    metrics?.r_diagnosis_correct == null ? null
      : metrics.r_diagnosis_correct ? "Correct diagnosis" : "Incorrect diagnosis",
    metrics?.wasted_fixes == null ? null
      : `${metrics.wasted_fixes} wasted ${metrics.wasted_fixes === 1 ? "fix" : "fixes"}`,
  ].filter(Boolean).join(" · ");
  const rows: [string, string | null][] = [
    ["Time to Detect", metrics?.time_to_detect_s == null ? null : `${number(metrics.time_to_detect_s)} s`],
    ["Time to Mitigate", clock(metrics?.time_to_mitigate_s)],
    ["Decoys Followed", metrics?.decoys_followed == null ? null : String(metrics.decoys_followed)],
    ["Wasted Fixes", metrics?.wasted_fixes == null ? null : String(metrics.wasted_fixes)],
    ["Tool Calls", metrics?.tool_calls == null ? null
      : report.tool_calls_cap != null ? `${metrics.tool_calls} / ${report.tool_calls_cap}` : String(metrics.tool_calls)],
    // The responder's model calls plus the Scribe's postmortem (US-08). A runbook run has no
    // responder cost, but its postmortem still costs something.
    ["LLM Cost", llmCost(metrics?.cost_usd, report.postmortem_cost_usd)],
  ];
  // Sections are numbered in the order they appear; the runbook skips Decision Review.
  const numbers = ["01", "02", ...(reviewsDecisions ? ["03"] : [])];
  const next = (index: number) => String(numbers.length + index).padStart(2, "0");
  const guess = report.trainee_diagnosis;
  return (
    <>
      <header className="debrief-run">
        <div>
          <span className="eyebrow">INCIDENT DEBRIEF · RUN #{report.id}</span>
          <h1>{report.scenario.title}</h1>
          <p>
            <time dateTime={report.ended_at}>{dateFormat.format(new Date(report.ended_at))}</time>
            {" · "}{DIFFICULTY_NAMES[report.scenario.difficulty]}
            {" · "}{RESPONDER_NAMES[report.responder]}{" · "}{MODE_NAMES[report.mode]}
          </p>
        </div>
        <div className="debrief-actions">
          {entry.returnTo && (
            <Link className="secondary" to={entry.returnTo.path}>
              <span aria-hidden="true">←</span> Back to {entry.returnTo.label}
            </Link>
          )}
          {entry.showNewDrill !== false && <Link className="secondary" to="/">＋ New Drill</Link>}
        </div>
      </header>
      {feedback}
      <dl className="debrief-summary" aria-label="Run results">
        {reviewsDecisions && (
          <ScoreCard label="Your Score" score={pending ? null : report.trainee_score} caption={traineeCaption} graded />
        )}
        <ScoreCard label="Responder Score" score={pending ? null : metrics?.responder_score} caption={responderCaption} />
        <div><dt>Outcome</dt><dd className="debrief-outcome" data-outcome={report.status}>{OUTCOME_NAMES[report.status]}</dd></div>
        <div><dt>Time to Recover</dt><dd className="mono">{metrics?.recovered
          ? clock(metrics.time_to_mitigate_s, true) ?? "—" : "—"}</dd></div>
      </dl>
      {pending && <p role="status">Grading is still in progress. Refresh in a moment for scores.</p>}
      <div className="debrief-comparison">
        <section className="launcher-panel">
          <h2><span className="debrief-section-number" aria-hidden="true">01</span>Answer Key</h2>
          {report.answer_key ? (
            <>
              <p className="debrief-root-cause">{report.answer_key.true_cause}</p>
              <p className="debrief-fix">
                <span>Correct Fix</span>
                <b>{commandTitle(report.answer_key.correct_fix)}</b>
                <code>{report.answer_key.correct_fix}</code>
              </p>
            </>
          ) : <p>No answer key was recorded.</p>}
        </section>
        <section className="launcher-panel">
          <h2><span className="debrief-section-number" aria-hidden="true">02</span>Diagnosis Comparison</h2>
          <dl className="debrief-diagnoses">
            <div>
              <dt>Your Diagnosis</dt>
              <dd>{guess ? guess.text : "You didn’t write a diagnosis during this run. That’s fine: it’s optional."}</dd>
              {guess && guess.correct != null && <Verdict correct={guess.correct} pending={pending} />}
              {guess && (
                <dd className="debrief-hint">
                  {guess.correct === true ? "+10 bonus added to Your Score."
                    : guess.correct === false ? "No bonus this time, and no penalty."
                    : "Not graded yet. Once AI grading is on, a correct diagnosis earns a +10 bonus."}
                </dd>
              )}
            </div>
            <div>
              <dt>{RESPONDER_DIAGNOSIS[report.responder]}</dt>
              <dd>{report.diagnosis ?? "No diagnosis was recorded."}</dd>
              {report.diagnosis && <Verdict correct={pending ? null : metrics?.r_diagnosis_correct} pending={pending} />}
            </div>
            <div>
              <dt>Actual Fault</dt>
              <dd>{report.answer_key?.true_cause ?? "Unavailable"}</dd>
            </div>
          </dl>
        </section>
      </div>
      {reviewsDecisions && <DecisionReview report={report} number="03" />}
      <div className="debrief-investigation">
        <div className="debrief-evidence-panels">
          <IncidentTimeline runId={runId} token={token} startedAt={report.started_at} endedAt={report.ended_at} number={next(1)} />
          {decoys.length > 0 && (
            <section className="launcher-panel debrief-decoys">
              <h2><span className="debrief-section-number" aria-hidden="true">{next(2)}</span>
                {decoys.length === 1 ? "Why the Decoy Looked Real" : "Why the Decoys Looked Real"}</h2>
              <dl>
                {decoys.map(([kind, explanation]) => (
                  <div key={kind}>
                    <dt className={decoys.length === 1 ? "visually-hidden" : undefined}>{decoyName(kind)}</dt>
                    <dd>{explanation}</dd>
                  </div>
                ))}
              </dl>
            </section>
          )}
        </div>
        <section className="launcher-panel debrief-metrics-panel">
          <h2>{runbook ? "Runbook Metrics" : "Responder Metrics"}</h2>
          {metrics ? (
            <dl className="debrief-metrics">
              {rows.map(([label, value]) => (
                <div key={label}><dt>{label}</dt><dd>{value ?? "—"}</dd></div>
              ))}
            </dl>
          ) : <p>Metrics aren’t available yet.</p>}
        </section>
      </div>
      {(pending || !metrics) && state.kind !== "error" && (
        <p><button className="secondary" type="button" onClick={refresh} disabled={state.kind === "loading"}>
          Refresh Report
        </button></p>
      )}
      <PostmortemView runId={runId} token={token} scribeOn={scribeOn} number={next(decoys.length ? 3 : 2)}
        startedAt={report.started_at} endedAt={report.ended_at} />
    </>
  );
}

function llmCost(...parts: (string | number | null | undefined)[]): string | null {
  const known = parts.filter((part) => part != null).map(Number).filter(Number.isFinite);
  return known.length ? `$${known.reduce((sum, part) => sum + part, 0).toFixed(4)}` : null;
}

/** "d1_noisy_warnings" -> "Noisy Warnings". */
function decoyName(kind: string) {
  return kind.replace(/^[a-z][0-9]+_/, "").split("_").map((word) => word.charAt(0).toUpperCase() + word.slice(1)).join(" ");
}

export default function Debrief() {
  const { runId } = useParams();
  const signedIn = useContext(FirebaseSession);
  // Preview mode (npm run dev:preview) has no sign-in; its fake backend ignores the token.
  const session = isLauncherPreview ? { uid: "preview", token: "preview" } : signedIn;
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
