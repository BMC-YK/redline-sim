import type { IncomingMessage, ServerResponse } from "node:http";
import type { Plugin } from "vite";
import { SCENARIOS, gradeReason, pastEvents, pastPostmortem, pastReport, pastState } from "./previewDebrief";
import { historyPage, pastRuns, type PastRun } from "./previewHistory";

// `npm run dev:preview`: a scripted fake backend, so the Launcher and Live Console can be tried
// without a control plane, sign-in or OpenAI credits. Development only; never in a build.

const scenarios = [
  { id: 1, title: "Checkout Errors Spike", difficulty: "medium" },
  { id: 2, title: "Everything Is Slow", difficulty: "hard" },
  { id: 3, title: "After the Afternoon Deploy", difficulty: "easy" },
];

const THRESHOLDS = { checkout_error_rate: 0.05, checkout_p95_latency_ms: 1000, memory_mb: 200 };
const LEAD_IN = 10; // seconds of healthy traffic before the fault
const CAP = 300;
const APPROVAL_WINDOW = 20;
const SERVICES = ["storefront", "orders", "inventory"] as const;
type Responder = "multi" | "single" | "runbook";
type Json = Record<string, unknown>;

type Action = {
  id: number; command: string; reasoning: string; cited: number[]; created: number;
  status: "pending" | "executed" | "denied";
};

type SimRun = {
  id: number;
  title: string;
  responder: Responder;
  started: number; // ms
  events: { seq: number; type: string; data: Json }[];
  telemetryId: number;
  stepId: number;
  toolCalls: number;
  cost: number;
  alertAt: number | null; // seconds since start
  fixedAt: number | null;
  endedAt: number | null;
  status: "running" | "recovered" | "unresolved" | "stopped";
  phase: string;
  releasedAt: number | null; // ms, when cleanup finishes
  actions: Action[];
  script: { at: number; done: boolean; run: () => void }[];
  lastTick: number; // whole seconds already simulated
  lastErrorRate: number;
  proposals: number;
  diagnosis: string | null; // the trainee's optional diagnosis (US-21)
};

let nextRun = 1;
let nextAction = 1;
const runs = new Map<number, SimRun>();
let activeRun: number | null = null;

function iso(ms: number): string {
  return new Date(ms).toISOString();
}

function push(run: SimRun, type: string, data: Json, at = Date.now()): void {
  run.events.push({ seq: run.events.length + 1, type, data: { run_id: run.id, recorded_at: iso(at), ...data } });
}

function telemetry(run: SimRun, service: string, data: Json, at: number): number {
  const id = ++run.telemetryId;
  push(run, "telemetry", { type: "telemetry", id, service, data }, at);
  return id;
}

function step(run: SimRun, agent: string, phase: string, tool: string, summary: string): void {
  if (phase === "tool_requested") run.toolCalls += 1;
  if (phase === "model_returned" && run.responder !== "runbook") run.cost += 0.0021;
  push(run, "agent-step", { type: "agent-step", step_id: ++run.stepId, agent, phase, tool, summary });
}

function toolCall(run: SimRun, agent: string, tool: string, args: string, result: string): void {
  step(run, agent, "tool_requested", tool, args);
  step(run, agent, "tool_returned", tool, result);
}

function gate(run: SimRun, action: Action, stage: string, reason: string | null = null): void {
  push(run, "gate", {
    type: "gate", action_id: action.id, stage, command: action.command, risk: "high",
    reasoning: stage === "proposed" ? action.reasoning : null, reason,
  });
}

function seconds(run: SimRun, now = Date.now()): number {
  return (now - run.started) / 1000;
}

/** The fix: orders' error rate falls back to normal over the next few seconds. */
function fix(run: SimRun): void {
  run.fixedAt = seconds(run);
  run.script.push({ at: run.fixedAt + 9, done: false, run: () => end(run, "recovered") });
}

function propose(run: SimRun, agent: string): void {
  run.proposals += 1;
  step(run, agent, "tool_requested", "propose_fix", "revert_orders_db_config");
  const evidence = run.events
    .filter((event) => event.type === "telemetry" && (event.data.data as Json).kind === "log" &&
      String((event.data.data as Json).message).startsWith("QueuePool"))
    .slice(-2)
    .map((event) => Number(event.data.id));
  const action: Action = {
    id: nextAction++, command: "revert_orders_db_config", created: Date.now(), status: "pending", cited: evidence,
    reasoning: "Orders logs show the database connection pool is exhausted right after the error spike. Reverting the pool config should restore checkout.",
  };
  run.actions.push(action);
  gate(run, action, "proposed");
  if (run.responder === "runbook") {
    action.status = "executed";
    gate(run, action, "auto_approve");
    step(run, agent, "tool_returned", "propose_fix", "executed");
    fix(run);
  }
}

function decide(run: SimRun, action: Action, verdict: "approve" | "deny" | "timeout", reason: string | null): void {
  const agent = run.responder === "multi" ? "remediator" : run.responder === "single" ? "single_agent" : "runbook";
  action.status = verdict === "approve" ? "executed" : "denied";
  gate(run, action, verdict, reason);
  step(run, agent, "tool_returned", "propose_fix", action.status);
  if (verdict === "approve") {
    fix(run);
  } else if (run.proposals < 2) {
    const at = seconds(run);
    run.script.push(
      { at: at + 6, done: false, run: () => step(run, agent, "model_returned", "model",
        "The denial stands; checking the pool metrics once more before proposing again.") },
      { at: at + 8, done: false, run: () => toolCall(run, agent, "read_metrics", "name=checkout_error_rate service=orders", "5 events") },
      { at: at + 12, done: false, run: () => propose(run, agent) },
    );
  }
}

function end(run: SimRun, status: SimRun["status"]): void {
  if (run.endedAt !== null) return;
  run.endedAt = seconds(run);
  run.status = status;
  run.phase = "cleaning";
  for (const action of run.actions) if (action.status === "pending") action.status = "denied";
  run.releasedAt = Date.now() + 3000;
}

function script(run: SimRun): SimRun["script"] {
  const agentSteps: { offset: number; act: () => void }[] = [];
  const say = (offset: number, act: () => void) => agentSteps.push({ offset, act });
  if (run.responder === "multi") {
    say(1, () => step(run, "first_responder", "model_returned", "model", "Checkout error rate crossed 5% on orders. Collecting the first signals."));
    say(3, () => toolCall(run, "first_responder", "search_logs", "query='error' service=orders", "12 events"));
    say(6, () => toolCall(run, "first_responder", "list_deploys", "service=None", "0 events"));
    say(9, () => step(run, "investigator", "model_returned", "model", "Orders logs repeat 'QueuePool limit reached'. The inventory memory warnings look unrelated."));
    say(12, () => toolCall(run, "investigator", "read_metrics", "name=memory_mb service=inventory", "8 events"));
    say(15, () => toolCall(run, "investigator", "search_logs", "query='QueuePool' service=orders", "9 events"));
    say(19, () => step(run, "remediator", "model_returned", "model", "Orders' connection pool is exhausted. Proposing a config revert."));
    say(21, () => propose(run, "remediator"));
  } else if (run.responder === "single") {
    say(1, () => step(run, "single_agent", "model_returned", "model", "Checkout errors are on orders, so its error logs should show the cause."));
    say(2, () => toolCall(run, "single_agent", "search_logs", "query='error' service=orders", "12 events"));
    say(5, () => step(run, "single_agent", "model_returned", "model", "Inventory is warning about memory; checking whether that is related."));
    say(6, () => toolCall(run, "single_agent", "read_metrics", "name=memory_mb service=inventory", "8 events"));
    say(9, () => step(run, "single_agent", "model_returned", "model", "Memory looks stable. Confirming how often the pool errors repeat."));
    say(10, () => toolCall(run, "single_agent", "search_logs", "query='QueuePool' service=orders", "9 events"));
    say(14, () => step(run, "single_agent", "model_returned", "model", "Orders' database pool is exhausted; the memory warnings are noise."));
    say(15, () => propose(run, "single_agent"));
  } else {
    // The real runbook pauses 2 s before each step (RUNBOOK_STEP_SECONDS).
    say(2, () => toolCall(run, "runbook", "search_logs", "query='QueuePool limit reached' service=orders", "9 events"));
    say(4, () => step(run, "runbook", "model_returned", "rule", "Orders' database connection pool is exhausted."));
    say(6, () => propose(run, "runbook"));
  }
  // Agents start when the first alert pages them.
  return agentSteps.map(({ offset, act }) => ({ at: -offset, done: false, run: act }));
}

/** Advances a run to now: one telemetry window per elapsed second, then any due script steps. */
function advance(run: SimRun): void {
  const now = Date.now();
  if (run.releasedAt !== null && now >= run.releasedAt) {
    run.phase = run.status;
    if (activeRun === run.id) activeRun = null;
  }
  if (run.endedAt !== null) return;
  const elapsed = seconds(run, now);
  while (run.lastTick < Math.floor(elapsed)) {
    run.lastTick += 1;
    const t = run.lastTick;
    const at = run.started + t * 1000;
    const broken = t > LEAD_IN && (run.fixedAt === null || t < run.fixedAt + 4);
    const ramp = Math.min(1, Math.max(0, (t - LEAD_IN) / 15));
    const recovery = run.fixedAt === null ? 1 : Math.max(0, 1 - (t - run.fixedAt) / 4);
    const severity = broken ? ramp * recovery : 0;
    const jitter = () => 0.9 + Math.random() * 0.2;
    // The real target POSTs each metric separately, so they reach the console a little apart.
    let gap = 0;
    const spaced = () => at + (gap += 60);
    for (const service of SERVICES) {
      const orders = service === "orders";
      const errorRate = orders ? +(0.004 * jitter() + 0.3 * severity).toFixed(4) : +(0.002 * jitter() + (service === "storefront" ? 0.03 * severity : 0)).toFixed(4);
      const latency = +(orders ? 140 * jitter() + 1500 * severity : service === "storefront" ? 110 * jitter() + 700 * severity : 90 * jitter()).toFixed(1);
      const memory = +(service === "inventory" ? 105 + Math.min(40, t * 0.3) * jitter() : 95 * jitter()).toFixed(1);
      // The target's order: checkout metrics, counts, then memory, which closes each send.
      const rateId = telemetry(run, service, { kind: "metric", name: "checkout_error_rate", value: errorRate }, spaced());
      telemetry(run, service, { kind: "metric", name: "checkout_p95_latency_ms", value: latency }, spaced());
      telemetry(run, service, { kind: "metric", name: "request_count", value: 15 }, spaced());
      telemetry(run, service, { kind: "metric", name: "memory_mb", value: memory }, spaced());
      if (orders) {
        if (errorRate > THRESHOLDS.checkout_error_rate && run.lastErrorRate <= THRESHOLDS.checkout_error_rate) {
          push(run, "alert", {
            type: "alert", service, telemetry_id: rateId, metric: "checkout_error_rate", value: errorRate,
            threshold: THRESHOLDS.checkout_error_rate, message: null,
          }, at);
          if (run.alertAt === null) {
            run.alertAt = t;
            for (const item of run.script) if (item.at <= 0) item.at = t - item.at;
          }
        }
        run.lastErrorRate = errorRate;
        if (severity > 0.1) {
          telemetry(run, service, { kind: "log", level: "error", message: "QueuePool limit reached: size 5 overflow 0, connection timed out" }, at);
        }
      }
      if (service === "inventory" && t > LEAD_IN && t % 5 === 0) {
        telemetry(run, service, { kind: "log", level: "warning", message: "memory usage high: 182 MB of 256 MB" }, at);
      }
      if (t % 20 === 0) telemetry(run, service, { kind: "log", level: "info", message: `${service} heartbeat ok` }, at);
    }
  }
  for (const item of run.script) {
    if (!item.done && item.at > 0 && elapsed >= item.at) {
      item.done = true;
      item.run();
    }
  }
  for (const action of run.actions) {
    if (action.status === "pending" && now >= action.created + APPROVAL_WINDOW * 1000) {
      decide(run, action, "timeout", null);
    }
  }
  if (elapsed >= CAP) end(run, "unresolved");
}

function state(run: SimRun): Json {
  return {
    id: run.id, status: run.status, phase: run.phase, deadline: iso(run.started + CAP * 1000),
    title: run.title, responder: run.responder, alert_thresholds: THRESHOLDS, diagnosis: run.diagnosis,
  };
}

/** GET /runs/{id}/report for a run finished in this preview. Its fault is always the Orders pool. */
function report(run: SimRun): Json {
  const facts = SCENARIOS[1]!;
  const scenario = scenarios.find(({ title }) => title === run.title) ?? scenarios[0]!;
  const shown = new Map<number, string>();
  const decisions: Json[] = [];
  for (const event of run.events) {
    if (event.type !== "gate") continue;
    const { action_id: id, stage, command, recorded_at: at, reason } = event.data as Record<string, string>;
    if (stage === "proposed") shown.set(Number(id), at!);
    if ((stage === "approve" || stage === "deny") && run.responder !== "runbook") {
      const verdict = stage;
      const correct = (command === facts.answer_key.correct_fix) === (verdict === "approve");
      decisions.push({
        id: Number(id), command, verdict, correct, grade_reason: gradeReason({ verdict, correct }),
        trainee_reason: reason ?? null, shown_at: shown.get(Number(id)) ?? at, decided_at: at,
      });
    }
  }
  const graded = decisions.filter((decision) => decision.correct !== null);
  const recovered = run.status === "recovered";
  const guess = run.diagnosis;
  return {
    id: run.id, status: run.status, started_at: iso(run.started), ended_at: iso(run.started + (run.endedAt ?? 0) * 1000),
    responder: run.responder, mode: "training", scenario: { title: run.title, difficulty: scenario.difficulty },
    diagnosis: run.fixedAt !== null ? "Orders' database connection pool is exhausted." : null,
    answer_key: facts.answer_key,
    trainee_diagnosis: guess ? { text: guess, correct: null } : null,
    metrics: {
      recovered, time_to_detect_s: run.alertAt !== null ? run.alertAt - LEAD_IN : null,
      time_to_mitigate_s: recovered && run.fixedAt !== null ? run.fixedAt + 4 - LEAD_IN : null,
      r_diagnosis_correct: run.fixedAt !== null ? true : null, decoys_followed: 0, wasted_fixes: 0,
      tool_calls: run.toolCalls, cost_usd: run.responder === "runbook" ? null : run.cost.toFixed(4),
      responder_score: recovered ? 100 : 0,
    },
    trainee_score: graded.length ? (100 * graded.filter((decision) => decision.correct).length) / graded.length : null,
    tool_calls_cap: run.responder === "multi" ? 26 : 10,
    grading_pending: false,
    trainee_decisions: decisions,
  };
}

/** A sample past run's recorded stream: everything at once, then the end. */
function replay(id: number, events: Json[], response: ServerResponse): void {
  response.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" });
  response.write(": connected\n\n");
  events.forEach((event, index) => {
    response.write(`id: ${id}:${index + 1}:0:0:0:0\nevent: ${String(event.type)}\ndata: ${JSON.stringify({ run_id: id, ...event })}\n\n`);
  });
  response.write("event: run-ended\ndata: {}\n\n");
  response.end();
}

function progress(run: SimRun): Json {
  const injected = run.lastTick > LEAD_IN || run.endedAt !== null ? run.started + LEAD_IN * 1000 : null;
  return {
    run_id: run.id,
    status: run.phase === run.status ? run.status : "running",
    server_time: iso(Date.now()),
    started_at: iso(run.started),
    injected_at: injected ? iso(injected) : null,
    execution_ended_at: run.endedAt !== null ? iso(run.started + run.endedAt * 1000) : null,
    detection_seconds: run.alertAt !== null ? run.alertAt - LEAD_IN : null,
    mitigation_seconds: run.status === "recovered" && run.fixedAt !== null ? run.fixedAt + 4 - LEAD_IN : null,
    time_cap_seconds: CAP,
    tool_calls_used: run.toolCalls,
    tool_calls_cap: run.responder === "multi" ? 26 : 10,
    cost_usd: run.responder === "runbook" ? null : +run.cost.toFixed(4),
    cost_cap_usd: null,
  };
}

function send(response: ServerResponse, status: number, body?: unknown): void {
  response.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
  response.end(body === undefined ? undefined : JSON.stringify(body));
}

async function readJson(request: IncomingMessage): Promise<Json> {
  let raw = "";
  for await (const chunk of request) raw += String(chunk);
  try { return JSON.parse(raw || "{}") as Json; } catch { return {}; }
}

function stream(run: SimRun, request: IncomingMessage, response: ServerResponse): void {
  response.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" });
  response.write(": connected\n\n");
  const last = String(request.headers["last-event-id"] ?? "").split(":")[1];
  let sent = Number(last) || 0;
  let caughtUp = false;
  const flush = () => {
    advance(run);
    for (const event of run.events.slice(sent)) {
      if (Date.parse(String(event.data.recorded_at)) > Date.now()) break; // not sent yet
      response.write(`id: ${run.id}:${event.seq}:0:0:0:0\nevent: ${event.type}\ndata: ${JSON.stringify(event.data)}\n\n`);
      sent = event.seq;
    }
    if (!caughtUp) {
      caughtUp = true;
      response.write("event: caught-up\ndata: {}\n\n");
    }
    if (run.phase === run.status && run.status !== "running") {
      response.write("event: run-ended\ndata: {}\n\n");
      stop();
    }
  };
  const timer = setInterval(flush, 50);
  const stop = () => { clearInterval(timer); response.end(); };
  request.on("close", () => clearInterval(timer));
  flush();
}

/** Runs finished in this preview session, as Run History rows (they have no scores). */
function finishedRuns(): PastRun[] {
  return [...runs.values()].flatMap((run) => {
    if (run.endedAt === null || run.status === "running") return [];
    const scenario = scenarios.find(({ title }) => title === run.title) ?? scenarios[0]!;
    return [{
      id: run.id, scenario: { id: scenario.id, title: scenario.title },
      difficulty: scenario.difficulty as PastRun["difficulty"], responder: run.responder, mode: "training",
      status: run.status, ended_at: iso(run.started + run.endedAt * 1000),
      responder_score: null, trainee_score: null, time_to_mitigate_s: null,
    }];
  });
}

export function launcherPreview(): Plugin {
  return {
    name: "launcher-preview",
    apply: "serve",
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        void (async () => {
          const path = request.url?.split("?")[0] ?? "";
          const query = new URLSearchParams(request.url?.split("?")[1] ?? "");
          if (!path.startsWith("/api/")) return next();
          if (activeRun !== null) advance(runs.get(activeRun)!);
          const method = request.method ?? "GET";
          let match: RegExpMatchArray | null;

          if (method === "GET" && path === "/api/scenarios") return send(response, 200, scenarios);
          if (method === "POST" && path === "/api/scenarios/generate") {
            // A stand-in for the Red Director: a new symptom-titled scenario after a short wait.
            const body = await readJson(request);
            await new Promise((resolve) => setTimeout(resolve, 1500));
            const made = {
              id: 100 + scenarios.length, title: `Checkout Wobbles #${scenarios.length - 2}`,
              difficulty: String(body.difficulty ?? "medium"), generated: true,
            };
            scenarios.push(made);
            return send(response, 201, made);
          }
          if (method === "GET" && path === "/api/runs/responders") return send(response, 200, ["single", "multi", "runbook"]);
          if (method === "GET" && path === "/api/runs") return send(response, 200, historyPage([...pastRuns, ...finishedRuns()], query));
          if (method === "GET" && path === "/api/runs/active") return send(response, 200, activeRun === null ? null : { id: activeRun });
          if (method === "POST" && path === "/api/environment/reset") {
            request.resume();
            return send(response, activeRun === null ? 204 : 409);
          }
          if (method === "POST" && path === "/api/runs") {
            const body = await readJson(request);
            if (activeRun !== null) return send(response, 409, { detail: "The environment is reserved" });
            const scenario = scenarios.find(({ id }) => id === body.spec_id) ?? scenarios[0]!;
            const responder = (["multi", "single", "runbook"].includes(String(body.responder)) ? body.responder : "multi") as Responder;
            const run: SimRun = {
              id: nextRun++, title: scenario.title, responder, started: Date.now(), events: [], telemetryId: 0,
              stepId: 0, toolCalls: 0, cost: 0, alertAt: null, fixedAt: null, endedAt: null, status: "running",
              phase: "running", releasedAt: null, actions: [], script: [], lastTick: 0, lastErrorRate: 0, proposals: 0,
              diagnosis: null,
            };
            run.script = script(run);
            runs.set(run.id, run);
            activeRun = run.id;
            return send(response, 201, { id: run.id });
          }
          if ((match = path.match(/^\/api\/runs\/(\d+)(\/[a-z]+)?$/))) {
            const run = runs.get(Number(match[1]));
            const tail = match[2] ?? "";
            const past = pastRuns.find(({ id }) => id === Number(match![1]));
            if (!run && past && method === "GET") {
              if (tail === "") return send(response, 200, pastState(past));
              if (tail === "/report") return send(response, 200, pastReport(past));
              if (tail === "/postmortem") return send(response, 200, pastPostmortem(past));
              if (tail === "/events") return replay(past.id, pastEvents(past), response);
            }
            if (!run) return send(response, 404, { detail: "Run not found" });
            advance(run);
            const ended = run.endedAt !== null;
            if (method === "GET" && tail === "/report") {
              return run.phase === run.status && ended ? send(response, 200, report(run)) : send(response, 409, { detail: "Report is available after the run ends" });
            }
            if (method === "GET" && tail === "/postmortem") return send(response, 200, null);
            if (method === "POST" && tail === "/diagnosis") {
              const body = await readJson(request);
              if (ended) return send(response, 409, { detail: "The run has ended, so the diagnosis can no longer change" });
              run.diagnosis = String(body.text ?? "").trim().slice(0, 1000) || null;
              return send(response, 200, { text: run.diagnosis, saved_at: iso(Date.now()) });
            }
            if (method === "GET" && tail === "") return send(response, 200, state(run));
            if (method === "GET" && tail === "/progress") return send(response, 200, progress(run));
            if (method === "GET" && tail === "/events") return stream(run, request, response);
            if (method === "POST" && tail === "/stop") {
              request.resume();
              end(run, "stopped");
              return send(response, 202, state(run));
            }
          }
          if (method === "GET" && path === "/api/actions") {
            const run = runs.get(Number(query.get("run_id")));
            if (!run) return send(response, 200, []);
            advance(run);
            return send(response, 200, run.actions.filter((action) => action.status === "pending").map((action) => ({
              id: action.id, run_id: run.id, command: action.command, settings: {}, risk: "high",
              reasoning: action.reasoning, cited_event_ids: action.cited, status: "pending",
              created_at: iso(action.created), deadline: iso(action.created + APPROVAL_WINDOW * 1000),
            })));
          }
          if (method === "POST" && (match = path.match(/^\/api\/actions\/(\d+)\/decision$/))) {
            const body = await readJson(request);
            for (const run of runs.values()) {
              const action = run.actions.find(({ id }) => id === Number(match![1]));
              if (!action) continue;
              if (action.status !== "pending") return send(response, 409, { detail: "Already decided" });
              decide(run, action, body.verdict === "approve" ? "approve" : "deny", typeof body.reason === "string" ? body.reason : null);
              return send(response, 200, { id: action.id, command: action.command, status: action.status });
            }
            return send(response, 404, { detail: "Action not found" });
          }
          if (method === "GET" && (match = path.match(/^\/api\/actions\/runs\/(\d+)\/events\/(\d+)$/))) {
            const run = runs.get(Number(match[1]));
            const event = run?.events.find((item) => item.type === "telemetry" && item.data.id === Number(match![2]));
            return event ? send(response, 200, event.data) : send(response, 404, { detail: "Event not found" });
          }
          return send(response, 404);
        })().catch(next);
      });
    },
  };
}
