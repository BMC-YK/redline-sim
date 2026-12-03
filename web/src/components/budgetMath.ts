export function finiteUsage(value: number | null | undefined): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

export function formatDuration(seconds: number | null | undefined): string {
  const value = finiteUsage(seconds);
  if (value === null) return "—";
  const total = Math.floor(value);
  return `${Math.floor(total / 60).toString().padStart(2, "0")}:${(total % 60).toString().padStart(2, "0")}`;
}

export function budgetState(used: number | null | undefined, cap: number | null | undefined) {
  const amount = finiteUsage(used);
  const maximum = finiteUsage(cap);
  if (amount === null || maximum === null) return { percent: null, level: "unknown" } as const;
  const percent = maximum === 0 ? 100 : Math.min(100, Math.max(0, amount / maximum * 100));
  return { percent, level: percent >= 100 ? "capped" : percent >= 90 ? "critical" : percent >= 75 ? "warning" : "normal" } as const;
}

export function elapsedSeconds(start: string | null | undefined, end: string | null | undefined, now: number) {
  const from = start ? Date.parse(start) : NaN;
  const to = end ? Date.parse(end) : now;
  return Number.isFinite(from) && Number.isFinite(to) ? Math.max(0, (to - from) / 1000) : null;
}
