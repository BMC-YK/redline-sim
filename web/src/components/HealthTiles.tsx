import type { CheckoutMetrics } from "../hooks/useRunEvents";

type HealthTileProps = {
  label: string;
  value?: string;
  service?: string;
};

function HealthTile({ label, value, service }: HealthTileProps) {
  return (
    <div className="health">
      <h3>{label}</h3>
      <div>
        <strong>{value ?? "Waiting for data"}</strong>
        {service && <div className="health-status">{service}</div>}
      </div>
    </div>
  );
}

const errorRateFormat = new Intl.NumberFormat(undefined, {
  style: "percent",
  maximumFractionDigits: 2,
});

const latencyFormat = new Intl.NumberFormat(undefined, {
  style: "unit",
  unit: "millisecond",
  maximumFractionDigits: 1,
});

export default function HealthTiles({ metrics }: { metrics: CheckoutMetrics }) {
  const errorRate = metrics.checkout_error_rate;
  const latency = metrics.checkout_p95_latency_ms;

  return (
    <section aria-labelledby="checkout-health-heading">
      <h2 id="checkout-health-heading">Checkout health</h2>
      <div className="health-result">
        <HealthTile
          label="Error rate"
          value={errorRate && errorRateFormat.format(errorRate.value)}
          service={errorRate?.service}
        />
        <HealthTile
          label="p95 latency"
          value={latency && latencyFormat.format(latency.value)}
          service={latency?.service}
        />
      </div>
    </section>
  );
}
