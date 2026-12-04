import { apiBaseUrl } from "./client";

const difficulties = ["easy", "medium", "hard"] as const;
type Difficulty = (typeof difficulties)[number];
export type Responder = "single" | "multi" | "runbook";

export type Scenario = {
  id: number;
  title: string;
  difficulty: Difficulty;
};

type StartRun = {
  spec_id: number;
  responder: Responder;
  mode: "training";
  approval_policy: "manual";
  seed: number;
};

export class LauncherRequestError extends Error {
  constructor(readonly status: number) {
    super(`Launcher API returned HTTP ${status}`);
  }
}

function isId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function isDifficulty(value: unknown): value is Difficulty {
  return difficulties.some((difficulty) => difficulty === value);
}

function isScenario(value: unknown): value is Scenario {
  return (
    typeof value === "object" &&
    value !== null &&
    "id" in value &&
    isId(value.id) &&
    "title" in value &&
    typeof value.title === "string" &&
    value.title.trim().length > 0 &&
    "difficulty" in value &&
    isDifficulty(value.difficulty)
  );
}

async function request(path: string, options: RequestInit): Promise<Response> {
  const response = await fetch(`${apiBaseUrl}${path}`, options);
  if (!response.ok) throw new LauncherRequestError(response.status);
  return response;
}

function bearer(token?: string): Record<string, string> {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export async function listScenarios(signal: AbortSignal, token?: string): Promise<Scenario[]> {
  const response = await request("/scenarios", { headers: bearer(token), redirect: "error", signal });
  const data: unknown = await response.json();
  if (!Array.isArray(data) || !data.every(isScenario)) {
    throw new Error("Invalid scenario list");
  }
  return data.map(({ id, title, difficulty }) => ({ id, title, difficulty }));
}

const RESPONDERS: readonly Responder[] = ["single", "multi", "runbook"];

/** The responders this deployment can run. The AI ones need a working OpenAI key. */
export async function listResponders(signal: AbortSignal, token?: string): Promise<Responder[]> {
  const response = await request("/runs/responders", { headers: bearer(token), redirect: "error", signal });
  const data: unknown = await response.json();
  if (!Array.isArray(data)) throw new Error("Invalid responder list");
  return RESPONDERS.filter((value) => data.includes(value));
}

export async function startRun(body: StartRun, signal: AbortSignal, token?: string): Promise<number> {
  const response = await request("/runs", {
    method: "POST",
    redirect: "error",
    headers: { "Content-Type": "application/json", ...bearer(token) },
    body: JSON.stringify(body),
    signal,
  });
  const data: unknown = await response.json();
  if (typeof data !== "object" || data === null || !("id" in data) || !isId(data.id)) {
    throw new Error("Invalid run response");
  }
  return data.id;
}

export async function findActiveRun(signal: AbortSignal, token?: string): Promise<number | null> {
  const response = await request("/runs/active", {
    headers: bearer(token),
    redirect: "error",
    signal,
  });
  const data: unknown = await response.json();
  if (data === null) return null;
  if (typeof data !== "object" || !("id" in data) || !isId(data.id)) {
    throw new Error("Invalid active run response");
  }
  return data.id;
}

export async function resetEnvironment(signal: AbortSignal, token?: string): Promise<void> {
  const response = await request("/environment/reset", {
    method: "POST",
    redirect: "error",
    signal,
    headers: bearer(token),
  });
  if (response.status !== 204) {
    throw new Error("Reset completion not confirmed");
  }
}
