# Redline Sim web console

The React and TypeScript SPA opens on the Launcher and also routes to Run History, Live Console, Debrief, and Benchmark. Every page except Sign-In requires Google sign-in: signed-out visitors are sent to Sign-In, which returns them to the page they asked for. Screens after the Launcher, and the Firebase SDK, load as separate chunks.

The Launcher and Sign-In follow the Figma design (`docs/Redline Figma UI.zip`). Its tokens and styles live in `src/theme.css` and apply under the `.ds` class, so screens not yet redesigned keep their old styles from `src/styles.css`.

## Local development

Use Python 3.12 or newer and Node.js 20.19+ or 22.12+.

From the repository root, install the control plane's runtime dependencies in an active Python virtual environment and start the server:

```sh
python -m pip install fastapi "uvicorn[standard]"
python -m uvicorn app.main:app --app-dir control-plane --port 8000
```

In a second terminal, start Vite:

```sh
cd web
npm ci
npm run dev
```

Open the URL printed by Vite. The development proxy forwards `/api/*` to the control plane on port 8000. Without the Firebase settings below, the app shows Sign-In with "Sign-in is unavailable".

### Google sign-in

Enable the Google sign-in provider in Firebase Authentication and authorize the web host you use
(`localhost` for local development). Add the public Firebase web configuration to `web/.env.local`
as `VITE_FIREBASE_API_KEY`, `VITE_FIREBASE_AUTH_DOMAIN`, and `VITE_FIREBASE_PROJECT_ID`.
Run the local control plane with `FIREBASE_PROJECT_ID` set to that same project and Application
Default Credentials available to the server process. Open the app, which redirects to Sign-In,
and use **Continue with Google**. Sign out from the account menu in the top bar.

The deployed frontend reads Firebase Hosting's same-origin `/__/firebase/init.json`. The Cloud
Run workflow supplies the project ID and Cloud Run provides credentials through its service
account. Enable the Google provider and confirm the Hosting domain is authorized before
testing production sign-in.

### Launcher preview

From `web/`, run `npm run dev:preview` to try the Launcher and Live Console without a control plane, sign-in or OpenAI credits. This opt-in Vite development mode skips the sign-in requirement and serves a scripted fake backend (`dev/launcherPreview.ts`) on the same origin, regardless of `VITE_API_BASE_URL`: fixture scenarios, Reset, and a simulated run with a 10-second healthy lead-in, an alert, agent steps for the chosen responder, an approval that counts down (approve, deny or let it time out), recovery and Stop. Run History lists seven sample past runs (`dev/previewHistory.ts`) plus any run finished in the preview. Normal development uses the backend proxy. Production builds and `vite preview` serve no Launcher fixtures.

## API types and build

### Live Console

The console follows the Figma design: service health on the left, the incident activity feed in
the middle, and approvals on the right.

- **Live stream.** `GET /runs/{run_id}/events` carries telemetry, alerts, agent steps
  (`agent-step`) and gate events (`gate`: an agent's proposed fix and the decision on it).
  Reconnects resume from the last frame's ID. Metrics update the service panel and its
  sparklines; everything else goes to the feed. Each service sends its metrics once a second as
  separate events; the console groups each send into one reading (memory closes it), so a
  sparkline point never mixes one second's metrics with the next. A service with no requests in
  the last 5 s reads No Traffic.
- **Service health.** Latency, error rate and memory per service. The label and color come from
  the worst reading against its alert threshold (`alert_thresholds` on `GET /runs/{run_id}`):
  Healthy below 75%, Warning from 75%, Critical at or above the threshold. Each label has one
  color (green, amber, red); a change animates between them through a registered `--tone`
  custom property, so it glides but always settles on the label's color.
- **Feed.** Newest first, with All, Alerts, Agents, Tools, Gate and Logs tabs. Each tool call's
  request and result show as one item. Log lines only show on the Logs tab, with repeats grouped
  ("× 12"). The feed shows the latest 150 items of the current tab.
  Live events enter one at a time, 250 ms apart, and never fall more than about 2 s behind;
  replayed history (after a refresh or reconnect) and metrics are never delayed.
- **Agents row.** One bar per team role, or one bar for the single agent or the runbook bot. The
  agent with the latest step is Working, or Waiting on You while its fix is pending. Agents that
  worked earlier are Done. Once the run is resolved or stopped, every bar is Idle, except the
  runbook bot, which reads Done from the moment its fix executes.
- **Response metrics.** `GET /runs/{run_id}/progress` is polled each second; the clock ticks from
  server time plus monotonic browser time. Elapsed time counts from the run start against the
  5-minute cap. Time to detect and time to mitigate count from fault injection (`injected_at`),
  after the 10-second healthy lead-in. Tool calls and LLM cost are hidden for the runbook bot.
- **Approvals.** `GET /actions?run_id=` is polled each second. The panel shows the command, risk,
  reasoning, cited evidence and a 20-second countdown ring. Clicking a cited event opens a small
  popup at the pointer, loading older events from the saved run if needed. Deny takes an optional
  reason, which is sent to the agents. Runbook runs are approved automatically, so no card shows.
  A fix still waiting when the run ends is cancelled; the panel says so. Fixes that fail on the
  target are not shown (the service panel shows the real health) but stay saved for the Debrief.
- **Stop Run** asks for confirmation first ("End this drill?"); Escape or Keep Running cancels.
- **Diagnosis.** A structured pick (which service, what failed). It is not saved yet.
- **Navigation lock.** While the user has an active run (`GET /runs/active`, checked on every
  navigation and every 3 seconds), every page redirects to its console and the top bar shows
  "Run in progress · navigation locked". The console offers **Open debrief** once the
  environment is released. If cleanup fails (phase `recovery_required`), the lock would
  otherwise keep the user away from the Launcher's Reset, so the console swaps Stop Run for
  **Reset Environment** (`POST /environment/reset`), which ends the run and frees the
  environment.

Pure display logic lives in `src/console/consoleModel.ts`, tested with
`npm test`. Verification also uses `npm run typecheck` and `npm run build`.

Every Launcher request sends the Firebase ID token as a bearer token:

| Request | Expected data |
| --- | --- |
| `GET /scenarios` | A JSON array with positive integer `id`, string `title`, and `difficulty` of `easy`, `medium`, or `hard`. |
| `POST /runs` | Sends `spec_id`, `responder`, `mode: "training"`, `approval_policy: "manual"`, and an integer `seed`. Expects a JSON object with a positive integer `id`. On `409`, the Launcher asks `GET /runs/active` and reopens the user's own active run if there is one. |
| `GET /runs/responders` | The responders this deployment can run. Others are shown as unavailable ("needs an OpenAI key") and can't be chosen. |
| `POST /environment/reset` | Sends an empty request and expects `204 No Content` to confirm completion. |

With the control plane running on port 8000, run `npm run generate:api` from `web/` and commit the updated `src/api/schema.d.ts`. Run `npm run check:api` to check the generated types against the live OpenAPI schema. A clean `npm ci` and `npm run build` use the committed types and can run with the control plane offline.

Vite's development proxy is local only. A production host can forward `/api/*` to the control plane before rewriting page URLs to `index.html`. Alternatively, set `VITE_API_BASE_URL` at build time to a control-plane origin configured to allow the frontend via CORS.

### Run History

`GET /runs` lists the signed-in user's finished runs, newest first, 25 per page: date, scenario,
level, responder, mode, outcome, the responder's score and the trainee's score (training runs
only; a runbook run has no approvals to grade, so it shows "—"). The mode buttons and the scenario
and responder dropdowns filter the list. The summary cards and the mode counts come from the
response's `summary` and always cover all of the user's finished runs. Each row opens its Debrief.
Display names (responders, outcomes, modes, levels) live in `src/labels.ts`.
