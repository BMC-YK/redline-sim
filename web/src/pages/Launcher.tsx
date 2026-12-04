import { useContext, useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router";
import { isLauncherPreview } from "../api/client";
import {
  LauncherRequestError,
  findActiveRun,
  generateScenario,
  listResponders,
  listScenarios,
  resetEnvironment,
  startRun,
  type Responder,
  type Scenario,
} from "../api/launcher";
import { FirebaseSession } from "../auth/firebase";
import Icon from "../components/Icon";

type ScenarioList =
  | { status: "loading" | "error" }
  | { status: "ready"; scenarios: Scenario[] };

type Operation = "start" | "reset";

const responders: { value: Responder; title: string; detail: string; tag: string }[] = [
  { value: "multi", title: "3-Agent Team", detail: "First Responder, Investigator, and Remediator", tag: "03" },
  { value: "single", title: "Single Agent", detail: "One AI agent handles the incident", tag: "01" },
  { value: "runbook", title: "Runbook Bot", detail: "No AI · Fixed runbook steps", tag: "RB" },
];

const GENERATE_ERRORS: Record<number, string> = {
  502: "Couldn’t generate a valid scenario. Try again.",
  503: "Scenario generation isn’t available on this deployment.",
  504: "Generating took too long. Try again.",
};

// The list shows this many scenarios until "View all" is chosen.
const SHORT_LIST = 5;

function operationError(operation: Operation, error: unknown): string {
  if (error instanceof LauncherRequestError) {
    if (error.status === 409) {
      return operation === "start"
        ? "Another drill is using the environment. Try again once it ends."
        : "The environment can’t be reset while a drill is running.";
    }
    if (error.status === 401) return "Your session expired. Sign in again.";
    if (error.status >= 400 && error.status < 500) {
      return operation === "start" ? "Couldn’t start the drill." : "Couldn’t reset the environment.";
    }
  }
  return operation === "start"
    ? "Couldn’t confirm the drill started. Press Start drill again to open it."
    : "Couldn’t confirm the reset. Check the environment before starting a drill.";
}

export default function Launcher() {
  const navigate = useNavigate();
  const session = useContext(FirebaseSession);
  const token = isLauncherPreview ? undefined : session?.token;
  const userId = isLauncherPreview ? undefined : session?.uid;
  const canRun = isLauncherPreview || Boolean(token);
  const tokenRef = useRef(token);
  const [list, setList] = useState<ScenarioList>({ status: "loading" });
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [showAll, setShowAll] = useState(false);
  const [scenarioId, setScenarioId] = useState<number | null>(null);
  const [responder, setResponder] = useState<Responder>("multi");
  // Unknown until loaded; then only these can start a run (the rest need an OpenAI key).
  const [available, setAvailable] = useState<Responder[] | null>(null);
  const [operation, setOperation] = useState<Operation | null>(null);
  const [feedback, setFeedback] = useState<{ message: string; error: boolean } | null>(null);
  const [genDifficulty, setGenDifficulty] = useState<Scenario["difficulty"]>("medium");
  const [generating, setGenerating] = useState(false);
  const [genError, setGenError] = useState<string | null>(null);
  const pending = useRef<AbortController | null>(null);
  const scenariosHeading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    tokenRef.current = token;
  }, [token]);

  // Reloads when the user changes, not on every token refresh.
  useEffect(() => {
    if (!canRun) return;
    const controller = new AbortController();
    let active = true;
    const timer = window.setTimeout(() => controller.abort(), 10000);

    void listScenarios(controller.signal, tokenRef.current)
      .then(
        (scenarios) => {
          if (!active) return;
          setList({ status: "ready", scenarios });
          setScenarioId((current) =>
            scenarios.some(({ id }) => id === current) ? current : scenarios[0]?.id ?? null,
          );
        },
        () => {
          if (active) setList({ status: "error" });
        },
      )
      .finally(() => window.clearTimeout(timer));

    return () => {
      active = false;
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [loadAttempt, userId, canRun]);

  useEffect(() => {
    if (!canRun) return;
    const controller = new AbortController();
    void listResponders(AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]), tokenRef.current)
      .then((values) => {
        setAvailable(values);
        setResponder((current) =>
          values.includes(current) ? current : responders.find(({ value }) => values.includes(value))?.value ?? current);
      })
      .catch(() => {
        // Leave every option enabled; the server still refuses a responder it can't run.
      });
    return () => controller.abort();
  }, [userId, canRun]);

  // The Red Director (US-11) needs the OpenAI key, like the AI responders.
  const canGenerate = available === null || available.includes("single");

  async function generate() {
    if (generating) return;
    setGenerating(true);
    setGenError(null);
    try {
      const made = await generateScenario(genDifficulty, AbortSignal.timeout(30000), tokenRef.current);
      setList((current) => current.status === "ready"
        ? { status: "ready", scenarios: [...current.scenarios, made] }
        : current);
      setScenarioId(made.id);
      setShowAll(true);
    } catch (error) {
      const status = error instanceof LauncherRequestError ? error.status : 0;
      setGenError(GENERATE_ERRORS[status] ?? "Couldn’t generate a scenario. Try again.");
    } finally {
      setGenerating(false);
    }
  }

  useEffect(() => {
    setOperation(null);
    setFeedback(null);
    return () => {
      const controller = pending.current;
      pending.current = null;
      controller?.abort();
    };
  }, [userId]);

  function reloadScenarios() {
    scenariosHeading.current?.focus();
    setList({ status: "loading" });
    setLoadAttempt((attempt) => attempt + 1);
  }

  async function begin(signal: AbortSignal): Promise<number> {
    if (scenarioId === null) throw new Error("No scenario selected");
    try {
      return await startRun({
        spec_id: scenarioId,
        responder,
        mode: "training",
        approval_policy: "manual",
        seed: Math.floor(Math.random() * 2 ** 31),
      }, signal, token);
    } catch (error) {
      // A 409 can mean this user's own drill is still running (a closed tab, say): reopen it.
      if (!(error instanceof LauncherRequestError && error.status === 409) || !token) throw error;
      const active = await findActiveRun(signal, token);
      if (active === null) throw error;
      return active;
    }
  }

  async function perform(kind: Operation) {
    if (!canRun || pending.current || (kind === "start" && scenarioId === null)) return;
    const controller = new AbortController();
    pending.current = controller;
    setOperation(kind);
    setFeedback(null);
    const timer = window.setTimeout(() => controller.abort(), 15000);

    try {
      if (kind === "reset") {
        await resetEnvironment(controller.signal, token);
        if (pending.current === controller) setFeedback({ message: "Environment reset.", error: false });
      } else {
        const id = await begin(controller.signal);
        if (pending.current === controller) void navigate(`/runs/${id}`);
      }
    } catch (error) {
      if (pending.current === controller) {
        setFeedback({ message: operationError(kind, error), error: true });
      }
    } finally {
      window.clearTimeout(timer);
      if (pending.current === controller) {
        pending.current = null;
        setOperation(null);
      }
    }
  }

  const scenarios = list.status === "ready" ? list.scenarios : [];
  const shown = showAll ? scenarios : scenarios.slice(0, SHORT_LIST);
  const busy = operation !== null;

  return (
    <div className="launcher-page ds">
      <div className="page-title">
        <div>
          <span className="eyebrow">TRAINING ENVIRONMENT</span>
          <h1>Start an Incident Drill</h1>
          <p>Choose a scenario and responder configuration. The failure remains hidden until debrief.</p>
        </div>
        <div>
          <Link className="secondary" to="/runs"><Icon name="history" /> Run History</Link>
          {/* Hidden until the Benchmark screen is built (RL-56, RL-60, RL-61):
          <Link className="secondary" to="/benchmark"><Icon name="lab" /> Benchmark</Link> */}
        </div>
      </div>
      {isLauncherPreview && <p className="launcher-note">Preview data. Start and Reset are simulated.</p>}
      {!canRun && (
        <p className="launcher-note" role="status">
          Your session couldn’t be refreshed. Check your connection, or sign out and sign in again.
        </p>
      )}
      <div className="launcher-layout">
        <section aria-labelledby="scenarios-heading">
          <div className="section-heading">
            <h2 id="scenarios-heading" ref={scenariosHeading} tabIndex={-1}>Saved Scenarios</h2>
            {scenarios.length > SHORT_LIST && (
              <button type="button" aria-expanded={showAll} onClick={() => setShowAll((all) => !all)}>
                {showAll ? "Show Fewer" : `View All ${scenarios.length}`} <Icon name="arrow" />
              </button>
            )}
          </div>
          {list.status === "loading" && <p className="list-state" role="status">Loading scenarios…</p>}
          {list.status === "error" && (
            <div className="list-state">
              <p role="alert">Couldn’t load scenarios.</p>
              <button type="button" className="secondary" onClick={reloadScenarios}>Retry</button>
            </div>
          )}
          {list.status === "ready" && scenarios.length === 0 && (
            <p className="list-state">No scenarios available.</p>
          )}
          {shown.length > 0 && (
            <fieldset className="scenario-list" disabled={busy}>
              <legend className="visually-hidden">Choose a scenario</legend>
              {shown.map((scenario, index) => (
                <label
                  key={scenario.id}
                  className={`scenario-row${scenario.id === scenarioId ? " selected" : ""}`}
                >
                  <input
                    className="visually-hidden"
                    type="radio"
                    name="scenario"
                    checked={scenario.id === scenarioId}
                    onChange={() => setScenarioId(scenario.id)}
                  />
                  <span className="radio" aria-hidden="true"><i /></span>
                  <span className="scenario-index mono" aria-hidden="true">
                    {String(index + 1).padStart(2, "0")}
                  </span>
                  <span className="scenario-main">
                    <b>{scenario.title}</b>
                    {scenario.generated && <small className="generated-tag">Generated</small>}
                  </span>
                  <span className={`difficulty ${scenario.difficulty}`}>{scenario.difficulty}</span>
                </label>
              ))}
            </fieldset>
          )}
          <div className="generate-row">
            <span className="generate-icon" aria-hidden="true"><Icon name="plus" /></span>
            <span>
              <b id="generate-heading">Generate a New Scenario</b>
              <small>
                {generating ? "The Red Director is building one…"
                  : !canGenerate ? "Unavailable: needs an OpenAI key"
                  : "Pick a difficulty and the Red Director builds one."}
              </small>
            </span>
            <select
              aria-labelledby="generate-heading"
              value={genDifficulty}
              disabled={!canGenerate || generating || busy}
              onChange={(event) => setGenDifficulty(event.target.value as Scenario["difficulty"])}
            >
              <option value="easy">Easy</option>
              <option value="medium">Medium</option>
              <option value="hard">Hard</option>
            </select>
            <button
              type="button"
              className="secondary"
              disabled={!canGenerate || generating || busy}
              onClick={() => void generate()}
            >
              {generating ? "Generating…" : "Generate"}
            </button>
          </div>
          {genError && <p className="generate-error" role="alert">{genError}</p>}
        </section>
        <aside className="drill-config" aria-labelledby="config-heading">
          <div className="config-head">
            <h2 id="config-heading">DRILL CONFIGURATION</h2>
          </div>
          <fieldset disabled={busy}>
            <legend><h3>Responder Mode</h3></legend>
            <div className="mode-list">
              {responders.map(({ value, title, detail, tag }) => {
                const off = available !== null && !available.includes(value);
                return (
                <label
                  key={value}
                  className={[responder === value ? "active" : "", off ? "unavailable" : ""].join(" ").trim() || undefined}
                >
                  <input
                    className="visually-hidden"
                    type="radio"
                    name="responder"
                    checked={responder === value}
                    disabled={off}
                    onChange={() => setResponder(value)}
                  />
                  <span className="mode-radio" aria-hidden="true"><i /></span>
                  <span>
                    <b>{title}</b>
                    <small>{off ? "Unavailable: needs an OpenAI key" : detail}</small>
                  </span>
                  <em aria-hidden="true">{tag}</em>
                </label>
                );
              })}
            </div>
          </fieldset>
          <dl className="config-details">
            <div>
              <dt>ENVIRONMENT</dt>
              <dd>Mini-Store</dd>
            </div>
            <div>
              <dt>TIME BUDGET</dt>
              <dd className="mono">5:00</dd>
            </div>
          </dl>
          <div className="hidden-fault">
            <Icon name="shield" />
            <p>
              <b>Blind Investigation</b>
              <small>The root cause stays hidden until the debrief.</small>
            </p>
          </div>
          <button
            type="button"
            className="primary start-button"
            disabled={!canRun || scenarioId === null || (available !== null && !available.includes(responder))}
            aria-disabled={busy}
            onClick={() => void perform("start")}
          >
            <Icon name="play" /> {operation === "start" ? "Starting…" : "Start Drill"}
          </button>
          <p className="launcher-status" role="status">
            {operation === "reset" && "Resetting…"}
            {feedback && !feedback.error && feedback.message}
          </p>
          {feedback?.error && <p className="launcher-error" role="alert">{feedback.message}</p>}
          <div className="reset-environment">
            <p>
              <b>Environment Stuck?</b>
              <small>Reset clears faults left behind by a previous run.</small>
            </p>
            <button
              type="button"
              className="secondary"
              disabled={!canRun}
              aria-disabled={busy}
              onClick={() => void perform("reset")}
            >
              <Icon name="reset" /> Reset
            </button>
          </div>
        </aside>
      </div>
    </div>
  );
}
