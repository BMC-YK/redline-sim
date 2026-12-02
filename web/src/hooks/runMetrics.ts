import type { Metric } from "../api/sse";

export type HealthMetrics = Partial<Record<Metric, ReadonlyMap<string, number>>>;

export function recordMetric(
  metrics: HealthMetrics,
  metric: Metric,
  service: string,
  value: number,
): HealthMetrics {
  const readings = new Map(metrics[metric]);
  readings.set(service, value);
  return { ...metrics, [metric]: readings };
}
