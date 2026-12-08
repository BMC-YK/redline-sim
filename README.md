# Redline Sim

Redline Sim is a training simulator for incident response with AI teammates. Each drill breaks a small online store (storefront, orders and inventory services) on purpose, sometimes adding "decoys" or misleading signals that look like the real cause. AI responders then investigate the outage: a single agent, a three-agent team (First Responder, Investigator, Remediator) or a scripted runbook. They read the store's logs and metrics, form a diagnosis and propose fixes. The trainee watches the response live and approves or denies each risky fix, as a human supervisor would. When the run ends, a Referee grades both the responder and the trainee's decisions against a hidden answer key, and a Scribe agent writes a postmortem with every claim cited to a recorded event. Scenarios come from a curated library or from the Red Director, an agent that generates new ones at a chosen difficulty.

|                            |                                                                               |
| -------------------------- | ----------------------------------------------------------------------------- |
| **Live App (GCP)**   | [https://redlinesim.web.app](https://redlinesim.web.app) (sign in with Google) |
| **Project 2 Report** | [Project 2 Report](https://bmc-yk.github.io/redline-sim/)                      |

The web app is served by Firebase Hosting. Its API, the control plane, runs on Cloud Run with a Cloud SQL (PostgreSQL) database, and the store it breaks runs on a Compute Engine VM. All of these are in one GCP project.

API keys, passwords and tokens come from environment variables locally (a git-ignored `.env`) and from Secret Manager in GCP. Deploys authenticate with Workload Identity Federation, so no service-account key files exist. See [Secrets and Configuration](#secrets-and-configuration).

## Contents

- [Repo Map](#repo-map)
- [Install Guide](#install-guide)
  - [Prerequisites](#prerequisites)
  - [Dependencies](#dependencies)
  - [Download](#download)
  - [Build](#build)
  - [Installation and Configuration](#installation-and-configuration)
  - [Run](#run)
  - [Troubleshooting](#troubleshooting)

## Repo Map

```
redline-sim/
├── .github/workflows/          CI (lint, types, tests) and Deploy (every merge to main)
│
├── control-plane/              FastAPI server (Cloud Run): the main brain
│   ├── app/
│   │   ├── api/                REST routes, SSE event stream, authentication checks
│   │   ├── bus/                Event Bus (Observer pattern), event types, alert detector
│   │   ├── runner/             Scenario Runner: run lifecycle, run lock, production wiring
│   │   ├── scenarios/          Spec format, Factory pattern, curated spec YAML files
│   │   ├── faults/             Fault injectors (Strategy pattern), F1–F5
│   │   ├── decoys/             Decoy injectors, D1–D4
│   │   ├── commands/           Command base (execute/undo) and the approved fixes
│   │   ├── gate/               Approval Gate: the only path to the target app
│   │   ├── target/             Client for the target's admin API (plus a fake for tests)
│   │   ├── referee/            Answer key, scoring, decision grading, health probe
│   │   ├── llm/                OpenAI client, fake client, agent loop
│   │   ├── responders/         Responder tools, runbook, single agent, 3-agent team
│   │   ├── red_director/       Scenario generator and validator
│   │   ├── scribe/             Postmortem writer with citation checks
│   │   ├── benchmark/          Batch runner for comparing responders
│   │   └── db/                 SQLAlchemy models and session
│   ├── migrations/             Alembic migrations (PostgreSQL)
│   └── tests/                  Unit and integration tests
│
├── target-app/                 The breakable store (GCE VM)
│   ├── services/               Storefront, orders, inventory; common/ holds the shared
│   │                           fault knobs, admin API and telemetry sender
│   └── loadgen/                Fake shopper traffic
│
├── web/                        React + Vite single-page app (Firebase Hosting)
│   └── src/                    Screens, components, API client, SSE hook, auth
│
├── infra/                      One-time GCP setup script and VM boot files
├── tests/                      Repo-level API and end-to-end test scaffolds
├── tools/                      Agentic test-build workflow (developer tool, not the product)
├── docs/                       ADRs and diagrams
└── docker-compose.yml          The whole stack locally, except the web app
```

## Install Guide

How to build and run Redline Sim on your own machine, and how it's deployed to Google Cloud.

### Prerequisites

**Software**

| Tool                          | Version                                  | Used For                                                         |
| ----------------------------- | ---------------------------------------- | ---------------------------------------------------------------- |
| Git                           | any recent                               | Getting the code                                                 |
| Docker with Docker Compose v2 | Docker Desktop 4.x, or Docker Engine 24+ | Running the local stack                                          |
| Python                        | 3.12 or newer                            | Control plane and target app (outside Docker: tests, migrations) |
| uv                            | 0.5 or newer                             | Installing the Python dependencies from the lock files           |
| Node.js and npm               | Node 20.19+ or 22.12+ (CI uses 22)       | Building and serving the web app                                 |
| Google Cloud CLI (`gcloud`) | any recent                               | Deploying, and reading production logs (deploy only)             |
| GitHub CLI (`gh`)           | optional                                 | Setting the deploy workflow's repository variables               |

On Windows, run the shell commands in Git Bash or WSL. `infra/gcp/setup.sh` is a Bash script.

**Hardware (Local Stack)**

- 4 CPU cores and 8 GB of RAM. The stack runs 8 containers: two PostgreSQL databases, Redis, the
  control plane, three store services and the load generator.
- About 5 GB of free disk for the images and database volumes.
- x86-64 or ARM64 (Apple silicon works).
- Ports 8000 (control plane), 8001 (storefront) and 5173 (web app) free.

**Accounts**

- **Firebase project with Google sign-in**, for signing in to the web app. Without it, use
  [preview mode](#web-app-preview-mode-no-backend-no-sign-in-no-api-key), which needs no account.
- **OpenAI API key (optional)**, for the AI responders, the Red Director and the Scribe. Without a
  key, the Runbook responder still works and the AI options are greyed out.
- **GCP project with billing enabled (deploy only).** Cloud SQL and the VM bill while they exist.

### Dependencies

**Third-Party Services**

| Service                           | What For                                                                          | Local                      | Production                                                  |
| --------------------------------- | --------------------------------------------------------------------------------- | -------------------------- | ----------------------------------------------------------- |
| PostgreSQL 16                     | Runs, telemetry, scores, scenarios (control plane); orders and stock (target app) | Docker containers          | Cloud SQL (control plane), container on the VM (target app) |
| Redis 7                           | The store's product cache                                                         | Docker container           | Container on the VM                                         |
| OpenAI API (`gpt-5.6-luna`)     | AI responders, Red Director, Scribe                                               | Your key                   | Key in Secret Manager                                       |
| Firebase Authentication           | Google sign-in                                                                    | Your Firebase project      | Firebase in the GCP project                                 |
| Firebase Hosting                  | Serves the web app                                                                | Not used (Vite dev server) | `https://<project>.web.app`                               |
| Cloud Run                         | Runs the control plane                                                            | Not used                   | `control-plane` service                                   |
| Compute Engine                    | Runs the target app (the store)                                                   | Not used (Docker)          | `redline-target` VM                                       |
| Artifact Registry, Secret Manager | Images and secrets                                                                | Not used                   | Created by `infra/gcp/setup.sh`                           |

**Libraries** (installed by the build steps below; versions are pinned in the lock files)

- **Control plane** (`control-plane/pyproject.toml`, `uv.lock`): FastAPI, Uvicorn, SQLAlchemy 2,
  Alembic, psycopg 3, the OpenAI Python SDK, PyYAML, httpx2 and firebase-admin. Development: pytest,
  Ruff and mypy.
- **Target app** (`target-app/pyproject.toml`, `uv.lock`): FastAPI, Uvicorn, httpx, SQLAlchemy
  (asyncio) with asyncpg, redis-py and Pydantic 2.
- **Web app** (`web/package.json`, `package-lock.json`): React 19, React Router 7, the Firebase
  Auth SDK, openapi-fetch, Vite 7 and TypeScript 5.9.

### Download

```bash
git clone https://github.com/BMC-YK/redline-sim.git
cd redline-sim
```

To build a specific release instead of the latest code, check out its tag, e.g. `git checkout v2.0`.
`git tag` lists the releases.

### Build

**Local stack (control plane and target app).** Docker builds both images from their Dockerfiles:

```bash
docker compose build
```

**Web app:**

```bash
cd web
npm ci            # installs exactly what package-lock.json lists
npm run build     # type-checks, then writes the production build to web/dist/
```

**Python projects outside Docker** (for tests, migrations and type checks):

```bash
cd control-plane && uv sync --locked      # same for target-app/
```

**Checks CI runs on every pull request** (run these before opening one):

```bash
# control-plane/ and target-app/
uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest

# web/
npm test && npm run build
```

The control plane's integration tests need PostgreSQL and are skipped without it. To run them,
start one (`docker run -d --rm -p 55432:5432 -e POSTGRES_USER=redline -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=redline postgres:16`) and set `RUNNER_TEST_DATABASE_URL`, `TEST_DATABASE_URL`,
`TELEMETRY_TEST_DATABASE_URL` and `RL25_TEST_DATABASE_URL` to
`postgresql+psycopg://redline:pw@localhost:55432/redline` before `uv run pytest`.

### Installation and Configuration

#### Secrets and Configuration

All settings, secrets included, are **environment variables**. Nothing secret is committed:

- **Locally**, they live in two git-ignored files: `.env` at the repository root (read by Docker
  Compose) and `web/.env.local` (read by Vite). `.gitignore` excludes `.env`, `*.env`, `*.pem`
  and `*-key.json`. Only the `*.example` templates are committed, with empty values.
- **In GCP**, secrets live in **Secret Manager** and Cloud Run injects them as environment
  variables at start (`--set-secrets` in `.github/workflows/deploy.yml`). The VM reads its secrets
  from Secret Manager at boot (`infra/vm/startup.sh`). GitHub Actions signs in to GCP through
  **Workload Identity Federation**, so there are no service-account key files anywhere.
- Never paste a key into code, a commit message or a pull request. If one leaks, add a new
  version of the secret and disable the old one (`gcloud secrets versions disable`).

#### 1. Create `.env`

```bash
cp .env.example .env
```

Then edit `.env`:

| Variable                                                       | Required    | What to Put                                                                                                                     |
| -------------------------------------------------------------- | ----------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`      | Yes         | Any values. Use only letters, digits, `-`, `_` and `.`: they're pasted into a database URL.                               |
| `TELEMETRY_SERVICE_TOKEN`                                    | Yes         | A random string. The store sends telemetry with it and the control plane checks it. Generate one with `openssl rand -hex 32`. |
| `TARGET_ADMIN_TOKEN`                                         | Yes         | Another random string. The control plane uses it to switch faults and fixes on the store.                                       |
| `OPENAI_API_KEY`                                             | No          | Your OpenAI key. Leave empty to use only the Runbook responder.                                                                 |
| `OPENAI_RESPONDER_MODEL`, `RED_DIRECTOR_MODEL`             | With a key  | `gpt-5.6-luna`                                                                                                                |
| `LLM_MODEL_RATES`                                            | No          | USD per million tokens, so runs report their cost, e.g. `{"gpt-5.6-luna":{"input":0.20,"cached_input":0.02,"output":1.20}}`   |
| `LLM_REASONING_EFFORT`                                       | No          | `low` (what production uses). Empty sends nothing.                                                                            |
| `LLM_ATTEMPT_TIMEOUT_SECONDS`, `LLM_TOTAL_TIMEOUT_SECONDS` | No          | Defaults 45 and 90.                                                                                                             |
| `FIREBASE_PROJECT_ID`                                        | For sign-in | Your Firebase project ID. The control plane checks sign-in tokens against it.                                                   |

The control plane also accepts `AI_RESPONDERS_ENABLED` (default `true`), `CORS_ORIGINS` (only
needed when the web app is on another origin) and alert thresholds
(`CHECKOUT_ERROR_RATE_THRESHOLD`, `CHECKOUT_P95_LATENCY_THRESHOLD_MS`, `MEMORY_THRESHOLD_MB`).

#### 2. Set Up Google Sign-In (Skip for Preview Mode)

1. In the Firebase console, open your project, then **Authentication > Sign-in method**, and
   enable **Google**.
2. Under **Authentication > Settings > Authorized domains**, make sure `localhost` is listed.
3. Under **Project settings > General > Your apps**, add a web app and copy its configuration.
4. Create `web/.env.local` with those public values (they identify the project; they aren't
   secrets, but the file is still git-ignored):

   ```bash
   VITE_FIREBASE_API_KEY=...
   VITE_FIREBASE_AUTH_DOMAIN=<project-id>.firebaseapp.com
   VITE_FIREBASE_PROJECT_ID=<project-id>
   ```
5. Set `FIREBASE_PROJECT_ID` in `.env` to the same project ID.

#### 3. Start the Stack, Migrate and Load the Scenario Library

```bash
docker compose up -d --build
```

The control plane applies the database migrations (`alembic upgrade head`) every time it starts.
Load the curated scenarios once (it's safe to repeat):

```bash
docker compose exec control-plane python -m app.scenarios.curated
```

**Directories and volumes.** Nothing needs creating by hand. Docker keeps the databases in the
named volumes `pgdata` and `target-db-data`; `docker compose down -v` deletes them for a fresh
start. The web build goes to `web/dist/`. On the production VM, the deploy writes its files to
`/opt/redline/`.

### Run

#### Locally

1. Start the backend (if it isn't running): `docker compose up -d`.
   Check it: `curl localhost:8000/health` returns `{"status":"ok"}`.
2. Start the web app:

   ```bash
   cd web
   npm run dev
   ```
3. Open the URL Vite prints (normally [http://localhost:5173](http://localhost:5173)) and sign in with Google. Vite
   forwards `/api/*` to the control plane on port 8000 (`CONTROL_PLANE_URL` in
   `web/.env.local` changes that).
4. On the Launcher, pick a scenario and a responder, then **Start Drill**. The Scenario Runner
   starts the store's load generator and injects the fault itself.

Stop everything with `docker compose down`.

#### Web App Preview Mode (No Backend, No Sign-In, No API Key)

```bash
cd web
npm run dev:preview
```

This serves the Launcher, Live Console, Run History and Debrief with a scripted fake backend
(`web/dev/`). It's useful for trying the screens or working on the UI. Nothing is saved.

#### Deployment to GCP

Production runs entirely in one GCP project:

```
Browser ──> Firebase Hosting (web app)
   └──────> Cloud Run: control-plane ──> Cloud SQL (PostgreSQL)
                 │  └─────────────────> OpenAI API
                 └── VPC ──> Compute Engine VM: storefront, orders, inventory, loadgen, Redis, PostgreSQL
                                └── telemetry ──> Cloud Run /ingest
```

**Every merge to `main` deploys automatically** through `.github/workflows/deploy.yml`:

1. Builds the control-plane and target-app images and pushes them to Artifact Registry, tagged
   with the commit SHA.
2. Runs the Alembic migrations on Cloud SQL and imports the curated scenarios, as one-off Cloud
   Run jobs. Either failing stops the deploy.
3. Deploys the control plane to Cloud Run with its secrets from Secret Manager, then checks
   `/health`.
4. Copies the compose files to the VM over IAP SSH and starts the new target-app image.
5. Builds the web app against the Cloud Run URL and deploys it to Firebase Hosting.

**One-time setup of a new GCP project** (needs Owner, or Editor plus Project IAM Admin):

1. Create the project's resources. The script creates the APIs, Artifact Registry, Cloud SQL,
   the secrets (database URL and store tokens, random values), service accounts, Workload
   Identity Federation, firewall rules and the VM. It's safe to re-run.

   ```bash
   gcloud auth login
   PROJECT_ID=<your-project-id> ./infra/gcp/setup.sh
   ```
2. Add Firebase to the project and enable Google sign-in, as the script's closing message says:
   `npx firebase-tools projects:addfirebase <your-project-id>`. Authorize the
   `<project>.web.app` domain under Authentication.
3. Store the OpenAI key in Secret Manager. The script doesn't create this secret. Run this in
   your own terminal, so the key never appears in shell history or logs:

   ```bash
   gcloud secrets create openai-api-key --replication-policy=automatic
   read -rs KEY && printf '%s' "$KEY" | gcloud secrets versions add openai-api-key --data-file=- && unset KEY
   gcloud secrets add-iam-policy-binding openai-api-key \
     --member="serviceAccount:redline-runtime@<your-project-id>.iam.gserviceaccount.com" \
     --role=roles/secretmanager.secretAccessor
   ```
4. Set the GitHub repository variables the script prints (`GCP_PROJECT_ID`, `GCP_REGION`,
   `GCP_ZONE`, `GCP_WIF_PROVIDER`, `GCP_DEPLOYER_SA`, `GCP_RUNTIME_SA`, `CLOUD_SQL_CONNECTION`,
   `TARGET_VM_NAME`) with `gh variable set`. They aren't secrets. Until `GCP_PROJECT_ID` is set,
   the Deploy workflow skips every job.
5. Merge to `main`, or run **Actions > Deploy > Run workflow**.

**Rolling back:** open an older successful Deploy run in GitHub Actions and choose **Re-run all
jobs**. It redeploys that run's commit, whose images are still in Artifact Registry. A rollback
doesn't undo database migrations, so the older code must still work with the newer schema.

**Saving credits:** stop the VM between sessions
(`gcloud compute instances stop redline-target --zone us-east1-b`). Cloud SQL bills while the
instance exists.

### Troubleshooting

| Symptom                                                               | Cause and Fix                                                                                                                                                                                                                                                               |
| --------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `docker compose up` fails with `set POSTGRES_USER in .env`        | `.env` is missing or incomplete. Run `cp .env.example .env` and fill in the required values.                                                                                                                                                                            |
| The control plane exits with a database connection error              | The Postgres password contains `@ : / ? # %`, which break the database URL. Use letters, digits, `-`, `_` and `.` only, then `docker compose down -v && docker compose up -d`.                                                                                    |
| `port is already allocated`                                         | Something else uses 8000 or 8001. Stop it, or change the left-hand port in `docker-compose.yml`.                                                                                                                                                                          |
| The Launcher's scenario list is empty                                 | The curated scenarios weren't imported: `docker compose exec control-plane python -m app.scenarios.curated`.                                                                                                                                                              |
| Sign-In says "Sign-in is unavailable"                                 | `web/.env.local` is missing the `VITE_FIREBASE_*` values, or `FIREBASE_PROJECT_ID` isn't set in `.env` (restart the control plane after setting it). If the control plane still returns 503, give it Google credentials: `gcloud auth application-default login`. |
| Google sign-in pops up, then fails with `auth/unauthorized-domain`  | Add the host you're using (`localhost`, or the `.web.app` domain) under Firebase **Authentication > Settings > Authorized domains**.                                                                                                                              |
| Every API call returns 401                                            | The session expired. Sign out from the account menu and sign in again.                                                                                                                                                                                                      |
| Single Agent and 3-Agent Team are greyed out                          | No OpenAI key reached the control plane. Set `OPENAI_API_KEY` in `.env` (or the `openai-api-key` secret in GCP) and restart it. `AI_RESPONDERS_ENABLED=false` also hides them.                                                                                      |
| Generate says "Couldn't generate a valid scenario" or "took too long" | The Red Director failed validation 3 times or passed its 20 s limit. Try again. If it always fails, check `RED_DIRECTOR_MODEL` and the API key.                                                                                                                           |
| The Launcher says the environment is busy                             | Another run holds the run lock. Stop it from its Live Console, or use **Reset Environment**.                                                                                                                                                                          |
| A run sits in **Recovery Required**                             | The store didn't come back healthy after the run. Use **Reset Environment** on the Live Console. It reverts every fault and decoy and clears the run lock.                                                                                                            |
| The Debrief says "Writing the postmortem…"                           | The Scribe writes it after the run ends. It appears within about 2 minutes. It needs an OpenAI key.                                                                                                                                                                         |
| Runs fail at once in production, or the store looks down              | The target VM is stopped. Start it: `gcloud compute instances start redline-target --zone us-east1-b`.                                                                                                                                                                    |
| `npm run dev` fails with a Node version error                       | Use Node 20.19+ or 22.12+.                                                                                                                                                                                                                                                  |
| `uv sync --locked` fails                                            | `uv.lock` is out of date with `pyproject.toml`. Run `uv lock` and commit the updated lock file.                                                                                                                                                                       |
| The Deploy workflow skips every job                                   | `GCP_PROJECT_ID` isn't set as a repository variable. Finish one-time setup step 4.                                                                                                                                                                                        |
| The Deploy workflow fails at "Migrate and seed Cloud SQL"             | A migration or a curated spec is invalid. The job's log shows the Alembic or validation error. Fix it on `main` and the next deploy reruns.                                                                                                                               |
| Something fails in production and the UI doesn't say why              | Read the control plane's logs. Each LLM call, agent stop reason and responder outcome is logged: `gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="control-plane" AND jsonPayload.logger:*' --limit 50`                          |
