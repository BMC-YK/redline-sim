import { useContext, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link } from "react-router";
import {
  BenchmarkRequestError,
  listBenchmarks,
  startBenchmark,
  type Benchmark,
  type BenchmarkRun,
} from "../api/benchmarks";
import { activeBenchmark, pollBenchmarkResults } from "../api/benchmarkPolling";
import { listScenarios, type Responder, type Scenario } from "../api/launcher";
import { FirebaseSession } from "../auth/firebase";
import Icon from "../components/Icon";

// Figma order: team first. `bar` picks the colour used in the recovery chart.
const responderOptions: { id: Responder; label: string; detail: string; bar: string }[] = [
  { id: "multi", label: "3-agent team", detail: "First Responder, Investigator, Remediator", bar: "redbar" },
  { id: "single", label: "Single agent", detail: "One AI agent", bar: "darkbar" },
  { id: "runbook", label: "Runbook bot", detail: "No AI", bar: "tanbar" },
];
const labelFor = new Map(responderOptions.map(({ id, label }) => [id, label]));

const MAX_REPEATS = 100;
const RUN_LIMIT_MINUTES = 5; // every drill is capped at 5:00 (FR-09)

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

function toggleChoice<T>(current: T[], value: T): T[] {
  return current.includes(value) ? current.filter((item) => item !== value) : [...current, value];
}

function average(values: number[]): number | null {
  return values.length === 0 ? null : values.reduce((sum, value) => sum + value, 0) / values.length;
}

function present<T>(values: (T | null)[]): T[] {
  return values.filter((value): value is T => value !== null);
}

function clock(seconds: number | null): string {
  if (seconds === null) return "—";
  const whole = Math.round(seconds);
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

function percent(part: number, whole: number): string {
  return whole === 0 ? "—" : `${Math.round((part / whole) * 100)}%`;
}

function duration(minutes: number): string {
  const hours = Math.floor(minutes / 60);
  return hours === 0 ? `${minutes} min` : `${hours}h ${minutes % 60}m`;
}

const isFinished = (run: BenchmarkRun) => run.status !== "running";

function requestedRuns(benchmark: Benchmark): number {
  return benchmark.spec_ids.length * benchmark.responders.length * benchmark.repeats;
}

type ResponderStats = {
  id: Responder;
  finished: number;
  recovered: number;
  score: number | null;
  diagnosis: string;
  mitigate: number | null;
  decoys: string;
  wasted: number | null;
  cost: number | null;
};

function statsFor(benchmark: Benchmark): ResponderStats[] {
  return responderOptions
    .filter(({ id }) => benchmark.responders.includes(id))
    .map(({ id }) => {
      const runs = benchmark.runs.filter((run) => run.responder === id && isFinished(run));
      const graded = present(runs.map((run) => run.r_diagnosis_correct));
      const decoys = present(runs.map((run) => run.decoys_followed));
      return {
        id,
        finished: runs.length,
        recovered: runs.filter((run) => run.recovered).length,
        score: average(present(runs.map((run) => run.responder_score))),
        diagnosis: percent(graded.filter(Boolean).length, graded.length),
        mitigate: average(present(runs.filter((run) => run.recovered).map((run) => run.time_to_mitigate_s))),
        decoys: percent(decoys.filter((count) => count > 0).length, decoys.length),
        wasted: average(present(runs.map((run) => run.wasted_fixes))),
        cost: average(present(runs.map((run) => (run.cost_usd === null ? null : Number(run.cost_usd))))),
      };
    })
    .sort((a, b) => (b.score ?? -1) - (a.score ?? -1));
}

function BatchProgress({ benchmark, latest }: { benchmark: Benchmark; latest: boolean }) {
  const requested = requestedRuns(benchmark);
  const finished = benchmark.runs.filter(isFinished).length;
  const share = requested === 0 ? 0 : Math.round((finished / requested) * 100);
  const active = activeBenchmark(benchmark);
  const eyebrow = active
    ? "BATCH IN PROGRESS"
    : benchmark.status === "failed" ? "BATCH FAILED" : latest ? "LATEST BATCH" : "EARLIER BATCH";
  const responders = benchmark.responders.length;
  return (
    <div className={`batch-progress ${benchmark.status}`}>
      <div>
        <span className="eyebrow">{eyebrow}</span>
        <b>Benchmark #{benchmark.id}</b>
        <small>
          {active
            ? `${finished} of ${requested} runs complete`
            : `${requested} runs · ${responders} responder${responders === 1 ? "" : "s"} · ${
              benchmark.spec_ids.length} scenario${benchmark.spec_ids.length === 1 ? "" : "s"}`}
        </small>
      </div>
      <div className="batch-number" role="status" aria-label={`${share}% complete, ${benchmark.status}`}>
        <b>{share}<small>%</small></b>
        <span>{benchmark.status.toUpperCase()}</span>
      </div>
    </div>
  );
}

function SummaryCards({ benchmark, stats }: { benchmark: Benchmark; stats: ResponderStats[] }) {
  const top = stats.find(({ score }) => score !== null);
  const fastest = benchmark.runs
    .filter((run) => run.recovered && run.time_to_mitigate_s !== null)
    .sort((a, b) => (a.time_to_mitigate_s ?? 0) - (b.time_to_mitigate_s ?? 0))[0];
  const finished = benchmark.runs.filter(isFinished);
  const recovered = finished.filter((run) => run.recovered).length;
  return (
    <dl className="benchmark-cards">
      <div>
        <dt>TOP RESPONDER</dt>
        <dd><b>{top ? labelFor.get(top.id) : "—"}</b></dd>
        <dd><small>{top?.score != null ? `${top.score.toFixed(1)} avg score` : "No scored runs yet"}</small></dd>
      </div>
      <div>
        <dt>FASTEST RECOVERY</dt>
        <dd><b className="mono">{fastest ? clock(fastest.time_to_mitigate_s) : "—"}</b></dd>
        <dd><small>{fastest ? labelFor.get(fastest.responder) : "No recoveries yet"}</small></dd>
      </div>
      <div>
        <dt>RECOVERED</dt>
        <dd><b>{percent(recovered, finished.length)}</b></dd>
        <dd><small>{recovered} of {finished.length} finished runs</small></dd>
      </div>
    </dl>
  );
}

function Comparison({ stats }: { stats: ResponderStats[] }) {
  return (
    <section className="comparison-table" aria-labelledby="comparison-heading">
      <div className="results-head">
        <h2 id="comparison-heading">Responder comparison</h2>
        <span>Ranked by average score</span>
      </div>
      <div className="comparison-scroll">
        <table>
          <thead>
            <tr>
              <th scope="col">RESPONDER</th>
              <th scope="col">RECOVERED</th>
              <th scope="col">DIAGNOSIS RIGHT</th>
              <th scope="col">AVG MITIGATE</th>
              <th scope="col">DECOYS FOLLOWED</th>
              <th scope="col">WASTED FIXES</th>
              <th scope="col">AVG COST</th>
            </tr>
          </thead>
          <tbody>
            {stats.map((row, index) => {
              const option = responderOptions.find(({ id }) => id === row.id);
              return (
                <tr key={row.id}>
                  <th scope="row">
                    <i aria-hidden="true">{String(index + 1).padStart(2, "0")}</i>
                    <span>
                      <b>{option?.label}</b>
                      <small>{option?.detail}</small>
                    </span>
                  </th>
                  <td><strong>{row.finished === 0 ? "—" : `${row.recovered} / ${row.finished}`}</strong></td>
                  <td>{row.diagnosis}</td>
                  <td className="mono">{clock(row.mitigate)}</td>
                  <td>{row.decoys}</td>
                  <td>{row.wasted === null ? "—" : row.wasted.toFixed(1)}</td>
                  <td className="mono">{row.cost === null ? "—" : `$${row.cost.toFixed(2)}`}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function RecoveryChart({ benchmark, titleFor }: { benchmark: Benchmark; titleFor: Map<number, string> }) {
  const responders = responderOptions.filter(({ id }) => benchmark.responders.includes(id));
  return (
    <section className="recovery-chart" aria-labelledby="recovery-heading">
      <div className="results-head">
        <h2 id="recovery-heading">Recovered runs by scenario</h2>
        <div aria-hidden="true">
          {responders.map(({ id, label, bar }) => (
            <span key={id}><span className={`dot ${bar}`} />{label}</span>
          ))}
        </div>
      </div>
      <ul>
        {benchmark.spec_ids.map((specId) => {
          const title = titleFor.get(specId) ?? `Scenario #${specId}`;
          const counts = responders.map(({ id, label, bar }) => ({
            id, label, bar,
            recovered: benchmark.runs.filter((run) =>
              run.spec_id === specId && run.responder === id && run.recovered).length,
          }));
          return (
            <li className="bar-group" key={specId}>
              <span>{title}</span>
              <div aria-hidden="true">
                {counts.map(({ id, bar, recovered }) => (
                  <i key={id} className={bar} style={{ width: `${(recovered / benchmark.repeats) * 100}%` }} />
                ))}
              </div>
              <b className="mono" aria-hidden="true">/ {benchmark.repeats}</b>
              <span className="visually-hidden">
                {counts.map(({ label, recovered }) =>
                  `${label}: ${recovered} of ${benchmark.repeats} recovered`).join("; ")}
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function outcomeClass(status: string): string {
  return status.replaceAll("_", "-");
}

function BatchRuns({ benchmark, titleFor }: { benchmark: Benchmark; titleFor: Map<number, string> }) {
  const runs = benchmark.runs.slice().sort((a, b) => a.run_id - b.run_id);
  return (
    <section className="batch-runs" aria-labelledby="batch-runs-heading">
      <div className="results-head">
        <h2 id="batch-runs-heading">Runs in this batch</h2>
        <span>Open a debrief</span>
      </div>
      {runs.length === 0 ? <p className="batch-empty">No runs have started yet.</p> : (
        <ul>
          {runs.map((run) => {
            const running = run.status === "running";
            return (
              <li key={run.run_id}>
                <Link
                  className="batch-run-row"
                  to={running ? `/runs/${run.run_id}` : `/runs/${run.run_id}/debrief`}
                >
                  <b>{titleFor.get(run.spec_id) ?? `Scenario #${run.spec_id}`}</b>
                  <span>{labelFor.get(run.responder) ?? run.responder}</span>
                  <span className={`run-outcome ${outcomeClass(run.status)}`}>
                    {run.status.replaceAll("_", " ")}
                  </span>
                  <span className="visually-hidden">
                    {running ? `Open run ${run.run_id}` : `Open the debrief for run ${run.run_id}`}
                  </span>
                  <Icon name="arrow" />
                </Link>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

function BenchmarkWorkspace({ token }: { token: string }) {
  const [scenarios, setScenarios] = useState<Scenario[]>();
  const [scenariosFailed, setScenariosFailed] = useState(false);
  const [specIds, setSpecIds] = useState<number[]>([]);
  const [responders, setResponders] = useState<Responder[]>(["multi", "single"]);
  const [repeats, setRepeats] = useState(1);
  const [benchmarks, setBenchmarks] = useState<Benchmark[]>();
  const [selectedId, setSelectedId] = useState<number | null>(null);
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
    listScenarios(controller.signal, token).then(
      (data) => { if (!controller.signal.aborted) setScenarios(data); },
      () => { if (!controller.signal.aborted) setScenariosFailed(true); },
    );
    return () => controller.abort();
  }, [retryScenarios, token]);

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

  const total = specIds.length * responders.length * repeats;
  const canStart = specIds.length > 0 && responders.length > 0 && !starting;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canStart || submission.current) return;
    const controller = new AbortController();
    submission.current = controller;
    setStarting(true);
    setStartError(undefined);
    try {
      const benchmark = await startBenchmark(
        { spec_ids: specIds, responders, repeats },
        token,
        controller.signal,
      );
      if (controller.signal.aborted) return;
      hasActiveBenchmark.current ||= activeBenchmark(benchmark);
      setBenchmarks((current) => [
        ...(current ?? []).filter(({ id }) => id !== benchmark.id),
        benchmark,
      ]);
      setSelectedId(benchmark.id);
      setRefresh((previous) => previous + 1);
    } catch (error) {
      if (!controller.signal.aborted) setStartError(errorMessage(error, "start"));
    } finally {
      if (!controller.signal.aborted) setStarting(false);
      submission.current = null;
    }
  }

  const newestFirst = (benchmarks ?? []).slice().sort((a, b) => b.id - a.id);
  const shown = newestFirst.find(({ id }) => id === selectedId) ?? newestFirst[0];
  const titleFor = new Map((scenarios ?? []).map(({ id, title }) => [id, title]));
  const stats = shown ? statsFor(shown) : [];

  return (
    <>
    <PageTitle>
      {newestFirst.length > 1 && (
        <label className="batch-select">
          <span>BATCH</span>
          <select value={shown?.id} onChange={({ target }) => setSelectedId(Number(target.value))}>
            {newestFirst.map((benchmark) => (
              <option key={benchmark.id} value={benchmark.id}>
                Benchmark #{benchmark.id} · {benchmark.status}
              </option>
            ))}
          </select>
        </label>
      )}
      <button type="button" className="secondary" onClick={() => setRefresh((previous) => previous + 1)}>
        <Icon name="reset" /> Refresh
      </button>
    </PageTitle>
    <div className="benchmark-grid">
      <form className="benchmark-config" aria-labelledby="setup-heading" onSubmit={(event) => void submit(event)}>
        <div className="config-head">
          <h2 id="setup-heading">BENCHMARK SETUP</h2>
          <small>Auto-approve on</small>
        </div>
        <fieldset disabled={starting}>
          <legend>SCENARIOS</legend>
          {scenariosFailed ? (
            <div className="list-state">
              <p role="alert">Couldn’t load scenarios.</p>
              <button type="button" className="secondary" onClick={() => setRetryScenarios((n) => n + 1)}>
                Retry
              </button>
            </div>
          ) : !scenarios ? <p className="list-state" role="status">Loading scenarios…</p>
            : scenarios.length === 0 ? <p className="list-state">No validated scenarios are available.</p>
            : (
              <div className="check-list">
                {scenarios.map((scenario) => (
                  <label key={scenario.id} className={specIds.includes(scenario.id) ? "checked" : undefined}>
                    <input
                      className="visually-hidden"
                      type="checkbox"
                      checked={specIds.includes(scenario.id)}
                      onChange={() => setSpecIds((current) => toggleChoice(current, scenario.id))}
                    />
                    <span className="box" aria-hidden="true"><Icon name="check" size={12} /></span>
                    <p>
                      <b>{scenario.title}</b>
                      <small className={`difficulty-text ${scenario.difficulty}`}>{scenario.difficulty}</small>
                    </p>
                  </label>
                ))}
              </div>
            )}
        </fieldset>
        <fieldset disabled={starting}>
          <legend>RESPONDERS</legend>
          <div className="check-list">
            {responderOptions.map(({ id, label, detail }) => (
              <label key={id} className={responders.includes(id) ? "checked" : undefined}>
                <input
                  className="visually-hidden"
                  type="checkbox"
                  checked={responders.includes(id)}
                  onChange={() => setResponders((current) => toggleChoice(current, id))}
                />
                <span className="box" aria-hidden="true"><Icon name="check" size={12} /></span>
                <p>
                  <b>{label}</b>
                  <small>{detail}</small>
                </p>
              </label>
            ))}
          </div>
        </fieldset>
        <div className="repeats-row" role="group" aria-labelledby="repeats-label">
          <span id="repeats-label">REPEATS PER SCENARIO</span>
          <div className="stepper">
            <button
              type="button"
              aria-label="Fewer repeats"
              disabled={starting || repeats <= 1}
              onClick={() => setRepeats((n) => Math.max(1, n - 1))}
            >
              −
            </button>
            <output aria-live="polite">{repeats}</output>
            <button
              type="button"
              aria-label="More repeats"
              disabled={starting || repeats >= MAX_REPEATS}
              onClick={() => setRepeats((n) => Math.min(MAX_REPEATS, n + 1))}
            >
              +
            </button>
          </div>
        </div>
        <div className="benchmark-total">
          <span>TOTAL RUNS</span>
          <b>{total}</b>
          <small>{total === 0 ? "Pick scenarios and responders" : `Up to ${duration(total * RUN_LIMIT_MINUTES)}`}</small>
        </div>
        <button className="primary" type="submit" disabled={!canStart}>
          <Icon name="play" /> {starting ? "Starting…" : "Run benchmark"}
        </button>
        {startError && <p className="launcher-error" role="alert">{startError}</p>}
        <p className="auto-note">
          <Icon name="shield" /> Actions are auto-approved during benchmarks. Runs go one at a time.
        </p>
      </form>

      <section className="benchmark-results" aria-label="Benchmark results">
        {resultsError && <p className="launcher-error" role="alert">{resultsError}</p>}
        {!benchmarks && !resultsError && <p className="list-state" role="status">Loading results…</p>}
        {benchmarks?.length === 0 && !resultsError && (
          <div className="benchmark-empty">
            <b>No benchmarks yet</b>
            <p>Pick scenarios and responders, then run a benchmark to compare them.</p>
          </div>
        )}
        {shown && (
          <>
            <BatchProgress benchmark={shown} latest={shown.id === newestFirst[0]?.id} />
            <SummaryCards benchmark={shown} stats={stats} />
            <Comparison stats={stats} />
            <div className="benchmark-detail-grid">
              <RecoveryChart benchmark={shown} titleFor={titleFor} />
              <BatchRuns benchmark={shown} titleFor={titleFor} />
            </div>
          </>
        )}
      </section>
    </div>
    </>
  );
}

function PageTitle({ children }: { children?: ReactNode }) {
  return (
    <div className="page-title">
      <div>
        <span className="eyebrow">RESPONDER EVALUATION</span>
        <h1>Benchmark lab</h1>
        <p>Compare responder performance across controlled incident suites.</p>
      </div>
      <div>
        {children}
        <Link className="secondary" to="/">← Back to launcher</Link>
      </div>
    </div>
  );
}

export default function BenchmarkPage() {
  const session = useContext(FirebaseSession);
  return (
    <div className="benchmark-page ds">
      {session ? <BenchmarkWorkspace key={session.uid} token={session.token} /> : (
        <>
          <PageTitle />
          <p className="launcher-note"><Link to="/sign-in">Sign in</Link> to start a benchmark and see results.</p>
        </>
      )}
    </div>
  );
}
