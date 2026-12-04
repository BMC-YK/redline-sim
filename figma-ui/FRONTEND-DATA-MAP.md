# Frontend data map: Figma design vs backend

Written 2026-12-03. Maps every data element in the Figma export (`docs/Redline Figma UI.zip`,
`src/App.tsx`) to the endpoint and field that supplies it. The endpoint numbers (#1–14) come
from `docs/API REST & Screen UI Diagram.pdf`. The backend was checked against `bug/agent-polish`.

**Legend**

- ✅ **Available**: the endpoint and field exist.
- 🟡 **Derivable**: computed in the browser from data that exists, or a small change to an
  existing response.
- ❌ **Missing**: needs new backend work.
- ✂️ **Drop/adjust**: mock-only content. Remove it, or swap in our real values.

**Mock content to replace everywhere.** (`restart_redis` *is* a real remediation action, for F5.) The Figma screens use made-up details that don't exist
in our target app: `query_logs` and `query_metrics`, and
"8:00" or "7 / 15" budgets. Our services are **storefront, orders and inventory**. Our tools are
`search_logs`, `read_metrics` and `list_deploys`. The run limit is **5:00**, and tool-call caps are
**10** (single agent and runbook) or **26** (team).

---

## 1. Sign-In

| Element                                     | Source                                                                                                            | Status                                                              |
| ------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------- |
| Continue with Google                        | Firebase Auth. **PR #51 (RL-72, Maryam)** wires it up in the frontend and verifies the token in the backend | 🟡 when #51 merges                                                  |
| Hero visual (waveform, command card, timer) | Decorative                                                                                                        | ✂️ static is fine. Swap `restart_redis` for one of our commands |

## 2. Launcher (PDF #1–3, #14)

| Element                                | Source                                                                                    | Status                                                                                                |
| -------------------------------------- | ----------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Saved scenarios: title, difficulty     | #1 `GET /scenarios` → `id, title, difficulty`                                        | ✅                                                                                                    |
| "View all 12"                          | Length of the #1 list                                                                     | 🟡                                                                                                    |
| Scenario description                   | `ScenarioSpec.alert_text` (what the trainee sees at the start). Not in the response yet | 🟡 add to `ScenarioSummary`                                                                         |
| "1 decoy" count                        | `len(spec.decoys)`                                                                      | ✂️ **Decided: dropped** (blind investigation)                                                 |
| "5–8 min" estimate                    | Nothing. Every run is capped at 5 min                                                     | ✂️ drop, or show "≤ 5 min"                                                                         |
| Generate a new scenario                | #2 `POST /scenarios/generate` takes `difficulty` only                                 | 🟡 the design's "services, failure class" options don't exist. Make it a difficulty picker            |
| Responder mode (team, single, runbook) | #3 `POST /runs` `responder` = `multi \| single \| runbook`                            | ✅                                                                                                    |
| Environment "Docker Compose"           | Nothing                                                                                   | ✂️ static text describing our environment                                                           |
| Time budget                            | FR-09: 5 min. No config endpoint exposes it                                               | 🟡 hard-code 5:00, or add it to a response                                                            |
| Start drill                            | #3 `POST /runs` with `spec_id, responder, seed, mode, approval_policy` → `id`      | ✅ seed, mode and approval policy have no controls in the design. Default to training + manual        |
| Reset environment (#14)                | `POST /environment/reset`                                                               | ✅ **missing from the Figma design.** The PDF puts it on the Launcher (the "Crash/Reset" arrow) |
| App locked while a run is active       | `GET /runs/active`                                                                      | ✅ not in the PDF table, but it exists. Use it to redirect to the Live Console                        |

## 3. Live Console (PDF #5–9)

| Element                                                     | Source                                                                                                                                             | Status                                                                                  |
| ----------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| Run id ("INC-2847")                                         | Route param                                                                                                                                        | ✅                                                                                      |
| Scenario title                                              | #5 `GET /runs/{id}` → `id, status, phase, deadline` only                                                                                      | ❌ add the scenario title to #5                                                         |
| Elapsed "03:42 / 5:00"                                      | `GET /runs/{id}/progress` → `server_time, started_at, time_cap_seconds`                                                                       | ✅ the existing E6 `RunTimers` logic uses it                                          |
| Stop run                                                    | #6 `POST /runs/{id}/stop`                                                                                                                        | ✅                                                                                      |
| Service health: latency, errors, memory per service         | #7 SSE `telemetry` events (`checkout_p95_latency_ms`, `checkout_error_rate`, `memory_mb` per service)                                      | 🟡 the latest value per service, computed in the browser. Memory is **MB, not %** |
| Health label (Healthy, Warning, Critical)                   | Nothing. Alerts carry `threshold`                                                                                                                | 🟡 derive from the latest alert vs. threshold, or drop the three-level label            |
| Sparklines                                                  | SSE telemetry history kept in the browser                                                                                                          | 🟡                                                                                      |
| Run budget: tool calls, LLM cost                            | `GET /runs/{id}/progress` → `tool_calls_used/cap, cost_usd/cost_cap_usd`                                                                      | ✅                                                                                      |
| Feed: **alerts**                                      | #7 SSE `alert` events                                                                                                                            | ✅                                                                                      |
| Feed: **tool calls, agent hypotheses**                | Agent steps are stored (`AgentStep`), but **no endpoint or SSE event exposes them**. The PDF says #7 should include "steps taken by agent" | ❌ add agent-step events to SSE (or a polled endpoint)                                  |
| Feed: **gate** events (approval requested, decided)   | Pending list via `GET /actions?run_id=` (polled). The PDF says #7 should include "actions or decisions"                                          | 🟡 polling works. SSE events would match the PDF                                        |
| Agent statuses (Done, Idle, Waiting on you)                 | Would come from agent steps plus pending actions                                                                                                   | ❌ depends on the agent-step events                                                     |
| Approval card: command, risk, reasoning, deadline countdown | `GET /actions?run_id=` → `command, risk, reasoning, deadline, cited_event_ids`                                                                | ✅                                                                                      |
| Supporting evidence                                         | `GET /actions/runs/{run_id}/events/{event_id}` for each cited id                                                                                 | ✅                                                                                      |
| Approve, Deny + "reason if you deny"                        | #8 `POST /actions/{id}/decision` with `verdict, reason`                                                                                        | ✅                                                                                      |
| "No decision in 20 s counts as deny"                        | Gate (RL-29)                                                                                                                                       | ✅                                                                                      |
| **Your diagnosis**                                    | #9 `POST /runs/{id}/diagnosis`                                                                                                                   | ❌ **not implemented** (FR-29). No endpoint, and no column to store or grade it   |

## 4. Debrief (PDF #10–11)

| Element                                                                      | Source                                                                                      | Status                                                                                                         |
| ---------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| Date                                                                         | #10 `report.ended_at`                                                                     | ✅                                                                                                             |
| Scenario title, difficulty                                                   | Not in #10                                                                                  | ❌ add them to the report                                                                                      |
| Responder, mode                                                              | `report.responder, mode`                                                                  | ✅                                                                                                             |
| **Your score**                                                         | Stored in `Score.trainee_score` (FR-28), **but not returned** by #10                | 🟡 add it to `report.metrics`                                                                                |
| Responder score                                                              | `report.metrics.responder_score`                                                          | ✅                                                                                                             |
| Outcome (Recovered, …)                                                      | `report.status`                                                                           | ✅                                                                                                             |
| Letter grade "A− · Excellent command", one-line score captions             | Nothing                                                                                     | ✂️ drop, or define a score → grade rule (a frontend-only decision)                                          |
| Time to recover                                                              | `report.metrics.time_to_mitigate_s`                                                       | ✅                                                                                                             |
| "0:42 faster than median"                                                    | Nothing                                                                                     | ✂️ drop                                                                                                      |
| Answer key: true cause, correct fix                                          | `report.answer_key.true_cause, correct_fix`                                               | ✅                                                                                                             |
| Cause chain ("Pool shrunk → … → Checkout errors")                         | Nothing structured                                                                          | ✂️ drop, or author it per curated spec (an answer-key change)                                                |
| **Your diagnosis** + correctness                                       | Needs #9                                                                                    | ❌                                                                                                             |
| Agents' diagnosis + correctness                                              | `report.diagnosis`, `metrics.r_diagnosis_correct`                                       | ✅ the "Plausible, but wrong" wording is ✂️. We only have correct, incorrect or none                         |
| Decision review: proposal, your call, grade, why                             | `report.trainee_decisions` → `command, verdict, correct, grade_reason, trainee_reason` | ✅                                                                                                             |
| Decision review: time, "took"                                                | `Decision.shown_at, decided_at` exist but aren't returned                                 | 🟡 add them to `trainee_decisions`                                                                           |
| Incident replay chart                                                        | Saved telemetry. #7 SSE replays a finished run's saved events and then sends `run-ended`  | 🟡 reuse the SSE replay. The PDF only has Live Console streaming, so a plain telemetry read is the alternative |
| Chart event markers (alert, your denial, fix applied)                        | Alerts from the replay, plus decision times (see above)                                     | 🟡                                                                                                             |
| Why the decoy looked real                                                    | `report.answer_key.decoy_explanations`                                                    | ✅                                                                                                             |
| Responder metrics: TTD, TTM, decoys followed, wasted fixes, tool calls, cost | `report.metrics.*`                                                                        | ✅ the tool-call **cap** isn't in the report. Take it from `/progress`                                 |
| Postmortem: read, edit and save, with citations                              | #11 `GET`/`PUT /runs/{id}/postmortem` → `markdown, citations[]`                      | ✅                                                                                                             |

## 5. Run History (PDF #4)

| Element                                                      | Source                                                                        | Status                                                   |
| ------------------------------------------------------------ | ----------------------------------------------------------------------------- | -------------------------------------------------------- |
| Rows: date, scenario, responder, mode, outcome               | #4 `GET /runs` → `ended_at, scenario{id,title}, responder, mode, status` | ✅                                                       |
| Level (difficulty)                                           | Not in #4                                                                     | 🟡 add `difficulty` to `scenario`                    |
| Agents score, your score                                     | Not in #4                                                                     | 🟡 add `responder_score, trainee_score` to each row    |
| Filters: mode, scenario, responder                           | #4 query `mode, spec_id, responder`. `scenarios[]` fills the dropdown     | ✅                                                       |
| Tab counts (All 24, Training 18, Benchmark 6)                | Nothing                                                                       | 🟡 add counts, or drop the numbers                       |
| Summary cards: runs, recovered %, avg trainee score, avg TTM | Nothing (#4 is paged, so the browser can't compute them reliably)             | ❌ needs a summary endpoint or fields, or drop the cards |
| Open → Debrief                                              | Route                                                                         | ✅                                                       |

## 6. Benchmark (PDF #12–13)

| Element                                                      | Source                                                                                             | Status                                                                      |
| ------------------------------------------------------------ | -------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| Setup: pick scenarios, responders, repeats                   | #12 `POST /benchmarks` with `spec_ids, responders, repeats`                                    | ✅                                                                          |
| "Scenario suite" dropdown                                    | No suites, only specs                                                                              | ✂️ use a multi-select of specs, or add named suites (new feature)         |
| Total runs                                                   | specs × responders × repeats                                                                     | 🟡                                                                          |
| "Est. 3h 54m"                                                | Nothing                                                                                            | 🟡 rough estimate at ≤ 5 min per run, or drop                              |
| Stop benchmark                                               | No endpoint                                                                                        | ❌ or drop the button                                                       |
| Batch progress (14 of 36, %)                                 | #13 is **`GET /benchmarks/{id}` in the PDF, but only `GET /benchmarks` (a list) exists** | 🟡 compute from `runs[].status`. Add `/{id}` or pick from the list      |
| Per-run: recovered, responder score, TTD, TTM, cost          | `benchmark.runs[]`                                                                               | ✅                                                                          |
| Comparison: diagnosis right %, decoys followed, wasted fixes | Not in `runs[]` (they're in each run's score)                                                    | 🟡 add `r_diagnosis_correct, decoys_followed, wasted_fixes` to `runs[]` |
| Top responder, fastest recovery                              | Aggregated from `runs[]`                                                                         | 🟡                                                                          |
| "Safest decisions"                                           | Nothing. Benchmarks auto-approve, so there are no trainee decisions                                | ✂️ drop                                                                   |
| Recovered runs by fault (F1–F5)                             | `runs[]` has `spec_id`, not the fault type                                                     | 🟡 add a fault id to the spec or run summary                                |
| Runs in this batch: scenario, responder, outcome → Debrief  | `runs[]` → `spec_id, responder, status`                                                       | 🟡 scenario title comes from the #1 list                                    |

---

## Backend work this implies

**Needed by the first screen that uses it:**

1. **Runtime wiring** (`handoff/COMEBACK-runtime-wiring.md`): no run starts on the deployed
   stack until it's done. Blocks Live Console onward.
2. **Agent-step and gate events on SSE (#7)**: the Live Console feed and agent statuses depend on them.
3. **`POST /runs/{id}/diagnosis` (#9)**: endpoint, storage, grading, and the debrief field (FR-29, Should).
4. **Report additions (#10)**: scenario title and difficulty, `trainee_score`, and decision `shown_at`/`decided_at`.
5. **`GET /runs/{id}` additions (#5)**: scenario title.

**Small additions:**

- `alert_text` in `GET /scenarios`.
- Difficulty and both scores in `GET /runs` rows.
- `GET /benchmarks/{id}`, and diagnosis, decoy and wasted-fix metrics in `runs[]`.

**Decisions for you:** ~~decoy count on the Launcher~~ (dropped). Letter grades? Run History summary
cards? Benchmark suites and a stop button?

## Where the PDF and the code disagree

- PDF #13 `GET /benchmarks/{id}`: the code only has `GET /benchmarks`. ---> SHOULD BE THE FORMER
- PDF #7 says SSE carries incident status, agent steps and actions/decisions: the code streams only
  `telemetry` and `alert` (plus `run-ended`).
- PDF #9 `POST /runs/{id}/diagnosis`: not implemented.
- The code has endpoints the PDF doesn't list: `GET /runs/active`, `GET /runs/{id}/progress`,
  `GET /actions?run_id=`, `GET /actions/runs/{id}/events/{event_id}`.
- The Figma Launcher has no Reset button, but the PDF puts #14 there.
- PDF #15 `/ingest` is described as "reversal of every active fault … clears the run lock". It
  actually receives target telemetry. Reset is #14.
