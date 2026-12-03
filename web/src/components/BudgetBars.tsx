import { budgetState, finiteUsage, formatDuration } from "./budgetMath";

type Budget = { label: string; used: number | null; cap: number | null; unit: "seconds" | "calls" | "USD" };

function valueLabel(value: number | null, unit: Budget["unit"]) {
  if (finiteUsage(value) === null) return "Unavailable";
  if (unit === "seconds") return formatDuration(value);
  if (unit === "USD") return `$${value!.toFixed(4)} USD`;
  return `${value!.toLocaleString()} calls`;
}

function BudgetBar({ label, used, cap, unit }: Budget) {
  const { percent, level } = budgetState(used, cap);
  const text = `${valueLabel(used, unit)} / ${finiteUsage(cap) === null ? "cap unavailable" : valueLabel(cap, unit)}`;
  return <div className="budget-item" data-level={level}>
    <div className="budget-label"><h3>{label}</h3><span>{text}</span></div>
    <div className="budget-track" role="progressbar" aria-label={label}
      aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent ?? undefined}
      aria-valuetext={percent === null ? `${text}; progress unavailable` : `${text}; ${Math.round(percent)} percent`}>
      <div className="budget-fill" style={{ width: `${percent ?? 0}%` }} />
    </div>
    <p className="budget-state">{level === "capped" ? "Cap reached" : level === "critical" ? "Near cap" : level === "warning" ? "Approaching cap" : level === "unknown" ? "Progress unavailable" : "Within budget"}</p>
  </div>;
}

export default function BudgetBars({ budgets }: { budgets: Budget[] }) {
  return <section className="budget-panel" aria-labelledby="budgets-heading">
    <h2 id="budgets-heading">Budgets</h2>
    {budgets.map((budget) => <BudgetBar key={budget.label} {...budget} />)}
    <p className="budget-note">Recorded cost is an estimate, not your OpenAI credit balance. Missing caps are not assumed.</p>
  </section>;
}
