import { useEffect, useState } from "react";
import { readRunEvents } from "../api/sse";

type Reading = { time: number; value: number };

export default function IncidentReplay({ runId, token }: { runId: number; token: string }) {
  const [readings, setReadings] = useState<Reading[]>();
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]);
    const samples = new Map<number, number>();
    setFailed(false);
    setReadings(undefined);
    void readRunEvents(String(runId), token, signal, () => {}, (event) => {
      if (event.type !== "telemetry" || event.service !== "storefront" || event.data.kind !== "metric" ||
        event.data.name !== "checkout_error_rate" || typeof event.recorded_at !== "string") return;
      const time = Date.parse(event.recorded_at);
      if (Number.isFinite(time) && (samples.size < 2048 || samples.has(time))) {
        samples.set(time, event.data.value);
      }
    }).then((result) => {
      if (controller.signal.aborted) return;
      if (result !== "ended") setFailed(true);
      else setReadings([...samples].sort(([a], [b]) => a - b).map(([time, value]) => ({ time, value })));
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, [runId, token]);

  const first = readings?.[0];
  const last = readings?.at(-1);
  const elapsed = first && last ? last.time - first.time : 0;
  const peak = Math.max(0.01, ...(readings ?? []).map(({ value }) => value));
  const points = (readings ?? []).map(({ time, value }) => [
    first && elapsed > 0 ? (time - first.time) / elapsed * 600 : 300,
    120 - Math.max(0, value) / peak * 110,
  ].join(",")).join(" ");

  return (
    <section className="launcher-panel">
      <h2><span className="debrief-section-number" aria-hidden="true">04</span>Incident replay</h2>
      {failed ? <p role="status">Incident replay is unavailable.</p> : !readings ? (
        <p role="status">Loading incident replay…</p>
      ) : !first ? <p>No checkout error-rate samples were recorded.</p> : (
        <figure className="debrief-chart">
          <figcaption><span>Checkout error rate</span><span>{Math.round(elapsed / 1000)} s recorded</span></figcaption>
          <svg viewBox="0 0 600 130" role="img"
            aria-label={`Checkout error rate over time. Peak: ${new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 2 }).format(Math.max(...readings.map(({ value }) => value)))}.`}>
            {[20, 54, 88, 122].map((y) => <line key={y} x1="0" x2="600" y1={y} y2={y} className="debrief-chart-grid" />)}
            {readings.length > 1
              ? <polyline points={points} className="debrief-chart-line" />
              : <circle cx="300" cy={120 - Math.max(0, first.value) / peak * 110} r="3" fill="var(--red)" />}
          </svg>
        </figure>
      )}
    </section>
  );
}
