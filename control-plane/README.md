# control-plane

## Responder tools

Create `ResponderTools(run_id, gate)` from `app.responders.tools` for each responder. `search_logs` supports a case-insensitive literal query, service, and level; `read_metrics` supports metric name and service; `list_deploys` supports service. Reads return saved telemetry newest first, with IDs and timestamps for citations. They default to 100 rows, with a maximum of 500. `read_config(service)` returns the latest saved snapshot, or `None` when none has been recorded. It does not infer current settings from the scenario's private answer key.

Deploys and full config snapshots are ordinary log entries with optional structured context. Target telemetry senders can post these through `/ingest`:

```json
{"run_id":1,"service":"orders","data":{"kind":"log","level":"info","message":"Deployment completed","context":{"kind":"deploy","version":"v2"}}}
{"run_id":1,"service":"orders","data":{"kind":"log","level":"info","message":"Config snapshot","context":{"kind":"config","values":{"pool_size":1}}}}
```

`propose_action(command, reasoning=..., cited_event_ids=...)` submits a `Command` to the configured Approval Gate as an agent action and commits the resulting action. Citations must belong to the same run. The gate determines whether to execute or wait for approval; the tool returns the action ID, command, risk, and status. Call these synchronous tools in a worker thread from async responders.

Run `tests/integration/test_responder_tools.py` with `RUNNER_TEST_DATABASE_URL` set to a disposable PostgreSQL database.

## Referee

Configure `JournalReferee` with the same Approval Gate as the Runner and a target health probe. A run snapshots its private answer key and journals its fault and decoy commands before dispatch. The target adapter must accept a stable `operation_id` when applying an injection and support repeatable `revert_injection` calls with an `operation_id` and `injection_id`. Reverting an injection that was never applied must be safe. The target admin transport and probe are integration dependencies.

Cleanup requires a quiescent target, reverts possibly applied scenario changes in reverse order, and verifies service health and target settings before releasing the reservation. An operator must stop the previous worker before invoking the Runner's recovery hook after a crash.

Scoring runs after safe release. Retry a pending score by calling `JournalReferee.grade(run_id)`. A null `scored_at` indicates that grading has yet to complete. The provisional rubric scores observed pre-restoration recovery and the accuracy of human decisions on known fixed-scope remedies. Missing evidence and decisions with unknown settings remain ungraded.

Before upgrading from RL-26, stop accepting new runs, finish or recover any active reservation on RL-26, then stop the old worker. The migration refuses to upgrade with an active reservation. It also refuses to downgrade while a reservation is active or referee evidence exists.

## Scenario Runner

`POST /runs` accepts a validated spec ID, responder, seed, and training/manual approval. Start returns 503 until the hosting app configures `app.state.runner_services` before startup. The Firebase dependency must return the authenticated user's existing database ID. The runner starts the selected responder on the first alert for the run.

`GET /runs/{id}` returns the owner's lifecycle phase. `POST /runs/{id}/stop` records Stop durably and returns 202 while cleanup is pending. The five-minute execution deadline includes setup. Cleanup has a separate 30-second budget. The install requires a single supervising process, which also owns the in-process Event Bus. PostgreSQL prevents a second process from reserving the same environment.

Traffic start and stop must be idempotent for a run ID. Implement transport-level deadlines for target, load generator, and responder adapters. The Referee's `quiesce` must confirm that no delayed target mutations can arrive. Its `restore` must confirm the environment is back at baseline. An uncertain or failed cleanup leaves the reservation held. To recover, stop the previous worker, then call the operator-only `ScenarioRunner.recover(run_id, previous_owner)` hook with configured adapters and the owner from `run_reservations`. It retries and verifies restoration before releasing the reservation. No browser endpoint can release it.

Set `RUNNER_TEST_DATABASE_URL` to a disposable PostgreSQL database and run `uv run pytest tests/integration/test_scenario_runner.py` to test the lifecycle with fake adapters.


## Live telemetry

Send `POST /ingest` with a service bearer token matching `TELEMETRY_SERVICE_TOKEN`. Leave that variable unset to disable ingest. The browser must never receive the service token.

Example metric body for an active run:

```json
{"run_id":1,"service":"orders","data":{"kind":"metric","name":"checkout_error_rate","value":0.08}}
```

Supported services are `storefront`, `orders`, and `inventory`. A log uses `data: {"kind":"log","level":"warning","message":"..."}`. Checkout error rate is a fraction from 0 to 1. Checkout p95 latency uses `checkout_p95_latency_ms` and is measured in milliseconds. Thresholds default to 0.05 and 1000, configurable via `CHECKOUT_ERROR_RATE_THRESHOLD` and `CHECKOUT_P95_LATENCY_THRESHOLD_MS`. An alert fires strictly above the threshold and re-arms at or below it. Detector state starts empty on restart.

`GET /runs/{id}/events` sends live telemetry and alerts to the authenticated run owner. The Firebase verifier and browser sign-in provider still need wiring. Use verified test identities in integration tests. SSE has no replay, and reconnects can miss events. Acknowledged ingest writes are stored in Postgres. Delivery after commit is best effort and the in-process bus requires one worker and one replica. Avoid automatically retrying an ingest whose outcome is unknown.

The stream checks run status on idle heartbeats (every 15 seconds) and sends `run-ended` before closing when the run has finished. New requests for an owned, finished run return HTTP 410. The server closes blocked sends after 10 seconds, and Live Console reconnects after 35 seconds without stream bytes.

To run the PostgreSQL telemetry tests, point `TELEMETRY_TEST_DATABASE_URL` at a disposable Postgres database and run `uv run pytest tests/integration/test_telemetry_ingest.py` from this directory.

## Curated scenarios

With `DATABASE_URL` pointing to Postgres, run these commands from `control-plane/`:

```sh
uv sync --locked
uv run alembic upgrade head
uv run python -m app.scenarios.curated
```

The importer validates the YAML files as a batch before writing. Each YAML slug identifies an immutable definition. Re-importing identical content preserves the ID. Use a new key for revised content so historical runs retain their original answer keys. Removing a YAML file leaves its database row in place.

`GET /scenarios` lists validated scenarios as an array of ID, title, and difficulty. The endpoint currently has no auth dependency because Firebase verification is pending. It returns no private spec fields.

The Factory builds `inject_fault` and `inject_decoy` commands for the Scenario Runner to submit with system origin through the Approval Gate. Each command carries its `kind` and the settings for that kind. These names and settings are provisional until the target admin contract is implemented. The Factory does not call the target.


The FastAPI server that runs on Cloud Run and orchestrates every drill. It serves the REST API and the live SSE stream, receives telemetry from the target app, and hosts the in-process Event Bus. Inside it, the Runner starts and stops runs, the Approval Gate is the only code allowed to change the target, and the Referee holds the answer key, grades responders and trainees, and guarantees cleanup. It also contains the three responders (runbook bot, single agent, 3-agent team), the Red Director and its validator, the Scribe that writes postmortems, the benchmark runner, and the database models and migrations.
