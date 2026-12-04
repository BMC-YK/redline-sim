import assert from "node:assert/strict";
import { test } from "node:test";
import { letterGrade } from "../src/debrief/grades.ts";
import { RATIO_CAP, buildTimeline, peaks, readingAt } from "../src/debrief/timelineModel.ts";

const thresholds = { checkout_error_rate: 0.05, checkout_p95_latency_ms: 1000, memory_mb: 200 };
const at = (second) => new Date(Date.UTC(2026, 0, 1, 0, 0, second)).toISOString();
const metric = (service, name, value, second) =>
  ({ type: "telemetry", id: second, service, recorded_at: at(second), data: { kind: "metric", name, value } });

test("scores map to letter grades on a fixed scale", () => {
  assert.deepEqual(
    [100, 93, 92.6, 90, 89, 85, 80, 79, 75, 70, 65, 59, 0].map((score) => letterGrade(score)?.letter),
    ["A", "A", "A", "A−", "B+", "B", "B−", "C+", "C", "C−", "D", "F", "F"],
  );
  assert.equal(letterGrade(91)?.caption, "Excellent Command");
  assert.equal(letterGrade(84)?.caption, "Solid Judgment");
  assert.equal(letterGrade(33.3)?.caption, "Unsafe Calls");
  assert.equal(letterGrade(null), null);
});

test("the timeline plots each service's worst reading per send, for any scenario", () => {
  const events = [
    metric("orders", "checkout_error_rate", 0.01, 1),
    metric("orders", "memory_mb", 100, 1), // send 1: memory is worst, 0.5
    metric("inventory", "checkout_p95_latency_ms", 1500, 2),
    metric("inventory", "memory_mb", 90, 2), // send 2: latency is worst, 1.5
    { type: "alert", service: "inventory", telemetry_id: 2, metric: "checkout_p95_latency_ms", value: 1500, threshold: 1000, recorded_at: at(2), message: null },
    { type: "alert", service: "orders", telemetry_id: 3, metric: "checkout_error_rate", value: 0.2, threshold: 0.05, recorded_at: at(3), message: null },
    { type: "gate", action_id: 7, stage: "proposed", command: "enable_orders_timeout_fallback", risk: "high", reasoning: null, reason: null, recorded_at: at(4) },
    { type: "gate", action_id: 7, stage: "deny", command: "enable_orders_timeout_fallback", risk: "high", reasoning: null, reason: "No", recorded_at: at(5) },
    { type: "agent-step", step_id: 1, agent: "runbook", phase: "tool_returned", tool: "propose_fix", summary: "executed", recorded_at: at(6) },
  ];
  const timeline = buildTimeline(events, thresholds);
  assert.deepEqual(timeline.series.orders.map((point) => point.ratio), [0.5]);
  assert.deepEqual(timeline.series.inventory.map((point) => point.ratio), [1.5]);
  assert.deepEqual(timeline.series.storefront, []);
  // Only the first alert is marked; proposals aren't, decisions and executed fixes are.
  assert.deepEqual(timeline.markers.map(({ short, label }) => [short, label]), [
    ["Alert", "First Alert on Inventory"],
    ["Denied", "You Denied: Enable Orders Timeout Fallback"],
    ["Fix Applied", "Fix Applied"],
  ]);
  assert.deepEqual(peaks(timeline).map(({ service, peak }) => [service, peak?.ratio ?? null]),
    [["storefront", null], ["orders", 0.5], ["inventory", 1.5]]);
  assert.equal(readingAt(timeline.series.inventory, Date.parse(at(9)))?.ratio, 1.5);
  assert.equal(readingAt(timeline.series.inventory, Date.parse(at(1))), null);
  assert.equal(RATIO_CAP, 2);
});

test("a Debrief offers a way back only when the opening page asked for one", async () => {
  const { FROM_RUN_HISTORY, debriefEntry } = await import("../src/navigation.ts");
  assert.deepEqual(debriefEntry(FROM_RUN_HISTORY), { returnTo: { path: "/runs", label: "Run History" } });
  assert.deepEqual(debriefEntry(null), {}); // opened from the Live Console or a pasted link
  assert.deepEqual(debriefEntry({ returnTo: { path: "/benchmarks/3", label: "Benchmark" }, showNewDrill: false }),
    { returnTo: { path: "/benchmarks/3", label: "Benchmark" }, showNewDrill: false });
  assert.deepEqual(debriefEntry({ returnTo: { path: "//evil.example", label: "X" } }), {});
  assert.deepEqual(debriefEntry({ returnTo: { path: "https://evil.example", label: "X" } }), {});
});
