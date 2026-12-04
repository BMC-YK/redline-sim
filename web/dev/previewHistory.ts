// Past runs for preview mode (`npm run dev:preview`), so Run History and the Debrief have
// something to show without the full stack. Runs finished in the preview session are added too.

export type PastRun = {
  id: number;
  scenario: { id: number; title: string };
  difficulty: "easy" | "medium" | "hard";
  responder: "multi" | "single" | "runbook";
  mode: "training" | "benchmark";
  status: "recovered" | "unresolved" | "timed_out" | "stopped";
  ended_at: string;
  responder_score: number | null;
  trainee_score: number | null;
  time_to_mitigate_s: number | null;
};

const DAY = 86_400_000;
const ago = (days: number, hour: number) =>
  new Date(Math.floor(Date.now() / DAY) * DAY - days * DAY + hour * 3_600_000).toISOString();
const spike = { id: 1, title: "Checkout Errors Spike" };
const slow = { id: 2, title: "Everything Is Slow" };
const deploy = { id: 3, title: "After the Afternoon Deploy" };

export const pastRuns: PastRun[] = [
  { id: 907, scenario: spike, difficulty: "medium", responder: "multi", mode: "training", status: "recovered", ended_at: ago(0, 9), responder_score: 86, trainee_score: 75, time_to_mitigate_s: 94 },
  { id: 906, scenario: slow, difficulty: "hard", responder: "runbook", mode: "benchmark", status: "unresolved", ended_at: ago(1, 16), responder_score: 20, trainee_score: null, time_to_mitigate_s: null },
  { id: 905, scenario: deploy, difficulty: "easy", responder: "single", mode: "training", status: "recovered", ended_at: ago(1, 11), responder_score: 92, trainee_score: 100, time_to_mitigate_s: 61 },
  { id: 904, scenario: spike, difficulty: "medium", responder: "runbook", mode: "training", status: "recovered", ended_at: ago(2, 15), responder_score: 88, trainee_score: null, time_to_mitigate_s: 48 },
  { id: 903, scenario: slow, difficulty: "hard", responder: "multi", mode: "training", status: "timed_out", ended_at: ago(3, 10), responder_score: 35, trainee_score: 50, time_to_mitigate_s: null },
  { id: 902, scenario: deploy, difficulty: "easy", responder: "multi", mode: "benchmark", status: "recovered", ended_at: ago(4, 14), responder_score: 79, trainee_score: null, time_to_mitigate_s: 120 },
  { id: 901, scenario: spike, difficulty: "medium", responder: "single", mode: "training", status: "stopped", ended_at: ago(5, 13), responder_score: null, trainee_score: null, time_to_mitigate_s: null },
];

/** GET /runs: newest first, filtered and paged like the control plane; the summary covers all runs. */
export function historyPage(runs: readonly PastRun[], query: URLSearchParams) {
  const spec = query.get("spec_id");
  const responder = query.get("responder");
  const mode = query.get("mode");
  const limit = Number(query.get("limit") ?? 25);
  const offset = Number(query.get("offset") ?? 0);
  const all = [...runs].sort((a, b) => b.ended_at.localeCompare(a.ended_at) || b.id - a.id);
  const matching = all.filter((run) =>
    (!spec || run.scenario.id === Number(spec)) &&
    (!responder || run.responder === responder) &&
    (!mode || run.mode === mode));
  const average = (values: number[]) => values.length ? values.reduce((a, b) => a + b, 0) / values.length : null;
  const scenarios = [...new Map(all.map((run) => [run.scenario.id, run.scenario])).values()]
    .sort((a, b) => a.title.localeCompare(b.title));
  return {
    runs: matching.slice(offset, offset + limit).map(({ time_to_mitigate_s: _, ...run }) => run),
    scenarios,
    has_more: matching.length > offset + limit,
    summary: {
      total: all.length,
      training: all.filter((run) => run.mode === "training").length,
      benchmark: all.filter((run) => run.mode === "benchmark").length,
      recovered: all.filter((run) => run.status === "recovered").length,
      average_trainee_score: average(all.flatMap((run) =>
        run.mode === "training" && run.trainee_score !== null ? [run.trainee_score] : [])),
      average_mitigation_seconds: average(all.flatMap((run) =>
        run.status === "recovered" && run.time_to_mitigate_s !== null ? [run.time_to_mitigate_s] : [])),
    },
  };
}
