import createClient from "openapi-fetch";
import { apiBaseUrl } from "./client";
import type { Responder } from "./launcher";

export type BenchmarkRequest = {
  spec_ids: number[];
  responders: Responder[];
  repeats: number;
};

export type BenchmarkRun = {
  run_id: number;
  spec_id: number;
  responder: Responder;
  seed: number;
  status: string;
  recovered: boolean | null;
  responder_score: number | null;
  time_to_detect_s: number | null;
  time_to_mitigate_s: number | null;
  cost_usd: string | null;
};

export type Benchmark = BenchmarkRequest & {
  id: number;
  status: "pending" | "running" | "completed" | "failed";
  runs: BenchmarkRun[];
};

export function activeBenchmark(benchmark: Benchmark): boolean {
  return benchmark.status === "pending" || benchmark.status === "running";
}

// RL-56's benchmark routes are still pending. Keep their contract here until
// the main OpenAPI types can be regenerated with those routes included.
type BenchmarkPaths = {
  "/benchmarks": {
    get: { responses: { 200: { content: { "application/json": Benchmark[] } } } };
    post: {
      requestBody: { content: { "application/json": BenchmarkRequest } };
      responses: { 201: { content: { "application/json": Benchmark } } };
    };
  };
};

const benchmarkApi = createClient<BenchmarkPaths>({ baseUrl: apiBaseUrl });

export class BenchmarkRequestError extends Error {
  constructor(readonly status: number) {
    super(`Benchmark API returned HTTP ${status}`);
  }
}

function options(token: string, signal: AbortSignal) {
  return {
    headers: { Authorization: `Bearer ${token}` },
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
  } as const;
}

export async function listBenchmarks(token: string, signal: AbortSignal): Promise<Benchmark[]> {
  const { data, response } = await benchmarkApi.GET("/benchmarks", options(token, signal));
  if (!response.ok) throw new BenchmarkRequestError(response.status);
  if (!Array.isArray(data)) throw new Error("Invalid benchmark list");
  return data;
}

export async function startBenchmark(
  body: BenchmarkRequest,
  token: string,
  signal: AbortSignal,
): Promise<Benchmark> {
  const { data, response } = await benchmarkApi.POST("/benchmarks", {
    ...options(token, signal),
    body,
  });
  if (!response.ok) throw new BenchmarkRequestError(response.status);
  if (!data) throw new Error("Missing benchmark result");
  return data;
}
