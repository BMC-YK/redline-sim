# control-plane

## Curated scenarios

With `DATABASE_URL` pointing to Postgres, run these commands from `control-plane/`:

```sh
uv sync --locked
uv run alembic upgrade head
uv run python -m app.scenarios.curated
```

The importer validates the YAML files as a batch before writing. Each curated key identifies an immutable definition. Re-importing identical content preserves the ID. Use a new key for revised content so historical runs retain their original answer keys. Removing a YAML file leaves its database row in place.

`GET /scenarios` lists validated scenarios as an array of ID, title, and difficulty. The endpoint currently has no auth dependency because Firebase verification is pending. It returns no private spec fields.

The Factory builds `inject_fault` and `inject_decoy` commands for the Scenario Runner to submit with system origin through the Approval Gate. Each command carries its `kind` and the settings for that kind. These names and settings are provisional until the target admin contract is implemented. The Factory does not call the target.

The FastAPI server that runs on Cloud Run and orchestrates every drill. It serves the REST API and the live SSE stream, receives telemetry from the target app, and hosts the in-process Event Bus. Inside it, the Runner starts and stops runs, the Approval Gate is the only code allowed to change the target, and the Referee holds the answer key, grades responders and trainees, and guarantees cleanup. It also contains the three responders (runbook bot, single agent, 3-agent team), the Red Director and its validator, the Scribe that writes postmortems, the benchmark runner, and the database models and migrations.
