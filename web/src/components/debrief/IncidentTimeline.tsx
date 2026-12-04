import { useEffect, useMemo, useState, type MouseEvent } from "react";
import { api } from "../../api/client";
import { readRunEvents, type RunEvent } from "../../api/sse";
import { SERVICES, capitalize, clock, type Thresholds } from "../../console/consoleModel";
import { RATIO_CAP, buildTimeline, peaks, readingAt, type Marker } from "../../debrief/timelineModel";

// Plot geometry, in viewBox units. The right margin holds each line's direct label.
const W = 640;
const H = 230;
const PAD = { left: 40, right: 96, top: 40, bottom: 26 };
const PLOT_W = W - PAD.left - PAD.right;
const PLOT_H = H - PAD.top - PAD.bottom;
const LABEL_GAP = 13; // minimum distance between two direct labels
const percent = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 0 });

/**
 * The run as each service lived it: the worst metric against its alert threshold over time
 * (the Live Console's sparkline reading), with the moments that mattered marked. Read from
 * the run's saved event stream, so it works for every scenario. Not a replay (FR-31): a
 * static chart of what was recorded.
 */
export default function IncidentTimeline({ runId, token, startedAt, endedAt, number }: {
  runId: number; token: string; startedAt: string; endedAt: string; number: string;
}) {
  const [events, setEvents] = useState<RunEvent[]>();
  const [thresholds, setThresholds] = useState<Thresholds>();
  const [failed, setFailed] = useState(false);
  const [hover, setHover] = useState<number | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]);
    const collected: RunEvent[] = [];
    setFailed(false);
    setEvents(undefined);
    void Promise.all([
      api.GET("/runs/{run_id}", {
        params: { path: { run_id: runId } },
        headers: { Authorization: `Bearer ${token}` },
        signal,
      }),
      readRunEvents(String(runId), token, signal, () => {}, (event) => { collected.push(event); }),
    ]).then(([{ data }, outcome]) => {
      if (controller.signal.aborted) return;
      if (!data || outcome !== "ended") {
        setFailed(true);
        return;
      }
      setThresholds(data.alert_thresholds as Thresholds);
      setEvents(collected);
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, [runId, token]);

  const timeline = useMemo(
    () => (events && thresholds ? buildTimeline(events, thresholds) : null),
    [events, thresholds],
  );
  const start = Date.parse(startedAt);
  const end = Math.max(Date.parse(endedAt), ...(timeline
    ? SERVICES.map((service) => timeline.series[service].at(-1)?.at ?? start) : [start]));
  const span = Math.max(1000, end - start);
  const x = (at: number) => PAD.left + ((at - start) / span) * PLOT_W;
  const y = (ratio: number) => PAD.top + (1 - Math.min(ratio, RATIO_CAP) / RATIO_CAP) * PLOT_H;
  const hasData = timeline !== null && SERVICES.some((service) => timeline.series[service].length > 0);

  function onMove(event: MouseEvent<SVGSVGElement>) {
    const box = event.currentTarget.getBoundingClientRect();
    const viewX = ((event.clientX - box.left) / box.width) * W;
    if (viewX < PAD.left || viewX > PAD.left + PLOT_W) return setHover(null);
    setHover(start + ((viewX - PAD.left) / PLOT_W) * span);
  }

  return (
    <section className="launcher-panel debrief-timeline">
      <h2><span className="debrief-section-number" aria-hidden="true">{number}</span>Incident Timeline</h2>
      {failed ? <p role="status">The incident timeline is unavailable.</p>
        : !timeline ? <p role="status">Loading the incident timeline…</p>
        : !hasData ? <p>No service readings were recorded for this run.</p> : (
          <>
            <p className="timeline-subtitle">
              Each service’s worst reading against its alert threshold.
            </p>
            <ul className="timeline-legend" aria-label="Services">
              {SERVICES.map((service) => (
                <li key={service}><span className={`swatch ${service}`} aria-hidden="true" />{capitalize(service)}</li>
              ))}
            </ul>
            <figure className="timeline-chart">
              <svg
                viewBox={`0 0 ${W} ${H}`}
                role="img"
                aria-label={summary(peaks(timeline), timeline.markers, start)}
                onMouseMove={onMove}
                onMouseLeave={() => setHover(null)}
              >
                <Axes start={start} span={span} x={x} y={y} />
                {timeline.markers.map((marker, index) => (
                  <MarkerLine key={`${marker.at}-${index}`} marker={marker} x={x(marker.at)} row={index % 2} />
                ))}
                {SERVICES.map((service) => (
                  <polyline
                    key={service}
                    className={`timeline-line ${service}`}
                    points={timeline.series[service].map((point) => `${x(point.at).toFixed(1)},${y(point.ratio).toFixed(1)}`).join(" ")}
                  />
                ))}
                <DirectLabels
                  labels={SERVICES.flatMap((service) => {
                    const last = timeline.series[service].at(-1);
                    return last ? [{ service, x: x(last.at), y: y(last.ratio) }] : [];
                  })}
                />
                {hover !== null && <line className="timeline-crosshair" x1={x(hover)} x2={x(hover)} y1={PAD.top} y2={PAD.top + PLOT_H} />}
              </svg>
              {hover !== null && (
                <div
                  className="timeline-tooltip"
                  style={{ left: `${(x(hover) / W) * 100}%` }}
                  role="status"
                >
                  <b className="mono">{clock(hover, start)}</b>
                  {SERVICES.map((service) => {
                    const point = readingAt(timeline.series[service], hover);
                    return (
                      <span key={service}>
                        <i className={`swatch ${service}`} aria-hidden="true" />
                        {capitalize(service)} <b>{point ? percent.format(point.ratio) : "—"}</b>
                      </span>
                    );
                  })}
                  {nearbyMarkers(timeline.markers, hover, span).map((marker) => (
                    <span key={`${marker.at}-${marker.label}`} className="timeline-tooltip-event">{marker.label}</span>
                  ))}
                </div>
              )}
            </figure>
            <details className="timeline-table">
              <summary>Show as Table</summary>
              <table>
                <caption>Peak Reading per Service</caption>
                <thead><tr><th scope="col">Service</th><th scope="col">Peak vs Threshold</th><th scope="col">At</th></tr></thead>
                <tbody>
                  {peaks(timeline).map(({ service, peak }) => (
                    <tr key={service}>
                      <th scope="row">{capitalize(service)}</th>
                      <td>{peak ? percent.format(peak.ratio) : "—"}</td>
                      <td className="mono">{peak ? clock(peak.at, start) : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {timeline.markers.length > 0 && (
                <table>
                  <caption>Key Moments</caption>
                  <thead><tr><th scope="col">At</th><th scope="col">Event</th></tr></thead>
                  <tbody>
                    {timeline.markers.map((marker, index) => (
                      <tr key={`${marker.at}-${index}`}>
                        <td className="mono">{clock(marker.at, start)}</td>
                        <td>{marker.label}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </details>
          </>
        )}
    </section>
  );
}

function Axes({ start, span, x, y }: {
  start: number; span: number; x: (at: number) => number; y: (ratio: number) => number;
}) {
  const step = span <= 180_000 ? 30_000 : 60_000;
  const ticks = Array.from({ length: Math.floor(span / step) + 1 }, (_, index) => start + index * step);
  return (
    <g className="timeline-axes">
      <line className="timeline-grid" x1={PAD.left} x2={PAD.left + PLOT_W} y1={y(RATIO_CAP)} y2={y(RATIO_CAP)} />
      <line className="timeline-threshold" x1={PAD.left} x2={PAD.left + PLOT_W} y1={y(1)} y2={y(1)} />
      <line className="timeline-baseline" x1={PAD.left} x2={PAD.left + PLOT_W} y1={y(0)} y2={y(0)} />
      <text x={PAD.left - 6} y={y(RATIO_CAP) + 3} textAnchor="end">{RATIO_CAP}×+</text>
      <text x={PAD.left - 6} y={y(1) + 3} textAnchor="end">1×</text>
      <text x={PAD.left - 6} y={y(0) + 3} textAnchor="end">0</text>
      <text className="timeline-threshold-label" x={PAD.left + 4} y={y(1) - 4}>Alert Threshold</text>
      {ticks.map((tick) => (
        <text key={tick} x={x(tick)} y={H - 8} textAnchor="middle">{clock(tick, start)}</text>
      ))}
    </g>
  );
}

function MarkerLine({ marker, x, row }: { marker: Marker; x: number; row: number }) {
  const labelY = 12 + row * 12; // two label rows, so neighbouring markers don't collide
  return (
    <g className={`timeline-marker ${marker.kind}`}>
      <line x1={x} x2={x} y1={labelY + 3} y2={PAD.top + PLOT_H} />
      <text x={x} y={labelY} textAnchor="middle">{marker.short}</text>
    </g>
  );
}

/** Each line's name at its end, nudged apart so two lines ending close don't overlap. */
function DirectLabels({ labels }: { labels: { service: string; x: number; y: number }[] }) {
  const placed = [...labels].sort((a, b) => a.y - b.y);
  for (let index = 1; index < placed.length; index++) {
    const previous = placed[index - 1]!;
    const current = placed[index]!;
    if (current.y - previous.y < LABEL_GAP) current.y = previous.y + LABEL_GAP;
  }
  return (
    <g className="timeline-labels">
      {placed.map(({ service, x, y }) => (
        <text key={service} x={Math.min(x, PAD.left + PLOT_W) + 6} y={y + 3}>{capitalize(service)}</text>
      ))}
    </g>
  );
}

function nearbyMarkers(markers: readonly Marker[], at: number, span: number): Marker[] {
  return markers.filter((marker) => Math.abs(marker.at - at) <= span / 60);
}

function summary(rows: ReturnType<typeof peaks>, markers: readonly Marker[], start: number): string {
  const highs = rows.map(({ service, peak }) =>
    `${capitalize(service)} peaked at ${peak ? percent.format(peak.ratio) : "no reading"} of its threshold`);
  const moments = markers.map((marker) => `${marker.label} at ${clock(marker.at, start)}`);
  return `Incident timeline. ${highs.join("; ")}.${moments.length ? ` ${moments.join("; ")}.` : ""}`;
}
