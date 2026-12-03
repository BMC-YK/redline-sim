import assert from "node:assert/strict";
import { test } from "node:test";
import { pollBenchmarkResults } from "../src/api/benchmarkPolling.ts";

const running = { id: 1, status: "running", spec_ids: [1], responders: ["single"], repeats: 1, runs: [] };
const completed = { ...running, status: "completed" };

test("an active benchmark recovers when its first poll times out", { timeout: 1000 }, async (t) => {
  const timeout = new Error("timeout");
  const replies = [[running], timeout, [completed]];
  const updates = [];
  const failures = [];
  let ready;
  const done = new Promise((resolve) => { ready = resolve; });

  const stop = pollBenchmarkResults({
    initiallyActive: false,
    intervalMs: 0,
    async load() {
      const reply = replies.shift();
      if (reply instanceof Error) throw reply;
      assert.ok(reply, "polling should end after the benchmark completes");
      return reply;
    },
    isRetryable: (error) => error === timeout,
    onResults(results) {
      updates.push(results);
      if (results[0] === completed) ready();
    },
    onError(error, retrying) {
      failures.push([error, retrying]);
    },
  });
  t.after(stop);

  await done;
  assert.deepEqual(updates, [[running], [completed]]);
  assert.deepEqual(failures, [[timeout, true]]);
});

test("a refresh failure stops when the error is permanent", { timeout: 1000 }, async (t) => {
  const forbidden = new Error("forbidden");
  let firstError;
  const failed = new Promise((resolve) => { firstError = resolve; });
  const stop = pollBenchmarkResults({
    initiallyActive: true,
    intervalMs: 0,
    async load() { throw forbidden; },
    isRetryable: () => false,
    onResults() { assert.fail("there are no new results"); },
    onError(error, retrying) { firstError([error, retrying]); },
  });
  t.after(stop);

  assert.deepEqual(await failed, [forbidden, false]);
});
