# Redline Sim

An AI incident-response training simulator. A Red Director designs an outage, responder agents investigate & propose fixes, a human trainee approves/denies them, and a Referee grades everyone. Benchmark mode replays saved scenarios to compare responders.

## Repo map

```
redline/
├── .github/                    CI/CD workflows
│
├── control-plane/              FastAPI server (Cloud Run): the main brain
│   ├── app/
│   │   ├── api/                REST routes + SSE stream, authenitcation checks
│   │   ├── bus/                Event Bus (Observer Pattern), event types, alert detector
│   │   ├── runner/             Scenario Runner
│   │   ├── scenarios/          Spec format, Factory Pattern, curated spec YAMLs
│   │   ├── faults/             FaultInjector (Strategy Pattern) + F1–F5
│   │   ├── decoys/             Decoy Injectors
│   │   ├── commands/           Command base (execute/undo), fix actions
│   │   ├── gate/               Approval Gate: the only path to the target
│   │   ├── target/             Client for the target's admin API (+ fake for tests)
│   │   ├── referee/            Answer key, scoring, decision grading, health probe
│   │   ├── llm/                OpenAI wrapper, fake client, agent loop
│   │   ├── responders/         Responder interface & tools, runbook, single agent, 3-agent team
│   │   ├── red_director/       Scenario generator, menus, validator
│   │   ├── scribe/             Postmortem writer w/ citation check
│   │   ├── benchmark/          Batch runner (for comparisons)
│   │   └── db/                 SQLAlchemy models, session, & queries
│   ├── migrations/             Alembic migrations (PostgresSQL)
│   └── tests/                  Unit (white-box) & integration tests
│
├── docs/                       ADRs, diagrams, report (might delete)
├── infra/                      GCP & VM setup
│
├── target-app/                 The breakable microservice store (GCE VM)
│   ├── services/               Storefront, orders, & inventory
		└── common/				Shared fault knobs, admin API, & telemetry
│   └── loadgen/                Fake shopper traffic
│
├── tests/                      Repo-level API tests and Playwright end-to-end tests
├── tools/build-workflow/       Agentic test workflow for target-app (developer tool, not the product)
│
├── web/                        React + Vite single-page app (Firebase Hosting)
│   └── src/                    pages (6 screens), components, API client, SSE hook, auth

└── docker-compose.yml          Local stack (minus web app)
```

**NOTE**: There's a README in each main folder' that describes what gets built there
