// Pure helpers behind the Debrief's Incident Timeline. No React, so tests can run them.
import type { RunEvent } from "../api/sse";
import { SERVICES, addMetric, capitalize, commandTitle, serviceRatio, type Reading, type Thresholds } from "../console/consoleModel.ts"; // .ts: node --test runs this file directly

export type Point = { at: number; ratio: number }; // ms since epoch; 1 = at the alert threshold
export type MarkerKind = "alert" | "decision" | "fix";
// `short` labels the chart; `label` is the full text for the tooltip and the table view.
export type Marker = { at: number; kind: MarkerKind; short: string; label: string };
export type Timeline = {
  series: Record<(typeof SERVICES)[number], Point[]>;
  markers: Marker[];
};

// The chart's top: higher readings are drawn at the top, so one 20× spike (a 100% error rate
// against a 5% threshold) can't flatten every other line into the baseline.
export const RATIO_CAP = 2;

const DECISIONS = {
  approve: ["Approved", "You Approved"],
  deny: ["Denied", "You Denied"],
  timeout: ["Timed Out", "Approval Timed Out"],
  auto_approve: ["Auto-Approved", "Approved Automatically"],
} as const;

/**
 * Each service's health over the run, one point per telemetry send (the same reading the
 * Live Console's sparklines use: the worst metric against its alert threshold), plus markers
 * for the first alert, every decision on a proposed fix, and every fix that executed. Works
 * for any scenario: nothing here knows which service or metric the fault hits.
 */
export function buildTimeline(events: readonly RunEvent[], thresholds: Thresholds): Timeline {
  const series = { storefront: [], orders: [], inventory: [] } as Timeline["series"];
  const pending: Record<string, Reading> = {};
  const markers: Marker[] = [];
  let alerted = false;
  for (const event of events) {
    const at = Date.parse(event.recorded_at);
    if (!Number.isFinite(at)) continue;
    if (event.type === "telemetry" && event.data.kind === "metric") {
      const line = series[event.service as keyof Timeline["series"]];
      if (!line) continue;
      const { pending: next, done } = addMetric(pending[event.service] ?? {}, event.data.name, event.data.value);
      pending[event.service] = next;
      for (const reading of done) line.push({ at, ratio: serviceRatio(reading, thresholds) ?? 0 });
    } else if (event.type === "alert" && !alerted) {
      alerted = true;
      markers.push({ at, kind: "alert", short: "Alert", label: `First Alert on ${capitalize(event.service)}` });
    } else if (event.type === "gate" && event.stage !== "proposed") {
      const [short, verb] = DECISIONS[event.stage];
      markers.push({ at, kind: "decision", short, label: `${verb}: ${commandTitle(event.command)}` });
    } else if (event.type === "agent-step" && event.phase === "tool_returned" &&
      event.tool === "propose_fix" && event.summary === "executed") {
      markers.push({ at, kind: "fix", short: "Fix Applied", label: "Fix Applied" });
    }
  }
  return { series, markers };
}

/** The highest reading per service, for the table view. */
export function peaks(timeline: Timeline): { service: string; peak: Point | null }[] {
  return SERVICES.map((service) => ({
    service,
    peak: timeline.series[service].reduce<Point | null>(
      (best, point) => (best === null || point.ratio > best.ratio ? point : best), null),
  }));
}

/** The reading at or just before a moment, for the hover tooltip. */
export function readingAt(points: readonly Point[], at: number): Point | null {
  let found: Point | null = null;
  for (const point of points) {
    if (point.at > at) break;
    found = point;
  }
  return found;
}
