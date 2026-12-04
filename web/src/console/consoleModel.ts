// Pure helpers behind the Live Console. No React, so tests/consoleModel.test.mjs can run them.
import type { AgentStepEvent, GateEvent, Metric, RunEvent } from "../api/sse";

export const SERVICES = ["storefront", "orders", "inventory"] as const;
export const HEALTH_METRICS = ["checkout_p95_latency_ms", "checkout_error_rate", "memory_mb"] as const;
export type HealthMetric = (typeof HEALTH_METRICS)[number];
export type Thresholds = Partial<Record<Metric, number>>;
export type Responder = "single" | "multi" | "runbook";

// ---------------------------------------------------------------- service health

export type HealthLabel = "Healthy" | "Warning" | "Critical" | "No Data" | "No Traffic";

/** How close a reading is to its alert threshold: 1 means at the threshold. */
export function thresholdRatio(value: number | undefined, threshold: number | undefined): number | null {
  if (value === undefined || threshold === undefined || !(threshold > 0)) return null;
  return Math.max(0, value / threshold);
}

/** A service's worst ratio over the metrics that have a threshold. */
export function serviceRatio(
  readings: Partial<Record<Metric, number>>,
  thresholds: Thresholds,
): number | null {
  const ratios = HEALTH_METRICS
    .map((metric) => thresholdRatio(readings[metric], thresholds[metric]))
    .filter((ratio): ratio is number => ratio !== null);
  return ratios.length ? Math.max(...ratios) : null;
}

export function healthLabel(ratio: number | null): HealthLabel {
  if (ratio === null) return "No Data";
  return ratio >= 1 ? "Critical" : ratio >= 0.75 ? "Warning" : "Healthy";
}

/**
 * The color for each label: 0 green (Healthy), 0.5 amber (Warning), 1 red (Critical). The
 * console animates between them, so a change glides but every state settles on its own color.
 */
export function healthTone(ratio: number | null): number {
  return { "No Data": 0, "No Traffic": 0, Healthy: 0, Warning: 0.5, Critical: 1 }[healthLabel(ratio)];
}

/**
 * A service's label from its latest reading. A service that served no requests in the last
 * 5 s reads No Traffic (a real clue: a broken deploy upstream cuts it off), not Healthy.
 */
export function serviceLabel(reading: Reading | undefined, thresholds: Thresholds): HealthLabel {
  if (reading?.request_count === 0) return "No Traffic";
  return healthLabel(reading ? serviceRatio(reading, thresholds) : null);
}

// ---------------------------------------------------------------- readings

/** One telemetry send from one service: every metric it reported that second. */
export type Reading = Partial<Record<Metric, number>>;

// During a run every send ends with memory (target-app telemetry.py), so it closes the reading.
const LAST_METRIC: Metric = "memory_mb";

/**
 * Adds one metric event to the service's reading in progress. Returns the readings it
 * completed: the send closes on its last metric, or when a metric repeats (a new send began).
 * Points are made per send, so a sparkline never mixes one second's metrics with the next.
 */
export function addMetric(
  pending: Reading,
  name: Metric,
  value: number,
): { pending: Reading; done: Reading[] } {
  const done: Reading[] = [];
  let next = pending;
  if (name in next) {
    done.push(next);
    next = {};
  }
  next = { ...next, [name]: value };
  if (name === LAST_METRIC) {
    done.push(next);
    next = {};
  }
  return { pending: next, done };
}

/** One sparkline point per reading: the service's worst threshold ratio that second. */
export function ratioSeries(readings: readonly Reading[] | undefined, thresholds: Thresholds): number[] {
  return (readings ?? []).map((reading) => serviceRatio(reading, thresholds) ?? 0);
}

export const SPARK_SLOTS = 90; // one point per telemetry window: about 90 s

/**
 * An SVG path for a sparkline of ratios. The scale is fixed: every reading has its own slot,
 * newest at the right edge, and 1 (the threshold) sits at a fixed height, so the line scrolls
 * left as readings arrive instead of stretching and jumping while the history fills up.
 */
export function sparkPath(ratios: readonly number[], width = 220, height = 32): string {
  const points = ratios.slice(-SPARK_SLOTS);
  if (points.length < 2) return "";
  const top = 1.25;
  const step = width / (SPARK_SLOTS - 1);
  const offset = width - (points.length - 1) * step;
  return points
    .map((ratio, index) => {
      const x = (offset + index * step).toFixed(1);
      const y = (height - (Math.min(ratio, top) / top) * height).toFixed(1);
      return `${index ? "L" : "M"}${x} ${y}`;
    })
    .join(" ");
}

export function formatMetric(metric: HealthMetric, value: number | undefined): string {
  if (value === undefined) return "—";
  if (metric === "checkout_error_rate") return `${(value * 100).toFixed(value >= 0.1 ? 1 : 2)}%`;
  if (metric === "checkout_p95_latency_ms") {
    return value >= 1000 ? `${(value / 1000).toFixed(2)} s` : `${Math.round(value)} ms`;
  }
  return `${Math.round(value)} MB`;
}

// ---------------------------------------------------------------- feed

export type FeedKind = "alert" | "agent" | "tool" | "gate" | "log";
export type FeedItem = {
  key: string;
  kind: FeedKind;
  at: number; // ms since epoch
  title: string;
  body: string;
  mono: boolean;
  count: number; // > 1 for grouped log lines
  eventIds: number[]; // telemetry ids this item shows, for citations
  level?: string;
  note?: string; // an agent's own words for a tool call, shown above it
};

export const FEED_LIMIT = 150;

const AGENT_NAMES: Record<string, string> = {
  first_responder: "First Responder",
  investigator: "Investigator",
  remediator: "Remediator",
  single_agent: "Single Agent",
  runbook: "Runbook Bot",
};

export function agentName(agent: string): string {
  return AGENT_NAMES[agent] ?? agent.replaceAll("_", " ");
}

/** "revert_orders_db_config" -> "Revert Orders DB Config". */
export function commandTitle(command: string): string {
  const upper = new Set(["db", "api", "id"]);
  const small = new Set(["a", "an", "and", "for", "in", "of", "on", "or", "the", "to", "with"]);
  return command
    .split("_")
    .filter(Boolean)
    .map((word, index) => (upper.has(word) ? word.toUpperCase()
      : index > 0 && small.has(word) ? word : capitalize(word)))
    .join(" ");
}

const METRIC_LABELS: Record<Metric, string> = {
  checkout_error_rate: "Checkout error rate",
  checkout_p95_latency_ms: "Checkout p95 latency",
  memory_mb: "Memory",
  request_count: "Requests",
  error_count: "Errors",
};

export function metricLabel(metric: Metric | string): string {
  return metric in METRIC_LABELS ? METRIC_LABELS[metric as Metric] : metric;
}

export function formatAny(metric: Metric, value: number): string {
  return (HEALTH_METRICS as readonly string[]).includes(metric)
    ? formatMetric(metric as HealthMetric, value)
    : String(value);
}

const GATE_TITLES: Record<GateEvent["stage"], string> = {
  proposed: "requested approval",
  approve: "approved by you",
  deny: "denied by you",
  timeout: "denied: no decision in time",
  auto_approve: "approved automatically",
};

export function capitalize(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/**
 * Turns the stream into feed items, newest first. Each tool call's request and result
 * become one item. A model reply only shows when it says something beyond the tool it
 * calls. Log lines with the same service, level and message are grouped.
 */
export function buildFeed(events: readonly RunEvent[]): FeedItem[] {
  const items: FeedItem[] = [];
  const openCalls = new Map<string, FeedItem>();
  const thoughts = new Map<string, FeedItem>(); // an agent's last words, if a tool call may follow
  const logGroups = new Map<string, FeedItem>();

  for (const event of events) {
    const at = Date.parse(event.recorded_at);
    if (!Number.isFinite(at)) continue;
    if (event.type === "alert") {
      items.push({
        key: `alert-${event.telemetry_id}`,
        kind: "alert",
        at,
        title: event.message ?? `${metricLabel(event.metric)} crossed ${formatAny(event.metric, event.threshold)}`,
        body: `${capitalize(event.service)}: ${metricLabel(event.metric)} is ${formatAny(event.metric, event.value)}.`,
        mono: false,
        count: 1,
        eventIds: [event.telemetry_id],
      });
    } else if (event.type === "agent-step") {
      addStep(event, at, items, openCalls, thoughts);
    } else if (event.type === "gate") {
      const reason = event.stage === "proposed" ? event.reasoning : event.reason;
      items.push({
        key: `gate-${event.action_id}-${event.stage}`,
        kind: "gate",
        at,
        // The Gate runs an agent's low-risk command at once (FR-30 holds only high risk), so
        // its proposal isn't a request: saying so keeps it from looking like a missed approval.
        title: `${commandTitle(event.command)} ${
          event.stage === "proposed" && event.risk === "low"
            ? "ran without approval (low risk)"
            : GATE_TITLES[event.stage]}`,
        body: reason ? `${event.command} · ${reason}` : event.command,
        mono: !reason,
        count: 1,
        eventIds: [],
      });
    } else if (event.data.kind === "log") {
      const { level, message } = event.data;
      const group = `${event.service}|${level}|${message}`;
      const existing = logGroups.get(group);
      if (existing) {
        existing.count += 1;
        existing.at = Math.max(existing.at, at);
        existing.eventIds.push(event.id);
        continue;
      }
      const item: FeedItem = {
        key: `log-${event.id}`,
        kind: "log",
        at,
        title: `${capitalize(event.service)} · ${capitalize(level)}`,
        body: message,
        mono: true,
        count: 1,
        eventIds: [event.id],
        level,
      };
      logGroups.set(group, item);
      items.push(item);
    }
  }
  // Newest first; within the same moment, the later event first.
  const order = new Map(items.map((item, index) => [item, index]));
  return items.sort((a, b) => b.at - a.at || (order.get(b) ?? 0) - (order.get(a) ?? 0));
}

function addStep(
  event: AgentStepEvent,
  at: number,
  items: FeedItem[],
  openCalls: Map<string, FeedItem>,
  thoughts: Map<string, FeedItem>,
): void {
  const who = agentName(event.agent);
  const summary = event.summary?.trim() ?? "";
  // An agent says why, then calls a tool: show both as one item, its words above the call,
  // so the feed doesn't read like every thought is said twice.
  const thought = thoughts.get(event.agent);
  thoughts.delete(event.agent);
  // The agent loop's bookkeeping (started, model_requested, stopped) isn't something the agent
  // said; a failed model call is shown as what it is.
  if (LOOP_PHASES.has(event.phase)) return;
  if (event.phase === "model_error") {
    items.push({
      key: `step-${event.step_id}`,
      kind: "agent",
      at,
      title: `${who}'s model call failed`,
      body: MODEL_ERRORS[summary] ?? "The model call failed.",
      mono: false,
      count: 1,
      eventIds: [],
    });
    return;
  }
  if (event.phase === "handoff" || event.phase === "result") {
    const line = handoffLine(event.phase, who, summary);
    if (line) {
      items.push({
        key: `step-${event.step_id}`,
        kind: "agent",
        at,
        title: line,
        body: "",
        mono: false,
        count: 1,
        eventIds: [],
      });
    }
    return;
  }
  if (event.phase === "tool_requested") {
    if (thought) items.splice(items.indexOf(thought), 1);
    const item: FeedItem = {
      key: `step-${event.step_id}`,
      kind: "tool",
      at,
      title: `${who} called ${event.tool}`,
      body: summary ? `${event.tool}(${summary})` : event.tool,
      mono: true,
      count: 1,
      eventIds: [],
      ...(thought ? { note: thought.body } : {}),
    };
    openCalls.set(event.agent, item);
    items.push(item);
  } else if (event.phase === "tool_returned") {
    const call = openCalls.get(event.agent);
    if (call) {
      call.body += summary ? ` → ${summary}` : "";
      openCalls.delete(event.agent);
    }
  } else if (summary && !/^calls? /.test(summary) && summary !== event.tool) {
    const item: FeedItem = {
      key: `step-${event.step_id}`,
      kind: "agent",
      at,
      title: event.agent !== "runbook" ? `${who} formed a hypothesis`
        : event.tool === RUNBOOK_NO_MATCH ? `${who} found no matching rule` : `${who} matched a rule`,
      body: summary,
      mono: false,
      count: 1,
      eventIds: [],
    };
    items.push(item);
    // An AI agent's words may introduce its next tool call (the runbook's rule steps never do).
    if (event.tool === "model") thoughts.set(event.agent, item);
  }
}

const LOOP_PHASES = new Set(["started", "model_requested", "stopped"]);

/** A team handoff as one line: who it went to, or that it ended there. Older runs recorded
 *  no target (the summary is just the phase), so they show nothing. */
function handoffLine(phase: string, who: string, target: string): string | null {
  if (phase === "handoff") {
    if (target === "none") return `${who} hasn't found the cause yet`;
    return AGENT_NAMES[target] ? `${who} handed off to ${agentName(target)}` : null;
  }
  // The Remediator's result: a proposal already shows as its own tool call.
  return target === "escalated" || target === "inconclusive"
    ? `${who} found no fix to propose`
    : null;
}
const MODEL_ERRORS: Record<string, string> = {
  incomplete: "The reply was cut off before it finished.",
  deadline: "No reply came in time.",
  provider: "OpenAI returned an error.",
  refused: "The model refused to answer.",
  invalid_output: "The reply didn't match the expected format.",
  configuration: "The model isn't configured correctly.",
};

export function filterFeed(items: readonly FeedItem[], tab: FeedKind | "all"): FeedItem[] {
  return items.filter((item) => (tab === "all" ? item.kind !== "log" : item.kind === tab));
}

/** "mm:ss" since the run started; negative offsets clamp to 00:00. */
export function clock(at: number, startedAt: number): string {
  const seconds = Math.max(0, Math.floor((at - startedAt) / 1000));
  return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

// ---------------------------------------------------------------- pacing

// Live feed events enter one at a time so a burst reads as a sequence. The feed never falls
// more than MAX_BACKLOG steps (about 2 s) behind the stream. Replayed history and metrics are
// never delayed: the service panel is the real-time truth.
export const STAGGER_MS = 250;
export const MAX_BACKLOG = 8;

/** How many queued events to release on a tick: one, or more to keep the backlog capped. */
export function releaseCount(queued: number): number {
  if (queued === 0) return 0;
  return Math.max(1, queued - MAX_BACKLOG);
}

// ---------------------------------------------------------------- agents row

// The runbook's closing step when none of its rules applied (control-plane runbook.NO_MATCH).
export const RUNBOOK_NO_MATCH = "no_match";

export type AgentStatus = "Idle" | "Working" | "Waiting on You" | "Done";
export type AgentBar = { agent: string; name: string; status: AgentStatus };

const TEAM = ["first_responder", "investigator", "remediator"];

/**
 * One bar per team role, or a single bar for the single agent or runbook bot. The agent with
 * the latest step is working (or waiting on you, while its proposed fix is pending); agents
 * that worked before are done. When the run ends, all are idle, except the runbook bot: it has
 * nothing left to do once its fix has executed or it found no rule, so from then on it reads Done.
 */
export function agentBars(
  responder: Responder,
  steps: readonly AgentStepEvent[],
  pendingApproval: boolean,
  ended: boolean,
): AgentBar[] {
  const roster = responder === "multi" ? TEAM : [responder === "single" ? "single_agent" : "runbook"];
  const latest = steps.at(-1)?.agent ?? null;
  const seen = new Set(steps.map((step) => step.agent));
  // The runbook is finished once its fix executes, or once it has found no rule to apply.
  const runbookFinished = steps.some((step) => step.agent === "runbook" && (
    (step.phase === "tool_returned" && step.tool === "propose_fix" && step.summary === "executed") ||
    step.tool === RUNBOOK_NO_MATCH));
  return roster.map((agent) => {
    if (agent === "runbook" && runbookFinished) return { agent, name: agentName(agent), status: "Done" };
    // Once the run is resolved or stopped, every agent is idle again.
    let status: AgentStatus = "Idle";
    if (ended) return { agent, name: agentName(agent), status };
    if (seen.has(agent)) status = "Done";
    if (agent === latest) status = pendingApproval ? "Waiting on You" : "Working";
    if (pendingApproval && responder !== "multi") status = "Waiting on You";
    return { agent, name: agentName(agent), status };
  });
}
