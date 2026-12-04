# control-plane

## Responder tools

Create `ResponderTools(run_id, gate)` from `app.responders.tools` for each responder. `search_logs` supports a case-insensitive query, service, and level. By default the whole query must appear in the line (`match="phrase"`, the runbook's exact clues); the AI agents search with `match="any"`, where a line matches if it contains any of the query's words (`OR`, `AND` and one- or two-letter words are ignored), because they write queries like "checkout error OR timeout"; `read_metrics` supports metric name and service; `list_deploys` supports service and returns the target's `deploy: <service> version <version>` log lines (and logs with a `deploy` context). Reads return saved telemetry newest first, with IDs and timestamps for citations. They default to 100 rows, with a maximum of 500.

Deploys and full config snapshots are ordinary log entries with optional structured context. Target telemetry senders can post these through `/ingest`:

```json
{"run_id":1,"service":"orders","data":{"kind":"log","level":"info","message":"Deployment completed","context":{"kind":"deploy","version":"v2"}}}
{"run_id":1,"service":"orders","data":{"kind":"log","level":"info","message":"Config snapshot","context":{"kind":"config","values":{"pool_size":1}}}}
```

Config snapshots allow only `pool_size` (positive integer), `timeout_ms` (nonnegative integer), `fallback_enabled` and `fallback` (booleans). Fields may be omitted; unknown fields and nested arbitrary configuration are rejected, so credentials and connection strings cannot be included as config fields. Ingest rejects NUL characters recursively in all payload keys and string values before database writes.

`propose_action(command, reasoning=..., cited_event_ids=...)` accepts only the concrete remediation classes listed in `app.commands.remediations.REMEDIATION_COMMANDS`, submits them to the Approval Gate as agent actions, and commits the resulting action. Fault/decoy injections and unrelated commands are rejected before opening a transaction. Citations must belong to the same run. The gate determines whether to execute or wait for approval; the tool returns the action ID, command, risk, and status. Call these synchronous tools in a worker thread from async responders.

Run `tests/integration/test_responder_tools.py` with `RUNNER_TEST_DATABASE_URL` set to a disposable PostgreSQL database.

`AsyncResponderTools(ResponderTools(run_id, gate))` is the async tool contract (`app.responders.contracts.ResponderTools`) that responder strategies use. Its reads run in a worker thread. `propose_fix(name, ...)` proposes the named remediation with no settings, which the Referee can grade; `rollback_deployment` then targets the storefront.

## Responder interface

Every responder implements `ResponderStrategy` (`app.responders.base`, FR-06): `async respond(incident, tools) -> ResponderResult`, where `tools` is the async tool contract above. The Runner picks one strategy per run.

## Runbook bot

`RunbookResponder` (RL-31) is the deterministic baseline: fixed rules over the target's own log lines, no LLM, and the same result for the same logs (NFR-07). Rules are checked in this order, and the first match proposes its fix with the matching log lines as citations:

| Fault | Clue | Fix |
|---|---|---|
| F1 | orders error `QueuePool limit reached` | `revert_orders_db_config` |
| F2 | storefront error `error calling orders`, at most 60 s after a `deploy: storefront` line | `rollback_deployment` |
| F4 | orders error `timeout calling inventory`, or inventory warning `slow response on` | `enable_orders_timeout_fallback` |
| F3 | inventory warning `memory usage high` | `disable_leak_and_restart` |

Error rules come first because D1 decoys only log warnings. Warnings on other services, such as D3's slow `/catalog` on storefront, are ignored. F5 has no rule on purpose, so benchmarks show a fault the runbook cannot handle. When no rule matches, the runbook's last step says so, so the console shows why it stopped. A proposal the target fails is retried once; a denied one is never proposed again. Each search and proposal counts against the tool-call budget.

## Single-agent baseline

`SingleAgentResponder` uses the shared LLM client and the responder tool contract to investigate an incident, cite observed evidence, and propose a remediation through an injected Approval Gate adapter. Its budget (FR-09) is ten tool calls and 30,000 reported tokens for the run; each reply's output limit shrinks to what is left of the token budget. In a real run (`AsyncResponderTools`) every model reply and tool call is journaled as an agent step under the agent name `single_agent` (FR-08). Each evidence read carries a one-sentence `reason`, journaled as the reply's summary so the Live Console feed shows the agent's thinking, with the same phases as the team's agent loop, so run progress and scoring count it the same way. The result includes the diagnosis, tool-call count, and LLM usage for benchmark reporting.

The Runner must supply a run-scoped tool adapter. The multi-agent responder should use the same tool contract and limits so the benchmark can compare both strategies under the same conditions.

## Shared LLM client

Agents can depend on `app.llm.client.LLMClient`. Both methods are asynchronous and require a model and output-token limit. `generate_text` returns text, and `generate_structured` validates the completed response as the supplied Pydantic type. For structured output, use object models with `extra="forbid"` and required fields throughout, including nested objects. A required field can be nullable. Defaults and open-ended dictionaries are outside this supported subset. The provider validates any additional schema restrictions.

Create `OpenAILLMClient` at runtime with `OPENAI_API_KEY` or an explicit key. Reuse it across calls and call `aclose()` at shutdown. An injected SDK client remains owned by its caller. The wrapper sends `store=False` to disable Responses storage for the request.

Calls default to three attempts, a 15-second per-attempt timeout and a 30-second total deadline. Transient failures can retry within that budget. Refusals, incomplete or invalid output, and quota failures return a typed error. An ambiguous failure may still be billed. Costs are estimates for the final reported response at configured standard-tier rates, keyed by the returned model ID. Missing usage, cache detail, or rates leave the estimate unset. Set the rates with `LLM_MODEL_RATES`, a JSON object of model ID to USD per million tokens, for example `{"gpt-5-mini": {"input": 0.25, "cached_input": 0.025, "output": 2.0}}` (example prices only; use the provider's current ones). Invalid JSON stops the app at startup. The wrapper logs metadata without recording prompts, replies, credentials, or raw provider errors.

Tests can pass a `FakeLLMClient` as the same interface. Script plain text, JSON text for structured results, or an `LLMError` in call order. The fake records calls and fails if the script runs out.

## Referee

Configure `JournalReferee` with the same Approval Gate as the Runner and a target health probe. A run snapshots its private answer key and journals its fault and decoy commands before dispatch. The target adapter must accept a stable `operation_id` when applying an injection and support repeatable `revert_injection` calls with an `operation_id` and `injection_id`. Reverting an injection that was never applied must be safe. The target admin transport and probe are integration dependencies.

Cleanup requires a quiescent target, reverts possibly applied scenario changes in reverse order, and verifies service health and target settings before releasing the reservation. An operator must stop the previous worker before invoking the Runner's recovery hook after a crash.

Scoring runs after safe release. Retry a pending score by calling `JournalReferee.grade(run_id)`. A null `scored_at` indicates that grading has yet to complete. The provisional rubric scores observed pre-restoration recovery and the accuracy of human decisions on known fixed-scope remedies. Missing evidence and decisions with unknown settings remain ungraded.

Before upgrading from RL-26, stop accepting new runs, finish or recover any active reservation on RL-26, then stop the old worker. The migration refuses to upgrade with an active reservation. It also refuses to downgrade while a reservation is active or referee evidence exists.

## Scenario Runner

`POST /runs` accepts a validated spec ID, responder, seed, and training/manual approval. The app configures the Runner when `TARGET_ADMIN_TOKEN` and `TELEMETRY_SERVICE_TOKEN` are set. Configure `TARGET_STOREFRONT_URL`, `TARGET_ORDERS_URL`, `TARGET_INVENTORY_URL`, and `TARGET_LOADGEN_URL` for the target environment. Root Compose and the Cloud Run workflow already set these URLs. Without the required credentials, Start returns 503 and public routes are still available.

The Runbook responder works without an LLM. Set `OPENAI_API_KEY` for Single Agent, Multi-Agent, and automated postmortems. These use `OPENAI_RESPONDER_MODEL`, which the deploy sets to `gpt-5.6-luna` (the code's fallback is `gpt-4.1-mini`). Each OpenAI call may take `LLM_ATTEMPT_TIMEOUT_SECONDS` (default 45) per attempt and `LLM_TOTAL_TIMEOUT_SECONDS` (default 90) with retries; the team's larger prompts timed out at the old 15 s / 30 s. `LLM_REASONING_EFFORT` (`minimal`, `low`, `medium` or `high`) is sent only when set, since models without reasoning reject it; set its prices in `LLM_MODEL_RATES` or runs report no cost. The first alert starts the response after a short window for target logs to arrive. Responders are paged with the scenario's alert text and the run's first alert, never the answer key. The runner keeps the drill open for pending approvals until the trainee decides, the drill stops, or the approval passes its 20 s deadline; the runner's own check denies it then, as there is no background timer.

`POST /runs/{id}/diagnosis` saves the trainee's optional diagnosis (US-21, FR-29): `{"text"}`, free text up to 1,000 characters; empty text clears it. Only the run's owner can save it, and only until cleanup begins (409 after); a later save replaces the earlier one. It goes to the Referee and the Debrief only, never to the responder agents, and the answer never says whether it's right (FR-13). `GET /runs/{id}` returns the saved text as `diagnosis` so a reloaded console shows it. A diagnosis is a bonus, never a requirement: grading free text needs an LLM, so `scores.t_diagnosis_correct` stays unset until that grader exists; once it's `true`, the trainee score gains 10 points, capped at 100 (`app.referee.diagnosis.with_diagnosis_bonus`). No diagnosis, or a wrong one, costs nothing.

`GET /runs/{id}/report` (owner only, 409 while the run is active) returns the run, its scenario's title and difficulty, the answer key, the responder's diagnosis and metrics, the trainee score and graded decisions (training runs), the tool-call cap, and `trainee_diagnosis` (the text, and whether it was right: `null` until graded).

`GET /runs` lists the owner's finished runs, newest first, filtered by `spec_id`, `responder` and `mode` and paged with `limit`/`offset`. Each row has the scenario and its difficulty, the responder's score and, for training runs, the trainee's score. `summary` counts all of the owner's finished runs (total, training, benchmark, recovered) with the average trainee score (training runs) and average time to mitigate (recovered runs), regardless of the filters.

`GET /runs/{id}` returns the owner's lifecycle phase. `POST /runs/{id}/stop` records Stop durably and returns 202 while cleanup is pending. The five-minute execution deadline includes setup. Cleanup has a separate 30-second budget. The install requires a single supervising process, which also owns the in-process Event Bus. PostgreSQL prevents a second process from reserving the same environment.

Traffic start and stop must be idempotent for a run ID. Implement transport-level deadlines for target, load generator, and responder adapters. The Referee's `quiesce` must confirm that no delayed target mutations can arrive. Its `restore` must confirm the environment is back at baseline. An uncertain or failed cleanup leaves the reservation held. To recover, stop the previous worker, then call the operator-only `ScenarioRunner.recover(run_id, previous_owner)` hook with configured adapters and the owner from `run_reservations`. It retries and verifies restoration before releasing the reservation. The only browser endpoint that releases it is the environment reset below.

Set `RUNNER_TEST_DATABASE_URL` to a disposable PostgreSQL database and run `uv run pytest tests/integration/test_scenario_runner.py` to test the lifecycle with fake adapters.

During graceful shutdown the runner attempts normal cleanup within its shutdown budget. After a hard crash or an interrupted cleanup, pause the control-plane worker and verify the previous process is stopped. In PostgreSQL, look up the reserved pair with `SELECT run_id, owner FROM run_reservations WHERE slot = 1 AND run_id IS NOT NULL;`. From `control-plane`, in the environment that supplies the production database and adapter configuration, run the following with the actual run ID and owner.

```sh
uv run python -c '
import asyncio, sys
from app.main import app, lifespan

async def recover():
    async with lifespan(app):
        return await app.state.runner.recover(int(sys.argv[1]), sys.argv[2])

sys.exit(0 if asyncio.run(recover()) else 1)
' RUN_ID PREVIOUS_OWNER
```

Resume the worker after the command succeeds. If recovery fails or is interrupted, the reservation stays held. Check the cleanup logs and reread the owner before retrying, since taking over recovery changes it.

## Agent loop (RL-41)

`app.llm.agent_loop.AgentLoop(client, recorder, clock=time.monotonic)` exposes
`await loop.run(config: AgentConfig) -> AgentResult`. Use the existing `LLMClient`
or `FakeLLMClient`. RL-40 has no native tool-call interface, so the loop uses
`generate_structured` with `AgentReply(message, tool_calls)`; each `ToolCall` has
a name and a JSON-object string of arguments. The prompt includes the allowed
tools' JSON schemas and the conversation, including prior tool results.

RL-42/43/44 should supply their own prompt, public run context, and tool subset:

```python
from app.llm.agent_loop import AgentConfig, AgentLoop
from app.llm.step_recorder import DatabaseStepRecorder
from app.responders.agent_tools import evidence_tools
from app.responders.tools import ResponderTools

scoped_tools = ResponderTools(run_id, gate)
config = AgentConfig(
    run_id=run_id,
    agent="investigator",
    system_prompt=role_prompt,
    run_context={"alert": alert.model_dump(mode="json")},
    tools=evidence_tools(scoped_tools),  # Filter this tuple for narrower roles.
    model=model,
    token_budget=20_000,
)
result = await AgentLoop(llm_client, DatabaseStepRecorder()).run(config)
```

`AgentTool(name, description, arguments, execute)` binds a Pydantic argument model
with `extra="forbid"` to an async handler accepting that validated model and
returning JSON-compatible data. `AgentTool.from_sync(name, description, arguments,
handler)` calls a synchronous handler in a worker thread with validated keyword
arguments. The evidence bindings expose only `search_logs`, `read_metrics`,
and `list_deploys`; their reads default to 10 rows, at most 20,
because every row goes back into the prompt. For remediations, define a restricted argument
model and a handler that constructs an explicitly allowed `Command` and calls
`scoped_tools.propose_action(...)`; the Approval Gate remains the execution path.
Do not expose the global command registry to the model.

An empty tool-call list completes the invocation. Role-specific handoffs can be
implemented as custom tools, or by interpreting `result.message` and passing
selected evidence from `json.loads(result.conversation)` to the next role's
`run_context`. Context must not contain the scenario's private answer key.
The loop does not choose roles, approve actions, or subscribe to alerts; the Runner
and future team orchestrator own those decisions. The current Event Bus carries
telemetry/alerts only; agent progress is journaled in the database.

Each invocation permits at most 10 attempted tool calls (the team's limit; FR-09
says 15) and 300 seconds, with
lower values configurable through `max_tool_calls` and `timeout_seconds`.
Unknown tools, invalid arguments, and execution errors return sanitized tool
results and consume the tool allowance. Invalid response envelopes and wrapper
failures stop cleanly. `AgentResult` contains `stop_reason`, `message`,
`tool_calls`, `tokens_used`, `loop_id`, and the JSON `conversation`. Stop reasons
are `completed`, `tool_limit`, `timeout`, `token_budget`, `usage_unavailable`, and
`llm_error`. External cancellation is journaled and propagated.

`token_budget` is a **stop-after-call threshold** for cumulative reported input
plus output tokens (cached input is already included). Before a call, remaining
budget must be positive, and `max_output_tokens` is capped to
`min(config.max_output_tokens, token_budget - tokens_used)`. The growing transcript's
input tokens are only reported when the call returns and can push that single
call over the remaining budget. The loop records the response and full usage,
then stops with `stop_reason="token_budget"` when usage reaches or exceeds the
threshold, without executing returned tools or issuing another model call. It
never sends a non-positive output allowance. For example, 12 tokens used with a
budget of 50 leaves an output allowance of at most 38; a later response reporting
45 input and 2 output tokens brings cumulative usage to 59 and stops the loop.
This is not a hard billing cap: ambiguous retries may also incur unreported usage.
Missing usage stops further work.
Limits are per invocation; a team orchestrator must allocate any shared run budget
across its role invocations rather than repeatedly restarting exhausted loops.

The injected monotonic clock makes boundary tests deterministic. An asyncio
timeout also cancels in-flight async work. Synchronous worker-thread operations
cannot be forcibly interrupted; target adapters still need transport deadlines
and the Runner's quiescence guarantees. Final journal writes may finish after
the execution deadline. Never automatically replay a timed-out proposal.

`DatabaseStepRecorder` appends to the existing `AgentStep` table, locking the run
while allocating its next step number. Rows read as a timeline (US-03): `tool` is the
tool a step used (`model` for a model reply, otherwise `agent_loop:<phase>`), and
`result_summary` is one line, such as the model's rationale or `3 rows`. `args`
contains the loop ID, local sequence, and a snapshot with only the conversation
entries that step added; `AgentResult.conversation` has the whole transcript. It records
start, model request/response/error, tool request/result, and stop/cancellation.
Usage and estimated cost are attached only to model response/error rows. A tool
request is committed before dispatch; a request without a result has an unknown
outcome after a crash. Recording failures propagate and prevent further work.
No automatic crash resume is provided. For tests, inject an async
`StepRecorder.record(step: StepState)` implementation and scripted fake replies
with explicit `CallMetadata` input/output token counts.

## Environment reset

`POST /environment/reset` (any signed-in user, US-15) returns 204 once the environment is free. It takes the reservation from the active run, if any, so that run's Runner and Gate can no longer write to the target and no new run can start. It then cancels the run's pending actions, stops its traffic, and sends `reset_environment` to every target service through the Approval Gate. The reset is logged as an executed system action of that run. It checks the baseline with the health probe and records the result on the run. Only then does it end the run as `unresolved`, or with the outcome a stop or timeout already set, and release the reservation. With no active run it resets and checks the target, and logs the reset to the application log.

If a step fails, the reservation stays held in phase `resetting` and no run can start. The response is 502 if the target did not confirm the reset, or 503 if the baseline check failed. Call the reset again to finish it. A run ended by a reset is not graded.

## Health probe

Calls that never reach a restarting service are retried: a fix sent with the Gate's `Idempotency-Key` for up to 8 s (`FIX_RETRY_WINDOW_S`, longer than Inventory's simulated 5 s restart; the key makes a resend safe), a revert within its 10 s window, and the run-context calls of `Traffic.start`/`stop` within 5 s for all three services together, so cleanup stays inside its 30 s budget.

`app.target.health_probe.TargetHealthProbe` is the Referee's `HealthProbe`. It reads every service's `GET /health` and `GET /admin/state`, and retries each check for up to 5 s.

- `recovered`, before cleanup: every service reports `ok`, and no fault is still in effect. A fault is in effect while it is injected and its fix is not applied; F2 is in effect while storefront serves version `broken`. Each fault class declares its fix (`app/faults`). Decoys are ignored.
- `quiescent`, at cleanup: no target write is in flight, and none whose answer never came can still land. A write that was sent but got no answer counts as unsettled for 3 s (`HttpTargetClient.writes_settled`). Construct the probe with that client's `writes_settled`.
- `baseline`, after cleanup and after a reset (US-16, FR-23): every service reports `ok` and has no injections or fixes left on the baseline version. The Referee stores the result, pass or fail, in `referee_records.health` for the debrief: `checked_at`, `healthy`, and per service `status`, `dependencies` and `at_baseline`.

## First Responder (RL-42)

`app.responders.multi_agent.first_responder.FirstResponder` triages one active
run and returns an `IncidentHandoff`. It uses RL-41 with `agent="first_responder"`
and only `search_logs` and `read_metrics`; it cannot propose or execute actions.
Its prompt lives in `app/responders/prompts/first_responder.md`.

The Runner receives the initial bus alert before invoking a responder callback.
`DatabaseAlertSource` therefore reads persisted alert thresholds for that run,
reconstructing the same `AlertEvent` used by SSE replay instead of waiting for a
new bus notification. It checks that the run is active and returns at most the
latest 128 alert records. Truncated snapshots escalate to Investigator. These
are historical threshold crossings, not proof of a continuing outage; the agent
can read newer metrics and logs to assess current impact. This is a one-shot
snapshot; scheduling subsequent triage belongs to the caller.

```python
from app.llm.step_recorder import DatabaseStepRecorder
from app.responders.alerts import DatabaseAlertSource
from app.responders.handoff import HandoffRouter
from app.responders.multi_agent.first_responder import FirstResponder
from app.responders.tools import ResponderTools

router = HandoffRouter({"investigator": investigator, "remediator": remediator})
first = FirstResponder(
    llm_client,
    DatabaseStepRecorder(),
    DatabaseAlertSource(),
    ResponderTools(run_id, gate),
    model=model,
    token_budget=20_000,
    router=router,
)
handoff = await first.run(run_id)
```

RL-43 and RL-44 implement `HandoffHandler` from `app.responders.handoff`:
`async def handle(self, handoff: IncidentHandoff) -> None`.
The router awaits the handler selected by `handoff.recipient`. Omit `router`
to return the payload without dispatch. A Runner callback can construct the
run-scoped First Responder and await `first.run(run_id)`; the hosting application
still owns responder registration and specialist construction.

`IncidentHandoff` contains:

- `run_id`, `source="first_responder"`, and `recipient` (`investigator`,
  `remediator`, or `None`).
- `status`: `ready`, `escalated`, `no_alerts`, or `inactive_run`.
- `affected_services`, `alert_ids`, and `evidence_ids` as tuples. Alert IDs are
  the triggering telemetry IDs, not a separate alert-table identifier. All
  supplied alerts are retained; additional evidence must have appeared in a
  successful read for this run.
- `severity`, `summary`, and `routing_reason` describing the triage assessment.
- The original `loop_id` and `stop_reason`; both are `None` when no loop ran.

Every handoff goes to the Investigator: the Remediator only acts on a completed
investigation. Multiple-service incidents, truncated alert snapshots, invalid
assessments, and all early loop stops are marked `escalated`. Early stops preserve
collected evidence and the actual stop reason.

Empty or inactive runs skip the LLM and dispatch, returning a structured result
with no recipient. Otherwise, the exact handoff is journaled as
`agent_loop:handoff` under the original loop ID before dispatch. Persistence and
specialist failures propagate; cancellation remains owned by the Runner. There
is no automatic replay or exactly-once specialist delivery; future handlers can
use `loop_id` as their deduplication key. The caller must allocate any shared
execution/token budget across the First Responder and subsequent specialists.

Tests inject `AlertSource.read(run_id) -> AlertBatch`, the existing fake LLM,
an async step recorder, and a monotonic clock without network calls or sleeps.

## Investigator (RL-43)

`app.responders.multi_agent.investigator.Investigator` consumes an
`IncidentHandoff` addressed to Investigator and runs RL-41 with
`agent="investigator"`. The complete incoming handoff, including the prior loop
ID, is supplied as structured context. Only the three evidence tools are exposed:
`search_logs`, `read_metrics`, and `list_deploys`. The prompt is
`app/responders/prompts/investigator.md`; no command or proposal tools are available.

```python
from app.responders.handoff import HandoffRouter
from app.responders.multi_agent.investigator import Investigator

investigator = Investigator(
    llm_client,
    DatabaseStepRecorder(),
    ResponderTools(run_id, gate),
    model=model,
    token_budget=20_000,
    remediator=remediator,
)
router = HandoffRouter({"investigator": investigator})
# Pass router to FirstResponder, or inspect the result directly:
investigation = await investigator.run(first_responder_handoff)
```

`Investigator.handle(IncidentHandoff) -> None` implements RL-42's existing router
interface. `run(IncidentHandoff) -> InvestigationHandoff` also returns the result.
Both journal the exact result before any downstream call. Omitting `remediator`
returns/records a result without dispatch. Wrong-run or misaddressed handoffs are
caller errors and are rejected before model calls.

RL-44 implements `InvestigationHandler` from `app.responders.handoff`:

```python
async def handle_investigation(self, handoff: InvestigationHandoff) -> None: ...
```

The investigation payload includes:

- `run_id`, `source="investigator"`, `status` (`resolved` or `inconclusive`), and
  `recipient` (`remediator` or `None`).
- `root_causes`: immutable `RootCause` records with `description`,
  `affected_services`, and supporting `evidence_ids` for each cause.
- `affected_services`, original `alert_ids`, and `prior_evidence_ids` from triage.
- `evidence_ids`: every verified same-run telemetry ID: read during this
  investigation (including uncited observations) or verified by the First
  Responder. Per-cause IDs identify the actual cited support.
- `confidence`, `reasoning`, `unresolved_questions`, the Investigator `loop_id`,
  the First Responder `prior_loop_id`, and the actual loop `stop_reason`.

A cause may cite records returned by this invocation's successful read tools, or
evidence the First Responder already verified for this run (a newer page of
results may no longer include it); it must cover each service it identifies. Config snapshots return a single record;
the other tools return lists. Both shapes are supported. Unknown or cross-run
references invalidate the assessment.

Only completed assessments with supported causes covering all incoming affected
services, medium/high confidence, and no unresolved questions dispatch Remediator.
`resolved` means the investigation found a supported diagnosis, not that the
incident has recovered. Causal reasoning remains a model judgment for Remediator
to validate; citations alone cannot prove causation or authorize a mutation.
Insufficient/conflicting evidence, malformed output, and early tool/time/token
stops return an inconclusive result with no recipient or confirmed causes. They
retain observed evidence, prior references, and loop lineage for escalation by
the caller. Inconclusive results are journaled but never automatically dispatched.
Persistence errors, downstream failures, and cancellation propagate as in RL-42.
The caller continues to own shared run budgets and delivery deduplication.

## Remediator (RL-44)

`app.responders.multi_agent.remediator.Remediator` implements RL-43's
`handle_investigation(InvestigationHandoff) -> None` callback. Call
`await remediator.run(handoff)` to also receive the structured `RemediationResult`.

```python
from app.responders.multi_agent.remediator import Remediator

remediator = Remediator(
    llm_client,
    DatabaseStepRecorder(),
    ResponderTools(run_id, gate),
    model=model,
    token_budget=20_000,
)
# Pass this instance as Investigator(..., remediator=remediator).
result = await remediator.run(investigation)
```

The full investigation and remedy catalog become structured run context under
`agent="remediator"`. The loop exposes the three evidence-read tools and one
`propose_action` tool. No direct execution or approval tool is exposed.
The prompt lives in `app/responders/prompts/remediator.md`.

`app/commands/remediations.py` defines the existing catalog's fixed-scope command
names: `revert_orders_db_config`, `rollback_deployment`, `disable_leak_and_restart`,
`enable_orders_timeout_fallback`, and `restart_redis`. All are high risk except
`enable_orders_timeout_fallback` (low), so the Gate holds the rest for human approval
in training; benchmark auto-approval remains the Gate's policy. `REMEDIES` adds where
each fix applies and what it is for. Commands have empty settings, matching
the current Referee contract. These are control-plane command descriptions;
target transport support remains an adapter dependency, as with scenario commands.

Each proposal supplies a zero-based `cause_index`, a catalog `command`, its exact
`risk` label, nonempty `cited_event_ids`, and `reasoning` linking the fix to that
cause. The host checks the command's service scope, risk, and citation membership
in both the selected cause and investigation evidence. `ResponderTools` then
checks that citations belong to the run and commits through `ApprovalGate.submit`.
Choosing between remedies for the same service remains a model judgment guided
by catalog indications and evidence; the human approval step is not bypassed.
No private scenario answer key is supplied to the model.

At most one proposal attempt per cause is allowed within an invocation, including
blocked and unknown outcomes. A duplicate request never creates another action, and a
fix needed by several causes is submitted once; it covers each of them.
Unexpected submission failures are reported as unknown rather than retried.
Worker-thread submissions cannot be forcibly stopped; a timed-out submission
may still finish. Reconcile saved actions before any retry. Cross-invocation
deduplication and shared run budgets remain the hosting orchestrator's responsibility.

`RemediationResult` contains `run_id`, `status`, `proposals`, `reasoning`,
`prior_loop_id`, `loop_id`, and `stop_reason`. Every `ProposalResult` contains the
cause index, command, settings, authoritative risk, cited IDs, proposal reasoning,
`action_id`, `gate_status`, `outcome` (`submitted`, `blocked`, or `unknown`), and a
sanitized error. Action IDs/statuses come from the actual Gate response, never
from model prose. Final model output is only a JSON object with `reasoning`.

Statuses are `pending_approval`, `executed`, `escalated`, and `inconclusive`.
Executed means the Gate executed commands, not verified recovery. Pending approval
is a snapshot at submission; this agent neither waits for decisions nor approves
actions. Denied, cancelled, failed, blocked, missing, or uncertain proposals
escalate. Early loop stops and malformed final output preserve existing proposal
details and escalate, so an already submitted action is not lost or retried.
The final result is journaled as `agent_loop:result` with its own loop ID.

An empty, inconclusive, low-confidence, or incomplete investigation returns
`inconclusive` without calling the LLM or submitting actions (`loop_id` and
`stop_reason` are `None`). Wrong-run handoffs are caller errors. Persistence failures and external cancellation propagate to the
Runner. Cancellation and in-flight uncertainty remain visible in the loop journal.

## Multi-agent team

`TeamResponder` (`app.responders.multi_agent.team`, FR-06/FR-07) is the multi-agent `ResponderStrategy`. The First Responder triages once. Then each cycle the Investigator diagnoses, the Remediator proposes a fix, and the team waits for the decision (up to the Gate's 20 s auto-deny in training: there is no background timer, so waiting on the proposal is what denies it once 20 s have passed, stamped at the deadline; immediate under benchmark auto-approve). If the fix is denied or times out, or runs while the system stays unhealthy, the next cycle starts at the Investigator with that feedback, including the trainee's deny reason (FR-30; docs/Example Data Flow.md steps 7 to 9). A fix that was denied, timed out or executed is never proposed again in the run; one that failed on the target may be.

The team stops when the system has recovered (`recovered(run_id)`, normally `TargetHealthProbe.recovered`), when an investigation is inconclusive or nothing new can be proposed, or after `MAX_CYCLES` (3). The Runner's 5-minute limit still applies.

```python
team = TeamResponder(llm_client, model=model, recovered=probe.recovered)
result = await team.respond(incident, AsyncResponderTools(ResponderTools(run_id, gate)))
```

Budget per cycle: 10 tool calls (2 triage in the first cycle only, 5 investigation, 3 remediation; `TOOL_CALLS`) and `token_budget` (30,000) tokens split the same way. The result's diagnosis is the latest investigation's root causes; `tool_calls` and `calls` cover every role and cycle, for the run's token and cost totals. A model error reports `failed`/`llm_error`, a used-up allowance or the last cycle without recovery `budget_exhausted`, and a crash in any role `failed`/`tool_error`.

`ResponderTools.proposal_outcome(action_id)` returns a proposal's `status`, and once decided its `verdict` and the trainee's `reason`; the team uses it to wait for decisions. A proposal past its deadline is denied for timeout when read here; run cleanup does the same before cancelling what is left.

## Curated scenarios

With `DATABASE_URL` pointing to Postgres, run these commands from `control-plane/`:

```sh
uv sync --locked
uv run alembic upgrade head
uv run python -m app.scenarios.curated
```

The importer validates the YAML files as a batch before writing. Each YAML slug identifies an immutable definition. Re-importing identical content preserves the ID. A changed title is updated in place, keeping the ID. Use a new key for any other revision so historical runs retain their original answer keys. Removing a YAML file leaves its database row in place.

After curated scenarios have been imported, Alembic blocks downgrading the curated-key migration. Dropping the keys would leave the rows in place and cause the next import to create duplicates.

`GET /scenarios` requires a signed-in user. It lists validated scenarios as an array of ID, title, and difficulty. It returns no private spec fields.

The Factory builds `inject_fault` and `inject_decoy` commands for the Scenario Runner to submit with system origin through the Approval Gate. Each command carries its `kind` and the settings for that kind. These names and settings are provisional until the target admin contract is implemented. The Factory does not call the target.

## Live telemetry

Send `POST /ingest` with a service bearer token matching `TELEMETRY_SERVICE_TOKEN`. Leave that variable unset to disable ingest. The browser must never receive the service token.

Example metric body for an active run:

```json
{"run_id":1,"service":"orders","data":{"kind":"metric","name":"checkout_error_rate","value":0.08}}
```

Supported services are `storefront`, `orders`, and `inventory`. A log uses `data: {"kind":"log","level":"warning","message":"..."}`. Checkout error rate is a fraction from 0 to 1. Checkout p95 latency uses `checkout_p95_latency_ms` and is measured in milliseconds. Thresholds default to 0.05 and 1000, configurable via `CHECKOUT_ERROR_RATE_THRESHOLD` and `CHECKOUT_P95_LATENCY_THRESHOLD_MS`. A service's `memory_mb` alerts above 200 MB (`MEMORY_THRESHOLD_MB`), so F3's leak alerts before the crashes start. An alert fires strictly above the threshold and re-arms at or below it. Its threshold is stored atomically with the triggering telemetry.

`GET /runs/{id}/events` sends stored telemetry, alerts, agent steps (`agent-step`: agent, phase, tool and one-line summary) and gate events (`gate`: an agent's proposed fix, then its approve, deny, timeout or auto-approve decision) to the authenticated run owner before switching to live delivery. Scenario (system) commands are never sent, since they name the fault, and neither is whether a decision was correct (FR-13). Reconnect with the last processed frame ID in `Last-Event-ID`. A frame ID is `run:telemetry:alert:step:action:decision`, one position per source; the older `run:telemetry:alert` form still resumes. Agent steps and gate events are read from PostgreSQL, so streams check for new rows every second (US-03 asks for 2 s). The in-process bus wakes streams for live updates and still requires one worker and one replica. Idle streams also check PostgreSQL for writes whose notification was missed. Alerts predating this migration and future approval prompts have no replay record.

The stream checks run status on idle heartbeats (every 15 seconds) and sends `run-ended` after delivering the remaining frames. A reconnect can therefore recover events missed just before a run finished. The server closes blocked sends after 10 seconds, and Live Console reconnects after 35 seconds without stream bytes.

To run the PostgreSQL telemetry tests, point `TELEMETRY_TEST_DATABASE_URL` at a disposable Postgres database and run `uv run pytest tests/integration/test_telemetry_ingest.py` from this directory.


The FastAPI server that runs on Cloud Run and orchestrates every drill. It serves the REST API and the live SSE stream, receives telemetry from the target app, and hosts the in-process Event Bus. Inside it, the Runner starts and stops runs, the Approval Gate is the only code allowed to change the target, and the Referee holds the answer key, grades responders and trainees, and guarantees cleanup. It also contains the three responders (runbook bot, single agent, 3-agent team), the Red Director and its validator, the Scribe that writes postmortems, the benchmark runner, and the database models and migrations.


### Healthy lead-in and runbook approvals

A run starts shopper traffic on the healthy store and waits `FAULT_LEAD_IN_SECONDS` (default 10)
before injecting the fault, so the Live Console shows a normal baseline first. The lead-in counts
toward the run's 5-minute cap. The runner subscribes to alerts only (the bus can filter a
subscription by event type), so second-by-second telemetry can't fill its queue while it waits.
The console's stream is its own subscription and still gets every event. After a confirmed
recovery, traffic keeps running for `RECOVERY_SETTLE_SECONDS` (default 10) so readings settle
back to baseline before the run ends; time to mitigate is still measured from the fix.

`GET /runs/responders` lists the responders this deployment can run. The single agent, the team
and the Scribe need `OPENAI_API_KEY`; `AI_RESPONDERS_ENABLED=false` keeps them off even when the
key holds a value. Progress (`injected_at`) and scoring measure time to detect and
time to mitigate from the injection (US-18). Stopping during the lead-in injects nothing.

Runbook runs use the `auto` approval policy: the Gate approves their high-risk fixes at once, as
in benchmark mode, so the trainee sees no approval card. `POST /runs` sets it from the responder.
The runbook journals its log searches, the matched rule and its proposal as agent steps (agent
`runbook`), so its work shows in the console feed. It pauses `RUNBOOK_STEP_SECONDS` (default 2) before each step, like an operator working a checklist, so its steps unfold in the feed rather than landing within a second. `GET /runs/{id}` also returns the scenario
title, the responder and the alert thresholds.

### Progress tool-call budgets

The owner-scoped `GET /runs/{run_id}/progress` reports the tool-call cap saved
when the runner claims the run. Built-in defaults share the execution definitions:
single-agent and runbook use `ResponderLimits` (10); the team uses one triage
budget plus three investigation/remediation budgets (26 total).

When configuring a strategy with custom limits, pass that same strategy instance
in `RunnerServices.responder_budgets` under its `Responder` key. Its
`max_tool_calls` property supplies the run-wide cap; custom unlimited strategies
explicitly return `None`. This snapshots overrides before execution, so later
configuration changes do not change completed runs. Existing callback-only wiring
uses the built-in defaults. The migration backfills pre-snapshot runs with the
built-in limits; historical custom overrides were not stored and cannot be recovered.
USD usage and the unconfigured/null cost cap are unchanged.

## Red Director: scenario generation (RL-48, RL-49)

`POST /scenarios/generate` (`{"difficulty": "easy" | "medium" | "hard"}`, signed in) builds a new scenario and returns only its summary (`id`, `title`, `difficulty`, `generated`), never its answer key. `GET /scenarios` lists curated scenarios first and marks generated ones.

- **Generation (FR-17, US-11):** the model (`RED_DIRECTOR_MODEL`) fills a draft through structured outputs, choosing the fault (F1-F5) and decoys (D1-D4) from enums and writing a symptom-based title, the alert text, a learning goal, the true cause and why each decoy misleads. Code builds the spec: the correct fix always comes from the fault (`EXPECTED_FIXES`), never from the model, and so do settings with one allowed value. The difficulty sets the decoy count (easy 0, medium 1, hard 2) and how subtle the settings should be.
- **Validation (FR-18, NFR-17):** `ScenarioDefinition` enforces the schema rules (one fault, settings in range, at most two unique decoys from the menu, the fault's own fix, each decoy explained once). `app.red_director.validator.spec_problems` adds the rest: the decoy count for the difficulty; no internal names (fault and decoy kinds, fix commands) in any text; a title of at most six words that names a symptom, not the cause, and isn't already used; a noisy-warning decoy never repeats a fault's log phrase; an innocent deploy is never "broken" and never shares Storefront with a bad deploy; a misleading alert never names the real fix. A rejected draft is regenerated up to two times, each time with the reasons; then the request fails with 502.
- **Limits:** the whole generation must finish in 20 s (NFR-18), or it fails with 504. Each generated spec stores its model, tokens and cost across attempts (`scenario_specs.generation_*`, US-08).

## Scribe: postmortems (RL-55, RL-63)

After a run is graded, the Scribe (`OPENAI_RESPONDER_MODEL`) writes a short postmortem from the run's evidence: What Happened, Timeline, How the Response Went (with a line per decoy) and Lessons, citing telemetry event ids. The citation check (FR-12) rejects a draft with an uncited claim or an id that wasn't in the evidence; the Scribe then regenerates once, told which claims failed, and saves nothing if that fails too. Internal names (decoy kinds, fix commands) are replaced with plain words. Each postmortem stores its model, tokens and cost (`postmortems.model`, `input_tokens`, `output_tokens`, `cost_usd`, US-08); `GET /runs/{id}/report` returns that cost as `postmortem_cost_usd`.
