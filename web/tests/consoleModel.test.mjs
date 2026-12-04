import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_BACKLOG,
  SPARK_SLOTS,
  agentBars,
  buildFeed,
  commandTitle,
  filterFeed,
  healthLabel,
  healthTone,
  releaseCount,
  serviceRatio,
  sparkPath,
} from "../src/console/consoleModel.ts";

const at = (second) => new Date(Date.UTC(2026, 0, 1, 0, 0, second)).toISOString();
const step = (id, agent, phase, tool, summary, second) =>
  ({ type: "agent-step", step_id: id, agent, phase, tool, summary, recorded_at: at(second) });
const log = (id, service, message, second) =>
  ({ type: "telemetry", id, service, recorded_at: at(second), data: { kind: "log", level: "error", message } });

test("health follows the worst metric against its alert threshold", () => {
  const thresholds = { checkout_error_rate: 0.05, checkout_p95_latency_ms: 1000, memory_mb: 200 };
  const ratio = serviceRatio({ checkout_error_rate: 0.01, checkout_p95_latency_ms: 800, memory_mb: 100 }, thresholds);
  assert.equal(ratio, 0.8);
  assert.equal(healthLabel(ratio), "Warning");
  assert.equal(healthLabel(0.5), "Healthy");
  assert.equal(healthLabel(1.2), "Critical");
  assert.equal(healthLabel(null), "No Data");
  // Each label settles on one color: a healthy service at 70% is fully green, not olive.
  assert.deepEqual([0.4, 0.7, 0.75, 0.99, 1, 3].map(healthTone), [0, 0, 0.5, 0.5, 1, 1]);
});

test("a tool call is one item, plain tool choices are hidden, and logs group", () => {
  const feed = buildFeed([
    step(1, "investigator", "model_returned", "model", "calls search_logs", 1),
    step(2, "investigator", "tool_requested", "search_logs", "query='pool' service=orders", 2),
    step(3, "investigator", "tool_returned", "search_logs", "9 events", 3),
    step(4, "investigator", "model_returned", "model", "The pool is exhausted.", 4),
    log(10, "orders", "QueuePool limit reached", 5),
    log(11, "orders", "QueuePool limit reached", 6),
    { type: "gate", action_id: 7, stage: "proposed", command: "revert_orders_db_config", risk: "high",
      reasoning: "Pool exhaustion", reason: null, recorded_at: at(7) },
  ]);
  assert.deepEqual(feed.map((item) => item.kind), ["gate", "log", "agent", "tool"]);
  const [proposal, logs, hypothesis, call] = feed;
  assert.equal(call.body, "search_logs(query='pool' service=orders) → 9 events");
  assert.equal(hypothesis.title, "Investigator formed a hypothesis");
  assert.equal(logs.count, 2);
  assert.deepEqual(logs.eventIds, [10, 11]);
  assert.equal(proposal.title, "Revert Orders DB Config requested approval");
  // Logs only show on their own tab.
  assert.deepEqual(filterFeed(feed, "all").map((item) => item.kind), ["gate", "agent", "tool"]);
  assert.deepEqual(filterFeed(feed, "log").map((item) => item.kind), ["log"]);
});

test("agent bars show who is working and who waits on the trainee", () => {
  const steps = [
    step(1, "first_responder", "model_returned", "model", "x", 1),
    step(2, "investigator", "tool_requested", "search_logs", "x", 2),
  ];
  assert.deepEqual(agentBars("multi", steps, false, false).map((bar) => bar.status), ["Done", "Working", "Idle"]);
  const remediating = [...steps, step(3, "remediator", "tool_requested", "propose_fix", "x", 3)];
  assert.deepEqual(agentBars("multi", remediating, true, false).map((bar) => bar.status), ["Done", "Done", "Waiting on You"]);
  assert.deepEqual(agentBars("runbook", [], false, false), [{ agent: "runbook", name: "Runbook Bot", status: "Idle" }]);
  // The runbook bot is done once its fix executes, and stays done after the run ends.
  const runbook = [
    step(1, "runbook", "tool_requested", "propose_fix", "revert_orders_db_config", 1),
    step(2, "runbook", "tool_returned", "propose_fix", "executed", 2),
  ];
  assert.equal(agentBars("runbook", runbook, false, false)[0].status, "Done");
  assert.equal(agentBars("runbook", runbook, false, true)[0].status, "Done");
  assert.equal(agentBars("runbook", runbook.slice(0, 1), false, false)[0].status, "Working");
  // Resolved or stopped: everyone is idle again.
  assert.deepEqual(agentBars("multi", remediating, true, true).map((bar) => bar.status), ["Idle", "Idle", "Idle"]);
});

test("events from the same moment list the later one first", () => {
  const gate = (stage) => ({ type: "gate", action_id: 1, stage, command: "rollback_deployment", risk: "high",
    reasoning: null, reason: null, recorded_at: at(5) });
  assert.deepEqual(buildFeed([gate("proposed"), gate("auto_approve")]).map((item) => item.key),
    ["gate-1-auto_approve", "gate-1-proposed"]);
});

test("command names read as titles", () => {
  assert.equal(commandTitle("enable_orders_timeout_fallback"), "Enable Orders Timeout Fallback");
});

test("sparklines keep a fixed scale while the history fills", () => {
  // The newest point always sits at the right edge, and a reading's height never changes as
  // more arrive, so the line scrolls instead of stretching.
  const short = sparkPath([0.1, 0.2]);
  const longer = sparkPath([0.1, 0.2, 0.3]);
  assert.ok(short.endsWith("220.0 26.9"));
  assert.ok(longer.endsWith("220.0 24.3"));
  assert.ok(longer.includes(" 26.9 L220.0"));
  assert.equal(sparkPath(Array(SPARK_SLOTS + 10).fill(0)).split("L").length, SPARK_SLOTS);
});

test("a burst is released one event per tick, but never falls far behind", () => {
  assert.equal(releaseCount(0), 0);
  assert.equal(releaseCount(1), 1);
  assert.equal(releaseCount(MAX_BACKLOG), 1);
  // A large burst catches up so at most MAX_BACKLOG events wait after this tick.
  assert.equal(releaseCount(MAX_BACKLOG + 12), 12);
});
