import { useContext, useEffect, useState } from "react";
import { Link } from "react-router";
import { api } from "../api/client";
import type { components } from "../api/schema";
import { FirebaseSession } from "../auth/firebase";

type History = components["schemas"]["RunHistory"];
type Responder = components["schemas"]["Responder"];
type Mode = components["schemas"]["RunMode"];

const pageSize = 25;
const responders: Record<Responder, string> = {
  runbook: "Runbook",
  single: "Single agent",
  multi: "Multi-agent",
};
const modes: Record<Mode, string> = { training: "Training", benchmark: "Benchmark" };

function HistoryWorkspace({ token }: { token: string }) {
  const [scenario, setScenario] = useState("");
  const [responder, setResponder] = useState<Responder | "">("");
  const [mode, setMode] = useState<Mode | "">("");
  const [page, setPage] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [history, setHistory] = useState<History>();
  const [options, setOptions] = useState<History["scenarios"]>([]);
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
      } catch {
        if (!controller.signal.aborted) setError("Couldn’t load run history.");
      }
    }

    void load();
    return () => controller.abort();
  }, [token, scenario, responder, mode, page, attempt]);

  return (
    <section className="launcher-panel" aria-label="Completed runs">
      <div className="history-filters" aria-label="Run history filters">
        <label>
          Scenario
          <select value={scenario} onChange={({ target }) => {
            setScenario(target.value);
            setPage(0);
          }}>
            <option value="">All scenarios</option>
            {options.map(({ id, title }) => <option key={id} value={id}>{title}</option>)}
          </select>
        </label>
        <label>
          Responder
          <select value={responder} onChange={({ target }) => {
            setResponder(target.value as Responder | "");
            setPage(0);
          }}>
            <option value="">All responders</option>
            {Object.entries(responders).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
          </select>
        </label>
        <label>
          Mode
          <select value={mode} onChange={({ target }) => {
            setMode(target.value as Mode | "");
            setPage(0);
          }}>
            <option value="">All modes</option>
            {Object.entries(modes).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
          </select>
        </label>
      </div>

      {error ? (
        <>
          <p role="alert">{error}</p>
          <button type="button" onClick={() => setAttempt((n) => n + 1)}>Retry</button>
        </>
      ) : !history ? <p role="status">Loading run history…</p> : (
        <>
          {history.runs.length === 0 ? (
            <p>{scenario || responder || mode
              ? "No completed runs match these filters."
              : "You haven’t completed any runs yet."}</p>
          ) : (
            <div className="history-table">
              <table aria-label="Completed run history">
                <thead>
                  <tr>
                    <th scope="col">Scenario</th>
                    <th scope="col">Responder</th>
                    <th scope="col">Mode</th>
                    <th scope="col">Outcome</th>
                    <th scope="col">Finished</th>
                    <th scope="col">Debrief</th>
                  </tr>
                </thead>
                <tbody>
                  {history.runs.map((run) => (
                    <tr key={run.id}>
                      <td>{run.scenario.title}</td>
                      <td>{responders[run.responder]}</td>
                      <td>{modes[run.mode]}</td>
                      <td>{run.status.replaceAll("_", " ")}</td>
                      <td><time dateTime={run.ended_at}>{new Date(run.ended_at).toLocaleString()}</time></td>
                      <td><Link to={`/runs/${run.id}/debrief`}>Run #{run.id}</Link></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {(page > 0 || history.has_more) && (
            <div className="history-pagination">
              <button type="button" disabled={page === 0} onClick={() => setPage((n) => n - 1)}>
                Previous
              </button>
              <span aria-live="polite">Page {page + 1}</span>
              <button type="button" disabled={!history.has_more} onClick={() => setPage((n) => n + 1)}>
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
  const session = useContext(FirebaseSession);
  return (
    <>
      <h1>Run History</h1>
      {session ? <HistoryWorkspace key={session.uid} token={session.token} /> : (
        <p><Link to="/sign-in">Sign in</Link> to see your completed runs.</p>
      )}
    </>
  );
}
