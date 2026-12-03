import type { Metric } from "../api/sse";
import type { HealthMetrics } from "../hooks/runMetrics";

const tiles: { name: Metric; label: string; format: Intl.NumberFormat }[] = [
  {
    name: "checkout_error_rate",
    label: "Error rate",
    format: new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 2 }),
  },
  {
    name: "checkout_p95_latency_ms",
    label: "p95 latency",
    format: new Intl.NumberFormat(undefined, {
      style: "unit",
      unit: "millisecond",
      maximumFractionDigits: 1,
    }),
  },
  {
    name: "memory_mb",
    label: "Memory usage",
    format: new Intl.NumberFormat(undefined, {
      style: "unit",
      unit: "megabyte",
      maximumFractionDigits: 1,
    }),
  },
  {
    name: "request_count",
    label: "Request count",
    format: new Intl.NumberFormat(undefined),
  },
];

export default function HealthTiles({
  metrics,
  stale,
}: {
  metrics: HealthMetrics;
  stale: boolean;
}) {
  return (
    <section aria-labelledby="checkout-health-heading">
      <h2 id="checkout-health-heading">Checkout health</h2>
      {stale && Object.keys(metrics).length > 0 && (
        <p role="status">Last known readings</p>
      )}
      <div className="health-result">
        {tiles.map(({ name, label, format }) => {
          const readings = metrics[name];
          return (
            <div className="health" key={name}>
              <h3>{label}</h3>
              {readings?.size ? (
                <ul>
                  {Array.from(readings, ([service, value]) => (
                    <li key={service}>
                      {service}: <strong>{format.format(value)}</strong>
                    </li>
                  ))}
                </ul>
              ) : (
                <strong>Waiting for data</strong>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}
