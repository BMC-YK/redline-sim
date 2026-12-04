import { useContext, useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router";
import { isLauncherPreview } from "../api/client";
import {
  LauncherRequestError,
  findActiveRun,
  listScenarios,
  resetEnvironment,
  startRun,
  type Responder,
  type Scenario,
} from "../api/launcher";
import { FirebaseSession } from "../auth/firebase";
import ControlPlaneStatus from "../components/ControlPlaneStatus";

type ScenarioList =
  | { status: "loading" | "error" }
  | { status: "ready"; scenarios: Scenario[] };

type Operation = "start" | "reset" | "find";

const responders: { value: Responder; label: string }[] = [
  { value: "multi", label: "Multi-agent" },
  { value: "single", label: "Single agent" },
  { value: "runbook", label: "Runbook bot" },
];

function operationError(operation: Operation, error: unknown): string {
  if (operation === "find") return "Couldn’t look up your active run.";
  if (error instanceof LauncherRequestError) {
    if (error.status === 409 && operation === "start") {
      return "The environment is reserved. Use Reopen active run to check for your drill.";
    }
    if (error.status === 409) return "The environment could not be reset in its current state.";
    if (error.status >= 400 && error.status < 500) {
      return operation === "start" ? "Couldn’t start the run." : "Couldn’t reset the environment.";
    }
  }
  return operation === "start"
    ? "Couldn’t confirm that the run started. Use Reopen active run before trying again."
    : "Couldn’t confirm the reset. Check the environment before starting a run.";
}

export default function Launcher() {
  const navigate = useNavigate();
  const session = useContext(FirebaseSession);
  const token = isLauncherPreview ? undefined : session?.token;
  const canRun = isLauncherPreview || Boolean(token);
  const [list, setList] = useState<ScenarioList>({ status: "loading" });
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [scenarioId, setScenarioId] = useState<number | null>(null);
  const [responder, setResponder] = useState<Responder>("multi");
  const [operation, setOperation] = useState<Operation | null>(null);
  const [feedback, setFeedback] = useState<{ message: string; error: boolean } | null>(null);
  const pending = useRef<AbortController | null>(null);
  const scenariosHeading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    const timer = window.setTimeout(() => controller.abort(), 10000);

    void listScenarios(controller.signal)
      .then(
        (scenarios) => {
          if (active) setList({ status: "ready", scenarios });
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
  }, [loadAttempt]);

  const userId = isLauncherPreview ? undefined : session?.uid;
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

  async function perform(kind: Operation) {
    if (!canRun || pending.current || (kind === "start" && scenarioId === null)) return;
    if (kind === "find" && !token) return;
    const controller = new AbortController();
    pending.current = controller;
    setOperation(kind);
    setFeedback(null);
    const timer = window.setTimeout(() => controller.abort(), 15000);

    try {
      if (kind === "find" && token) {
        const id = await findActiveRun(token, controller.signal);
        if (pending.current === controller) {
          if (id === null) setFeedback({ message: "You don’t have an active run.", error: false });
          else void navigate(`/runs/${id}`);
        }
      } else if (kind === "reset") {
          await resetEnvironment(controller.signal, token);
        if (pending.current === controller) {
          setFeedback({ message: "Environment reset.", error: false });
        }
      } else if (scenarioId !== null) {
        const id = await startRun({
          spec_id: scenarioId,
          responder,
          mode: "training",
          approval_policy: "manual",
          seed: Math.floor(Math.random() * 2 ** 31),
        }, controller.signal, token);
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

  return (
    <>
      <h1>Launcher</h1>
      {isLauncherPreview && <p>Preview data. Start and Reset are simulated.</p>}
      {!canRun && <p><Link to="/sign-in">Sign in</Link> to start a drill or reset the environment.</p>}
      <div className="launcher-layout">
        <section className="launcher-panel" aria-labelledby="scenarios-heading">
          <h2 id="scenarios-heading" ref={scenariosHeading} tabIndex={-1}>Scenarios</h2>
          {list.status === "loading" && <p role="status">Loading scenarios…</p>}
          {list.status === "error" && (
            <>
              <p role="alert">Couldn’t load scenarios.</p>
              <button type="button" onClick={reloadScenarios}>Retry scenarios</button>
            </>
          )}
          {list.status === "ready" && (
            list.scenarios.length === 0 ? <p>No scenarios available.</p> : (
              <fieldset className="scenario-list" disabled={operation !== null}>
                <legend>Choose a scenario</legend>
                {list.scenarios.map((scenario) => (
                  <label className="scenario-option" key={scenario.id}>
                    <input
                      type="radio"
                      name="scenario"
                      checked={scenario.id === scenarioId}
                      onChange={() => setScenarioId(scenario.id)}
                    />
                    <span>{scenario.title}</span>
                    <span className="difficulty" data-difficulty={scenario.difficulty}>
                      {scenario.difficulty}
                    </span>
                  </label>
                ))}
              </fieldset>
            )
          )}
        </section>
        <section className="launcher-panel" aria-labelledby="training-heading">
          <h2 id="training-heading">Training run</h2>
          <label className="responder-control">
            Responder
            <select value={responder} disabled={operation !== null} onChange={(event) => {
              const choice = responders.find(({ value }) => value === event.target.value);
              if (choice) setResponder(choice.value);
            }}>
              {responders.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
          <button
            className="start-run"
            type="button"
            disabled={!canRun || scenarioId === null}
            aria-disabled={operation !== null}
            onClick={() => void perform("start")}
          >
            Start
          </button>
          {token && (
            <button type="button" aria-disabled={operation !== null} onClick={() => void perform("find")}>
              Reopen active run
            </button>
          )}
          <div className="reset-environment">
            <p>Use Reset to recover an environment stuck after a previous run.</p>
            <button type="button" disabled={!canRun} aria-disabled={operation !== null} onClick={() => void perform("reset")}>
              Reset
            </button>
          </div>
          <p className="launcher-status" role="status">
            {operation === "start" && "Starting…"}
            {operation === "reset" && "Resetting…"}
            {operation === "find" && "Looking for your active run…"}
            {feedback && !feedback.error && feedback.message}
          </p>
          {feedback?.error && <p role="alert">{feedback.message}</p>}
        </section>
      </div>
      {!isLauncherPreview && <ControlPlaneStatus />}
    </>
  );
}
