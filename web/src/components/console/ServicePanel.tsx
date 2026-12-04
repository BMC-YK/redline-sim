import type { CSSProperties } from "react";
import type { Metric } from "../../api/sse";
import {
  HEALTH_METRICS,
  SERVICES,
  capitalize,
  formatMetric,
  healthLabel,
  healthTone,
  serviceRatio,
  sparkPath,
  thresholdRatio,
  type Responder,
  type Thresholds,
} from "../../console/consoleModel";
import type { MetricHistory } from "../../hooks/useRunEvents";
import type { HealthMetrics } from "../../hooks/runMetrics";
import { formatDuration } from "../budgetMath";

const METRIC_HEADINGS: Record<(typeof HEALTH_METRICS)[number], string> = {
  checkout_p95_latency_ms: "LATENCY",
  checkout_error_rate: "ERRORS",
  memory_mb: "MEMORY",
};

/** Each point is the service's worst threshold ratio, aligned from the newest reading. */
function ratioSeries(history: Partial<Record<Metric, number[]>> | undefined, thresholds: Thresholds) {
  const series = HEALTH_METRICS.map((metric) =>
    (history?.[metric] ?? []).map((value) => thresholdRatio(value, thresholds[metric]) ?? 0),
  );
  const length = Math.max(0, ...series.map((points) => points.length));
  return Array.from({ length }, (_, index) =>
    Math.max(0, ...series.map((points) => points[points.length - length + index] ?? 0)),
  );
}

type Props = {
  latest: HealthMetrics;
  history: MetricHistory;
  thresholds: Thresholds;
  stale: boolean;
  responder: Responder | undefined;
  toolCalls: { used: number | null | undefined; cap: number | null | undefined };
  cost: number | null | undefined;
  detection: number | null | undefined;
  mitigation: number | null | undefined;
};

export default function ServicePanel({
  latest, history, thresholds, stale, responder, toolCalls, cost, detection, mitigation,
}: Props) {
  const showUsage = responder !== undefined && responder !== "runbook";
  const callPercent = toolCalls.used != null && toolCalls.cap
    ? Math.min(100, (toolCalls.used / toolCalls.cap) * 100)
    : 0;
  return (
    <aside className="service-panel" aria-labelledby="service-health-heading">
      <h2 className="panel-label" id="service-health-heading">
        SERVICE HEALTH <span>{stale ? "LAST KNOWN" : `${SERVICES.length} SERVICES`}</span>
      </h2>
      <div className="service-list">
        {SERVICES.map((service) => {
          const readings = Object.fromEntries(
            HEALTH_METRICS.map((metric) => [metric, latest[metric]?.get(service)]),
          ) as Partial<Record<Metric, number>>;
          const ratio = serviceRatio(readings, thresholds);
          const label = healthLabel(ratio);
          const style = { "--tone": healthTone(ratio) } as CSSProperties;
          return (
            <section className="service" key={service} style={style} aria-label={`${service}: ${label}`}>
              <div className="service-title">
                <span className="health-dot" aria-hidden="true" />
                <b>{capitalize(service)}</b>
                <em>{label}</em>
              </div>
              <dl className="metrics">
                {HEALTH_METRICS.map((metric) => (
                  <div key={metric}>
                    <dt>{METRIC_HEADINGS[metric]}</dt>
                    <dd className="mono">{formatMetric(metric, readings[metric])}</dd>
                  </div>
                ))}
              </dl>
              <div className="spark" aria-hidden="true">
                <svg viewBox="0 0 220 32" preserveAspectRatio="none">
                  <path d={sparkPath(ratioSeries(history[service], thresholds))} />
                </svg>
              </div>
            </section>
          );
        })}
      </div>
      <section className="run-budget" aria-labelledby="response-metrics-heading">
        <h3 id="response-metrics-heading">RESPONSE METRICS</h3>
        <div className="incident-timers">
          <span><small>TIME TO DETECT</small><b className="mono">{formatDuration(detection)}</b></span>
          <span><small>TIME TO MITIGATE</small><b className="mono">{formatDuration(mitigation)}</b></span>
        </div>
        {showUsage && (
          <>
            <div className="budget-meter">
              <span>
                <b>Tool Calls</b>
                <em className="mono">
                  {toolCalls.used ?? "—"}{toolCalls.cap ? ` / ${toolCalls.cap}` : ""}
                </em>
              </span>
              <div
                role="progressbar"
                aria-label="Tool calls used"
                aria-valuemin={0}
                aria-valuemax={toolCalls.cap ?? undefined}
                aria-valuenow={toolCalls.used ?? undefined}
              >
                <i style={{ width: `${callPercent}%` }} />
              </div>
            </div>
            <div className="budget-meter">
              <span>
                <b>LLM Cost</b>
                <em className="mono">{cost != null ? `$${cost.toFixed(3)}` : "—"}</em>
              </span>
            </div>
          </>
        )}
      </section>
    </aside>
  );
}
