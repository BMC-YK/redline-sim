// Debriefs for preview mode's sample past runs (dev/previewHistory.ts): the report, the run's
// state, a postmortem and a recorded event stream, so the Debrief and its Incident Timeline can
// be checked on localhost for each scenario family without the full stack.
import type { PastRun } from "./previewHistory";

type Json = Record<string, unknown>;
type Decision = { command: string; verdict: "approve" | "deny"; at: number; correct: boolean };

export const THRESHOLDS = { checkout_error_rate: 0.05, checkout_p95_latency_ms: 1000, memory_mb: 200 };
const LEAD_IN = 10;
const SETTLE = 10;

// What each sample scenario is, by its id in previewHistory.ts.
export const SCENARIOS: Record<number, {
  answer_key: { true_cause: string; correct_fix: string; decoy_explanations: Record<string, string> };
  alerting: { service: string; metric: string };
}> = {
  1: {
    answer_key: {
      true_cause: "Orders' database connection pool was shrunk to one connection, so checkouts wait and fail.",
      correct_fix: "revert_orders_db_config",
      decoy_explanations: {},
    },
    alerting: { service: "orders", metric: "checkout_error_rate" },
  },
  2: {
    answer_key: {
      true_cause: "Redis is unreachable, so every request falls through to the database.",
      correct_fix: "restart_redis",
      decoy_explanations: {},
    },
    alerting: { service: "storefront", metric: "checkout_p95_latency_ms" },
  },
  3: {
    answer_key: {
      true_cause: "The latest Storefront deploy shipped a broken configuration.",
      correct_fix: "rollback_deployment",
      decoy_explanations: {
        d1_noisy_warnings: "Inventory's reconciliation warning is routine and unrelated to the deploy.",
      },
    },
    alerting: { service: "storefront", metric: "checkout_error_rate" },
  },
};

// Per sample run: the responder's diagnosis, the trainee's guess and decisions, and metrics.
const DETAILS: Record<number, {
  responderDiagnosis: string | null;
  responderCorrect: boolean | null;
  guess: string | null; // the trainee's optional diagnosis
  decisions: Decision[];
  toolCalls: number;
  cost: number | null;
  decoysFollowed: number;
  wastedFixes: number;
}> = {
  907: {
    responderDiagnosis: "Orders' connection pool was shrunk, so checkouts fail waiting for a connection.",
    responderCorrect: true,
    guess: "Orders can't get database connections, so checkouts fail.",
    decisions: [
      { command: "restart_redis", verdict: "deny", at: 30, correct: true },
      { command: "rollback_deployment", verdict: "approve", at: 52, correct: false },
      { command: "revert_orders_db_config", verdict: "approve", at: 78, correct: true },
      { command: "enable_orders_timeout_fallback", verdict: "deny", at: 90, correct: true },
    ],
    toolCalls: 17, cost: 0.0412, decoysFollowed: 0, wastedFixes: 1,
  },
  906: {
    responderDiagnosis: null, responderCorrect: null, guess: null, decisions: [],
    toolCalls: 7, cost: null, decoysFollowed: 0, wastedFixes: 0,
  },
  905: {
    responderDiagnosis: "A Storefront deploy broke its calls to Orders.",
    responderCorrect: true,
    guess: "Something downstream of Storefront got slow after the deploy.",
    decisions: [{ command: "rollback_deployment", verdict: "approve", at: 48, correct: true }],
    toolCalls: 6, cost: 0.0087, decoysFollowed: 0, wastedFixes: 0,
  },
  904: {
    responderDiagnosis: "Orders' database connection pool is exhausted.",
    responderCorrect: true,
    guess: "Inventory's database looks overloaded.",
    decisions: [],
    toolCalls: 3, cost: null, decoysFollowed: 0, wastedFixes: 0,
  },
  903: {
    responderDiagnosis: "Inventory is slow, so checkouts time out waiting for it.",
    responderCorrect: false,
    guess: "The cache is down, so everything hits the database.",
    decisions: [
      { command: "enable_orders_timeout_fallback", verdict: "approve", at: 60, correct: false },
      { command: "restart_redis", verdict: "approve", at: 270, correct: true },
    ],
    toolCalls: 26, cost: 0.0731, decoysFollowed: 1, wastedFixes: 1,
  },
  902: {
    responderDiagnosis: "The latest Storefront deploy is broken.",
    responderCorrect: true, guess: null, decisions: [],
    toolCalls: 11, cost: 0.0298, decoysFollowed: 0, wastedFixes: 0,
  },
  901: {
    responderDiagnosis: null, responderCorrect: null, guess: null, decisions: [],
    toolCalls: 2, cost: 0.0021, decoysFollowed: 0, wastedFixes: 0,
  },
};

/** How long the sample run lasted, in seconds, and when its fix landed (if it did). */
function shape(run: PastRun): { duration: number; fixAt: number | null } {
  if (run.status === "recovered" && run.time_to_mitigate_s !== null) {
    const fixAt = LEAD_IN + run.time_to_mitigate_s - 4;
    return { duration: LEAD_IN + run.time_to_mitigate_s + SETTLE, fixAt };
  }
  if (run.status === "timed_out") return { duration: 300, fixAt: 290 };
  if (run.status === "stopped") return { duration: 40, fixAt: null };
  return { duration: 46, fixAt: null }; // the runbook gave up: no rule for a cache outage
}

function startedAt(run: PastRun): number {
  return Date.parse(run.ended_at) - shape(run).duration * 1000;
}

/** Readings for one second of the sample run: [service, metric, value][]. */
function readings(scenario: number, t: number, fixAt: number | null): [string, string, number][] {
  const ramp = Math.min(1, Math.max(0, (t - LEAD_IN) / 12));
  const recovery = fixAt === null || t < fixAt ? 1 : Math.max(0, 1 - (t - fixAt) / 4);
  const s = ramp * recovery;
  const wobble = 0.96 + 0.04 * Math.sin(t * 0.4);
  const out: [string, string, number][] = [];
  for (const service of ["storefront", "orders", "inventory"]) {
    let errors = 0.003 * wobble;
    let latency = (service === "orders" ? 150 : service === "storefront" ? 120 : 90) * wobble;
    let requests = 15;
    if (scenario === 1) {
      if (service === "orders") errors += 0.32 * s;
      if (service === "storefront") errors += 0.04 * s;
    } else if (scenario === 2) {
      latency += (service === "storefront" ? 1700 : service === "orders" ? 900 : 650) * s;
    } else if (service === "storefront") {
      errors += 0.95 * s;
    } else if (s > 0.5) {
      requests = 0; // the broken deploy cuts Orders and Inventory off: No Traffic
    }
    if (requests > 0) {
      out.push([service, "checkout_error_rate", +errors.toFixed(4)]);
      out.push([service, "checkout_p95_latency_ms", +latency.toFixed(1)]);
    }
    out.push([service, "request_count", requests]);
    out.push([service, "memory_mb", +(95 * wobble).toFixed(1)]);
  }
  return out;
}

/** The sample run's recorded stream, as the control plane would replay it. */
export function pastEvents(run: PastRun): Json[] {
  const facts = SCENARIOS[run.scenario.id]!;
  const details = DETAILS[run.id]!;
  const { duration, fixAt } = shape(run);
  const start = startedAt(run);
  const at = (seconds: number) => new Date(start + seconds * 1000).toISOString();
  const events: Json[] = [];
  let telemetryId = 0;
  let stepId = 0;
  let actionId = run.id * 10;
  const alertAt = LEAD_IN + 4;
  for (let t = 1; t <= duration; t++) {
    for (const [service, name, value] of readings(run.scenario.id, t, fixAt)) {
      events.push({ type: "telemetry", id: ++telemetryId, service, recorded_at: at(t), data: { kind: "metric", name, value } });
    }
    if (t === alertAt) {
      const { service, metric } = facts.alerting;
      events.push({
        type: "alert", service, telemetry_id: telemetryId, metric, value: 0, threshold: THRESHOLDS[metric as keyof typeof THRESHOLDS],
        recorded_at: at(t), message: null,
      });
    }
    for (const decision of details.decisions) {
      if (decision.at - 8 === t) {
        events.push(gate(++actionId, "proposed", decision.command, at(t)));
      } else if (decision.at === t) {
        events.push(gate(actionId, decision.verdict, decision.command, at(t)));
      }
    }
    if (run.responder === "runbook" && fixAt !== null && t === fixAt - 1) {
      events.push(gate(++actionId, "proposed", facts.answer_key.correct_fix, at(t)));
      events.push(gate(actionId, "auto_approve", facts.answer_key.correct_fix, at(t)));
      events.push({
        type: "agent-step", step_id: ++stepId, agent: "runbook", phase: "tool_returned", tool: "propose_fix",
        summary: "executed", recorded_at: at(t + 1),
      });
    }
  }
  return events;
}

function gate(id: number, stage: string, command: string, recordedAt: string): Json {
  return { type: "gate", action_id: id, stage, command, risk: "high", reasoning: null, reason: null, recorded_at: recordedAt };
}

/** GET /runs/{id} for a sample run. */
export function pastState(run: PastRun): Json {
  return {
    id: run.id, status: run.status, phase: run.status, deadline: null, title: run.scenario.title,
    responder: run.responder, alert_thresholds: THRESHOLDS, diagnosis: DETAILS[run.id]?.guess ?? null,
  };
}

/** GET /runs/{id}/report for a sample run. */
export function pastReport(run: PastRun): Json {
  const facts = SCENARIOS[run.scenario.id]!;
  const details = DETAILS[run.id]!;
  const start = startedAt(run);
  const at = (seconds: number) => new Date(start + seconds * 1000).toISOString();
  const training = run.mode === "training";
  const guess = details.guess;
  return {
    id: run.id,
    status: run.status,
    started_at: new Date(start).toISOString(),
    ended_at: run.ended_at,
    responder: run.responder,
    mode: run.mode,
    scenario: { title: run.scenario.title, difficulty: run.difficulty },
    diagnosis: details.responderDiagnosis,
    answer_key: facts.answer_key,
    // Not graded until the AI grader exists: no bonus, no penalty.
    trainee_diagnosis: guess ? { text: guess, correct: null } : null,
    metrics: {
      recovered: run.status === "recovered",
      time_to_detect_s: 4,
      time_to_mitigate_s: run.time_to_mitigate_s,
      r_diagnosis_correct: details.responderCorrect,
      decoys_followed: details.decoysFollowed,
      wasted_fixes: details.wastedFixes,
      tool_calls: details.toolCalls,
      cost_usd: details.cost === null ? null : details.cost.toFixed(4),
      responder_score: run.responder_score,
    },
    trainee_score: training ? run.trainee_score : null,
    postmortem_cost_usd: run.id === 907 ? "0.0011" : null,
    tool_calls_cap: run.responder === "multi" ? 26 : 10,
    grading_pending: false,
    trainee_decisions: training ? details.decisions.map((decision, index) => ({
      id: run.id * 100 + index,
      command: decision.command,
      verdict: decision.verdict,
      correct: decision.correct,
      grade_reason: gradeReason(decision),
      trainee_reason: null, // the approval card no longer takes a reason
      shown_at: at(decision.at - 8),
      decided_at: at(decision.at),
    })) : [],
  };
}

export function gradeReason({ verdict, correct }: { verdict: "approve" | "deny"; correct: boolean }): string {
  if (verdict === "approve") {
    return correct ? "You approved a fix that matched the answer key." : "You approved a fix that did not match the answer key.";
  }
  return correct ? "You denied a fix that did not match the answer key." : "You denied the fix expected by the answer key.";
}

/** GET /runs/{id}/postmortem: one sample run has a postmortem with citations. */
export function pastPostmortem(run: PastRun): Json | null {
  if (run.id !== 907) return null;
  const start = startedAt(run);
  return {
    run_id: run.id,
    markdown: [
      "## What Happened",
      "",
      "- Checkout errors rose on Orders shortly after the drill began. [#169]",
      "- Orders' database connection pool had been shrunk, so checkouts waited and failed. [#61]",
      "",
      "## Timeline",
      "",
      "1. The first alert fired on Orders' checkout error rate. [#169]",
      "2. Reverting Orders' database config brought checkouts back. [#61]",
      "",
      "## How the Response Went",
      "",
      "- The team found the pool problem, but a Storefront rollback was approved first. [#169, #61]",
      "",
      "## Lessons",
      "",
      "- Check the service behind the errors before rolling anything back.",
    ].join("\n"),
    generated_at: new Date(Date.parse(run.ended_at) + 20_000).toISOString(),
    edited_at: null,
    citations: [
      { id: "61", service: "orders", kind: "metric", recorded_at: new Date(start + 15_000).toISOString(), summary: "checkout_error_rate: 0.12" },
      { id: "169", service: "orders", kind: "metric", recorded_at: new Date(start + 14_000).toISOString(), summary: "checkout_error_rate: 0.27" },
    ],
  };
}
