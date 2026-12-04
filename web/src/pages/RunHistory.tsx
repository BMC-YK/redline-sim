import { useContext, useEffect, useState } from "react";
import { Link } from "react-router";
import { api, isLauncherPreview } from "../api/client";
import type { components } from "../api/schema";
import { FirebaseSession } from "../auth/firebase";
import Icon from "../components/Icon";
import { DIFFICULTY_NAMES, MODE_NAMES, OUTCOME_NAMES, RESPONDER_NAMES } from "../labels";
import { FROM_RUN_HISTORY } from "../navigation";

type History = components["schemas"]["RunHistory"];
type Responder = components["schemas"]["Responder"];
type Mode = components["schemas"]["RunMode"];

const pageSize = 25;
const modeFilters = [
  { value: "", label: "All Runs", count: "total" },
  { value: "training", label: "Training", count: "training" },
  { value: "benchmark", label: "Benchmark", count: "benchmark" },
] as const;
const scoreFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const percentFormat = new Intl.NumberFormat(undefined, { style: "percent" });

const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });

function scoreLabel(score: number | null | undefined) {
  return score == null ? "—" : scoreFormat.format(score);
}

function durationLabel(seconds: number | null | undefined) {
  if (seconds == null) return "—";
  const total = Math.round(seconds);
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

function HistorySummary({ summary }: { summary?: History["summary"] }) {
  return (
    <dl className="history-summary" aria-label="All completed runs summary">
      <div><dt>Runs</dt><dd>{summary?.total ?? "—"}</dd><dd>All completed runs</dd></div>
      <div>
        <dt>Recovered</dt>
        <dd>{summary?.total ? percentFormat.format(summary.recovered / summary.total) : "—"}</dd>
        <dd>{summary ? `${summary.recovered} of ${summary.total} runs` : "All completed runs"}</dd>
      </div>
      <div>
        <dt>Avg Trainee Score</dt>
        <dd>{scoreLabel(summary?.average_trainee_score)}</dd><dd>Training runs only</dd>
      </div>
      <div>
        <dt>Avg Time to Mitigate</dt>
        <dd className="mono">{durationLabel(summary?.average_mitigation_seconds)}</dd>
        <dd>Across recovered runs</dd>
      </div>
    </dl>
  );
}

function HistoryWorkspace({ token }: { token: string }) {
  const [scenario, setScenario] = useState("");
  const [responder, setResponder] = useState<Responder | "">("");
  const [mode, setMode] = useState<Mode | "">("");
  const [page, setPage] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [history, setHistory] = useState<History>();
  const [options, setOptions] = useState<History["scenarios"]>([]);
  const [summary, setSummary] = useState<History["summary"]>();
  const [error, setError] = useState<string>();

  useEffect(() => {
    const controller = new AbortController();
    setHistory(undefined);
    setError(undefined);

    async function load() {
      try {
        const { data, response } = await api.GET("/runs", {
          headers: { Authorization: `Bearer ${token}` },
          params: {
            query: {
              spec_id: scenario ? Number(scenario) : undefined,
              responder: responder || undefined,
              mode: mode || undefined,
              limit: pageSize,
              offset: page * pageSize,
            },
          },
          cache: "no-store",
          redirect: "error",
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]),
        });
        if (controller.signal.aborted) return;
        if (!response.ok || !data) {
          setError(response.status === 401 || response.status === 403
            ? "Sign in again to view run history."
            : "Couldn’t load run history.");
          return;
        }
        setHistory(data);
        setOptions(data.scenarios);
        setSummary(data.summary);
      } catch {
        if (!controller.signal.aborted) setError("Couldn’t load run history.");
      }
    }

    void load();
    return () => controller.abort();
  }, [token, scenario, responder, mode, page, attempt]);

  return (
    <section aria-label="Completed runs">
      <HistorySummary summary={summary} />
      <div className="history-toolbar">
        <div className="history-modes" role="group" aria-label="Run mode">
          {modeFilters.map(({ value, label, count }) => (
            <button key={value} type="button" aria-pressed={mode === value} onClick={() => {
              setMode(value);
              setPage(0);
            }}>
              {label}{summary && <span>{summary[count]}</span>}
            </button>
          ))}
        </div>
        <div className="history-selects" role="group" aria-label="Run history filters">
          <select aria-label="Scenario" value={scenario} onChange={({ target }) => {
            setScenario(target.value);
            setPage(0);
          }}>
            <option value="">All Scenarios</option>
            {options.map(({ id, title }) => <option key={id} value={id}>{title}</option>)}
          </select>
          <select aria-label="Responder" value={responder} onChange={({ target }) => {
            setResponder(target.value as Responder | "");
            setPage(0);
          }}>
            <option value="">All Responders</option>
            {Object.entries(RESPONDER_NAMES).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
          </select>
        </div>
      </div>

      {error ? (
        <div className="history-message">
          <p role="alert">{error}</p>
          <button className="secondary" type="button" onClick={() => setAttempt((n) => n + 1)}>Retry</button>
          {page > 0 && (
            <button className="secondary" type="button" onClick={() => setPage((n) => n - 1)}>
              Previous Page
            </button>
          )}
        </div>
      ) : !history ? <p className="history-message" role="status">Loading run history…</p> : (
        <>
          {history.runs.length === 0 ? (
            <p className="history-message">{scenario || responder || mode
              ? "No completed runs match these filters."
              : "You haven’t completed any runs yet."}</p>
          ) : (
            <div className="history-results" role="region" aria-label="Run history table" tabIndex={0}>
              <table aria-label="Completed run history">
                <thead>
                  <tr>
                    <th scope="col">Date</th>
                    <th scope="col">Scenario</th>
                    <th scope="col">Level</th>
                    <th scope="col">Responder</th>
                    <th scope="col">Mode</th>
                    <th scope="col">Outcome</th>
                    <th scope="col">Responder Score</th>
                    <th scope="col">Your Score</th>
                    <th scope="col">Open</th>
                  </tr>
                </thead>
                <tbody>
                  {history.runs.map((run) => (
                    <tr key={run.id}>
                      <td className="mono history-date"><time dateTime={run.ended_at}>{dateFormat.format(new Date(run.ended_at))}</time></td>
                      <th scope="row">{run.scenario.title}</th>
                      <td><span className={`difficulty ${run.difficulty}`}>{DIFFICULTY_NAMES[run.difficulty]}</span></td>
                      <td>{RESPONDER_NAMES[run.responder]}</td>
                      <td><span className="history-mode" data-mode={run.mode}>{MODE_NAMES[run.mode]}</span></td>
                      <td><span className="history-outcome" data-outcome={run.status}>{OUTCOME_NAMES[run.status]}</span></td>
                      <td className="history-score">{scoreLabel(run.responder_score)}</td>
                      <td className="history-score">{scoreLabel(run.trainee_score)}</td>
                      <td><Link to={`/runs/${run.id}/debrief`} state={FROM_RUN_HISTORY} aria-label={`Open debrief for run ${run.id}`}>Open <Icon name="arrow" /></Link></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {(page > 0 || history.has_more) && (
            <div className="history-pagination">
              <button className="secondary" type="button" disabled={page === 0} onClick={() => setPage((n) => n - 1)}>
                Previous
              </button>
              <span aria-live="polite">Page {page + 1}</span>
              <button className="secondary" type="button" disabled={!history.has_more} onClick={() => setPage((n) => n + 1)}>
                Next
              </button>
            </div>
          )}
        </>
      )}
    </section>
  );
}

export default function RunHistory() {
  const signedIn = useContext(FirebaseSession);
  // Preview mode (npm run dev:preview) has no sign-in; its fake backend ignores the token.
  const session = isLauncherPreview ? { uid: "preview", token: "preview" } : signedIn;
  return (
    <section className="ds history-page">
      <div className="page-title">
        <div>
          <span className="eyebrow">PERFORMANCE ARCHIVE</span>
          <h1>Run History</h1>
          <p>Review decisions, track improvement, and revisit every incident.</p>
        </div>
        <Link className="secondary" to="/"><span aria-hidden="true">←</span> Back to Launcher</Link>
      </div>
      {session ? <HistoryWorkspace key={session.uid} token={session.token} /> : (
        <p><Link to="/sign-in">Sign in</Link> to see your completed runs.</p>
      )}
    </section>
  );
}
