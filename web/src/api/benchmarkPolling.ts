import type { Benchmark } from "./benchmarks";

export function activeBenchmark(benchmark: Benchmark): boolean {
  return benchmark.status === "pending" || benchmark.status === "running";
}

export function pollBenchmarkResults({
  load,
  onResults,
  onError,
  isRetryable,
  initiallyActive,
  intervalMs = 2500,
}: {
  load: (signal: AbortSignal) => Promise<Benchmark[]>;
  onResults: (results: Benchmark[]) => void;
  onError: (error: unknown, retrying: boolean) => void;
  isRetryable: (error: unknown) => boolean;
  initiallyActive: boolean;
  intervalMs?: number;
}): () => void {
  const controller = new AbortController();
  let active = initiallyActive;
  let timer: ReturnType<typeof setTimeout> | undefined;

  function schedule() {
    if (!controller.signal.aborted) {
      timer = setTimeout(() => void refresh(), intervalMs);
    }
  }

  async function refresh() {
    let results: Benchmark[];
    try {
      results = await load(controller.signal);
    } catch (error) {
      if (controller.signal.aborted) return;
      const retrying = active && isRetryable(error);
      onError(error, retrying);
      if (retrying) schedule();
      return;
    }

    if (controller.signal.aborted) return;
    active = results.some(activeBenchmark);
    onResults(results);
    if (active) schedule();
  }

  void refresh();
  return () => {
    controller.abort();
    clearTimeout(timer);
  };
}
