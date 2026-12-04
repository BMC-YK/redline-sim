// Display names shared by the screens, in Title Case.
import type { components } from "./api/schema";

type Responder = components["schemas"]["Responder"];
type RunMode = components["schemas"]["RunMode"];
type RunStatus = components["schemas"]["RunStatus"];
type Difficulty = components["schemas"]["Difficulty"];

export const RESPONDER_NAMES: Record<Responder, string> = {
  runbook: "Runbook Bot",
  single: "Single Agent",
  multi: "3-Agent Team",
};

export const MODE_NAMES: Record<RunMode, string> = { training: "Training", benchmark: "Benchmark" };

export const OUTCOME_NAMES: Record<RunStatus, string> = {
  running: "Running",
  recovered: "Recovered",
  unresolved: "Unresolved",
  timed_out: "Timed Out",
  stopped: "Stopped",
};

export const DIFFICULTY_NAMES: Record<Difficulty, string> = { easy: "Easy", medium: "Medium", hard: "Hard" };
