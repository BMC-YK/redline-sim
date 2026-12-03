import { finiteUsage, formatDuration } from "./budgetMath";

type Props = { elapsed: number | null; detection: number | null; mitigation: number | null; running: boolean };

export default function RunTimers({ elapsed, detection, mitigation, running }: Props) {
  return <section className="budget-panel" aria-labelledby="timers-heading">
    <h2 id="timers-heading">Incident timers</h2>
    <p className="budget-note">Elapsed from run start. Detection is the first saved alert; mitigation requires confirmed recovery.</p>
    <div className="incident-timers">
      {([ ["Detection (TTD)", detection], ["Mitigation (TTM)", mitigation] ] as const).map(([label, final]) => {
        const complete = finiteUsage(final) !== null;
        const waiting = label === "Mitigation (TTM)" && finiteUsage(detection) === null && running;
        const value = complete ? final : waiting ? null : elapsed;
        const state = complete ? "Complete" : waiting ? "Awaiting detection" : value === null ? "Pending start" : running ? "In progress" : "Ended without confirmation";
        return <div key={label}>
          <h3>{label}</h3>
          <p className="timer-value" role="timer" aria-label={`${label}: ${formatDuration(value)}, ${state}`}>{formatDuration(value)}</p>
          <p>{state}</p>
        </div>;
      })}
    </div>
  </section>;
}
