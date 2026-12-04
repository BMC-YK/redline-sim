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

From `web/`, run `npm run dev:preview` to try the Launcher without a control plane or sign-in. This opt-in Vite development mode skips the sign-in requirement, serves fixture scenarios, and simulates Start and Reset on the same origin, regardless of `VITE_API_BASE_URL`. Normal development uses the backend proxy. Production builds and `vite preview` serve no Launcher fixtures.

## API types and build

### Timers and budget bars

Live Console polls the owner-scoped `GET /runs/{run_id}/progress` endpoint once
per second, separately from the existing telemetry SSE stream. Timers tick every
250 ms using server time plus monotonic elapsed browser time, avoiding browser
wall-clock skew. Errors retain the last snapshot and show a stale-data message.

Both timers measure from `Run.started_at`. Detection uses the recorded score's
TTD if available, otherwise the first saved alert threshold crossing. Mitigation
uses the scored TTM if available, otherwise the Referee's execution cutoff only
when recovery was confirmed before restoration. This is the recorded confirmation
boundary, not an exact inferred recovery instant. Cleanup completion and a mere
approved/executed command never count as mitigation. Completed values freeze;
unconfirmed timers freeze at execution end with “Ended without confirmation”.
Before timestamps are available they show “Pending start”. Polling continues so
late scoring can replace provisional durations with final scores.

Execution time uses the actual reservation deadline minus run start as its cap,
and freezes at the Referee cutoff (or run end). The mounted view retains a known
time cap when cleanup releases the reservation. Historical runs without a stored
deadline show “cap unavailable”. No default five-minute cap is guessed.

Tool usage uses the scored count or recorded tool steps, excluding loop journal
bookkeeping. Cost uses scored USD or the sum of recorded step costs and is labelled
as a recorded estimate: absent pricing and unreported retries may be excluded.
No steps/score means usage is unavailable, not zero. Tool-call caps are saved when
the run starts: the default single-agent/runbook limit is 10; the multi-agent
team allows 26 across its triage and three investigation/remediation cycles.
Configured responder overrides are reflected in the saved cap; an explicitly
unlimited responder returns null. USD cost remains a recorded estimate with no
configured cap (`cost_cap_usd` is null), not OpenAI account credits.

Bars clamp only their fill to 0–100%; usage labels retain overshoot. Warning starts
at 75%, critical at 90%, and capped at 100%. A zero cap is treated as already
reached; missing/nonfinite/negative values show unavailable progress. Progressbars
expose accessible names and value text, omitting `aria-valuenow` for unknown usage
or caps. Text labels accompany warning colors, and panels stack on narrow screens.

No frontend test runner, linter, or formatter is configured. Verification uses
`npm run typecheck` and `npm run build`; no dependencies were added.

### Evidence Card approvals

Live Console polls the owner-scoped `GET /actions?run_id=...` endpoint once per
second for pending approvals. The current SSE stream carries telemetry and alerts,
not actions; polling keeps approvals separate from the telemetry replay cursor.
The oldest pending action opens automatically. Close/Escape dismisses the modal
without deciding; use “Review pending action” to reopen it. Multiple approvals
are shown in creation order and retain their original deadlines.

The card displays the command, exact settings, risk, reasoning, and clickable
citations. Citations preview the matching telemetry or alert in the current
100-event buffer; older references load from the owner-scoped saved-run endpoint
and are cached in the card, with loading, not-found, and retry states. The
Agent Timeline component is currently a placeholder, so no timeline contract is
invented. The native modal dialog traps focus and restores it on close.

The countdown uses the server's deadline (20 seconds by default), or creation time
plus 20 seconds, falling back to 20 seconds on first display if neither is usable.
It never restarts on polling updates. Expiry disables decisions; the next successful
poll removes expired/nonpending actions. The Gate remains authoritative about expiry.
Client/server clocks should be synchronized. APPROVE/DENY sends the generated
`DecisionIn` contract `{ verdict: "approve" | "deny", reason: string | null }`
to `POST /actions/{action_id}/decision` with the existing bearer session. Success
displays the returned action status, which may be `failed` even after approval.
404/409 dismiss stale actions; other errors remain inline. Polling failure disables
submission until status refresh succeeds. Timed-out requests may have reached the
server; subsequent polls reconcile status, and the Gate rejects repeated decisions.

There is no frontend test runner, linter, or formatter configured in package.json.
Verification uses `npm run typecheck` and `npm run build`. No dependencies were added.

Every Launcher request sends the Firebase ID token as a bearer token:

| Request | Expected data |
| --- | --- |
| `GET /scenarios` | A JSON array with positive integer `id`, string `title`, and `difficulty` of `easy`, `medium`, or `hard`. |
| `POST /runs` | Sends `spec_id`, `responder`, `mode: "training"`, `approval_policy: "manual"`, and an integer `seed`. Expects a JSON object with a positive integer `id`. On `409`, the Launcher asks `GET /runs/active` and reopens the user's own active run if there is one. |
| `GET /runs/active` | Checked on load, then every few seconds while a run is active. While the user has an active run, the Launcher shows it with **Open** and **Stop run** and disables Start and Reset. This guard is temporary, until the Live Console redesign locks navigation during a run. |
| `POST /runs/{run_id}/stop` | Sent by **Stop run**. The run stays active while it cleans up. |
| `POST /environment/reset` | Sends an empty request and expects `204 No Content` to confirm completion. |

With the control plane running on port 8000, run `npm run generate:api` from `web/` and commit the updated `src/api/schema.d.ts`. Run `npm run check:api` to check the generated types against the live OpenAPI schema. A clean `npm ci` and `npm run build` use the committed types and can run with the control plane offline.

Vite's development proxy is local only. A production host can forward `/api/*` to the control plane before rewriting page URLs to `index.html`. Alternatively, set `VITE_API_BASE_URL` at build time to a control-plane origin configured to allow the frontend via CORS.
