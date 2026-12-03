import { useContext, useEffect, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router";
import {
  BenchmarkRequestError,
  listBenchmarks,
  startBenchmark,
  type Benchmark,
} from "../api/benchmarks";
import { activeBenchmark, pollBenchmarkResults } from "../api/benchmarkPolling";
import { listScenarios, type Responder, type Scenario } from "../api/launcher";
import { FirebaseSession } from "../auth/firebase";

const responderOptions: { id: Responder; label: string }[] = [
  { id: "runbook", label: "Runbook" },
  { id: "single", label: "Single agent" },
  { id: "multi", label: "Multi-agent" },
];

function errorMessage(error: unknown, operation: "load" | "start"): string {
  if (error instanceof BenchmarkRequestError) {
    if (error.status === 401 || error.status === 403) {
      return "Sign in again to use benchmarks.";
    }
    if (error.status === 503 || (error.status === 404 && operation === "load")) {
      return "The benchmark service is unavailable.";
    }
    if (error.status === 404) return "One or more selected scenarios are unavailable.";
  }
  return operation === "start"
    ? "Couldn’t confirm the benchmark started. Refresh results before trying again."
    : "Couldn’t load benchmark results.";
}

function isRetryableResultsError(error: unknown): boolean {
  if (error instanceof BenchmarkRequestError) {
    return error.status === 408 || error.status === 429 || error.status >= 500;
  }
  return error instanceof TypeError ||
    (error instanceof DOMException && ["TimeoutError", "AbortError"].includes(error.name));
}

function toggleChoice<T>(current: T[], value: T, checked: boolean): T[] {
  return checked ? [...current, value] : current.filter((item) => item !== value);
}

function BenchmarkResults({ benchmark, scenarios }: { benchmark: Benchmark; scenarios: Scenario[] }) {
  const titleFor = new Map(scenarios.map(({ id, title }) => [id, title]));
  const requested = benchmark.spec_ids.length * benchmark.responders.length * benchmark.repeats;
  const finished = benchmark.runs.filter(({ status }) => status !== "running").length;

  return (
    <article className="benchmark-result">
      <h3>Benchmark #{benchmark.id} · {benchmark.status}</h3>
      <p>{finished} of {requested} runs finished</p>
      {responderOptions.filter(({ id }) => benchmark.responders.includes(id)).map(({ id, label }) => {
        const runs = benchmark.runs.filter((run) => run.responder === id);
        return (
          <div key={id}>
            <h4>{label}</h4>
            {runs.length === 0 ? <p>No runs recorded.</p> : (
              <div className="benchmark-table">
                <table aria-label={`${label} run results`}>
                  <thead>
                    <tr>
                      <th scope="col">Scenario</th>
                      <th scope="col">Run</th>
                      <th scope="col">Status</th>
                      <th scope="col">Recovered</th>
                      <th scope="col">Score</th>
                      <th scope="col">Detect (s)</th>
                      <th scope="col">Mitigate (s)</th>
                      <th scope="col">Cost (USD)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {runs.map((run) => (
                      <tr key={run.run_id}>
                        <td>{titleFor.get(run.spec_id) ?? `Scenario #${run.spec_id}`}</td>
                        <td>{run.run_id}</td>
                        <td>{run.status.replaceAll("_", " ")}</td>
                        <td>{run.recovered == null ? "—" : run.recovered ? "Yes" : "No"}</td>
                        <td>{run.responder_score ?? "—"}</td>
                        <td>{run.time_to_detect_s ?? "—"}</td>
                        <td>{run.time_to_mitigate_s ?? "—"}</td>
                        <td>{run.cost_usd ?? "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        );
      })}
    </article>
  );
}

function BenchmarkWorkspace({ token }: { token: string }) {
  const [scenarios, setScenarios] = useState<Scenario[]>();
  const [scenariosFailed, setScenariosFailed] = useState(false);
  const [specIds, setSpecIds] = useState<number[]>([]);
  const [responders, setResponders] = useState<Responder[]>([]);
  const [repeats, setRepeats] = useState("1");
  const [benchmarks, setBenchmarks] = useState<Benchmark[]>();
  const [resultsError, setResultsError] = useState<string>();
  const [startError, setStartError] = useState<string>();
  const [starting, setStarting] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [retryScenarios, setRetryScenarios] = useState(0);
  const submission = useRef<AbortController | null>(null);
  const hasActiveBenchmark = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    setScenariosFailed(false);
    listScenarios(controller.signal).then(
      (data) => { if (!controller.signal.aborted) setScenarios(data); },
      () => { if (!controller.signal.aborted) setScenariosFailed(true); },
    );
    return () => controller.abort();
  }, [retryScenarios]);

  useEffect(() => pollBenchmarkResults({
    load: (signal) => listBenchmarks(token, signal),
    initiallyActive: hasActiveBenchmark.current,
    isRetryable: isRetryableResultsError,
    onResults(data) {
      hasActiveBenchmark.current = data.some(activeBenchmark);
      setBenchmarks(data);
      setResultsError(undefined);
    },
    onError(error, retrying) {
      setResultsError(retrying
        ? "Couldn’t refresh benchmark results. Retrying…"
        : errorMessage(error, "load"));
    },
  }), [token, refresh]);

  useEffect(() => () => submission.current?.abort(), []);

  const count = Number(repeats);
  const validRepeats = Number.isInteger(count) && count >= 1 && count <= 100;
  const canStart = specIds.length > 0 && responders.length > 0 && validRepeats && !starting;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canStart || submission.current) return;
    const controller = new AbortController();
    submission.current = controller;
    setStarting(true);
    setStartError(undefined);
    try {
      const benchmark = await startBenchmark(
        { spec_ids: specIds, responders, repeats: count },
        token,
        controller.signal,
      );
      if (controller.signal.aborted) return;
      hasActiveBenchmark.current ||= activeBenchmark(benchmark);
      setBenchmarks((current) => [
        ...(current ?? []).filter(({ id }) => id !== benchmark.id),
        benchmark,
      ]);
      setRefresh((previous) => previous + 1);
    } catch (error) {
      if (!controller.signal.aborted) setStartError(errorMessage(error, "start"));
    } finally {
      if (!controller.signal.aborted) setStarting(false);
      submission.current = null;
    }
  }

  return (
    <div className="benchmark-layout">
      <section className="launcher-panel">
        <h2>Start a benchmark</h2>
        <form onSubmit={(event) => void submit(event)}>
          <fieldset disabled={starting}>
            <legend>Scenarios</legend>
            {scenariosFailed ? (
              <p role="alert">Couldn’t load scenarios.{" "}
                <button type="button" onClick={() => setRetryScenarios((n) => n + 1)}>Retry</button>
              </p>
            ) : !scenarios ? <p role="status">Loading scenarios…</p>
              : scenarios.length === 0 ? <p>No validated scenarios are available.</p>
              : scenarios.map((scenario) => (
                <label className="benchmark-option" key={scenario.id}>
                  <input type="checkbox" checked={specIds.includes(scenario.id)}
                    onChange={({ target }) => setSpecIds((current) =>
                      toggleChoice(current, scenario.id, target.checked))} />
                  {scenario.title} ({scenario.difficulty})
                </label>
              ))}
          </fieldset>
          <fieldset disabled={starting}>
            <legend>Responders</legend>
            {responderOptions.map(({ id, label }) => (
              <label className="benchmark-option" key={id}>
                <input type="checkbox" checked={responders.includes(id)}
                  onChange={({ target }) => setResponders((current) =>
                    toggleChoice(current, id, target.checked))} />
                {label}
              </label>
            ))}
          </fieldset>
          <label className="benchmark-repeats">
            Repeats per scenario and responder
            <input type="number" min="1" max="100" step="1" required
              value={repeats} disabled={starting} onChange={({ target }) => setRepeats(target.value)} />
          </label>
          <button className="start-run" type="submit" disabled={!canStart}>
            {starting ? "Starting…" : "Start benchmark"}
          </button>
          {startError && <p role="alert">{startError}</p>}
        </form>
      </section>
      <section className="launcher-panel">
        <h2>Benchmark results</h2>
        <button type="button" onClick={() => setRefresh((previous) => previous + 1)}>Refresh results</button>
        {resultsError && <p role="alert">{resultsError}</p>}
        {!benchmarks && !resultsError && <p role="status">Loading results…</p>}
        {benchmarks?.length === 0 && !resultsError && <p>No benchmarks yet.</p>}
        {(benchmarks ?? []).slice().reverse().map((benchmark) => (
          <BenchmarkResults key={benchmark.id} benchmark={benchmark} scenarios={scenarios ?? []} />
        ))}
      </section>
    </div>
  );
}

export default function BenchmarkPage() {
  const session = useContext(FirebaseSession);
  return (
    <>
      <h1>Benchmark</h1>
      {session ? <BenchmarkWorkspace key={session.uid} token={session.token} /> : (
        <p><Link to="/sign-in">Sign in</Link> to start a benchmark and see results.</p>
      )}
    </>
  );
}
