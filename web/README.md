# Redline Sim web console

The React and TypeScript SPA opens on Launcher and checks whether the control plane is reachable. It also routes to Sign-In, Run History, Live Console, Debrief, and Benchmark.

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

Open the URL printed by Vite. Launcher calls `GET /api/health`. The development proxy forwards it to `GET /health` on port 8000. Stop the control plane to see the failure state, then restart it and choose Retry.

### Launcher preview

From `web/`, run `npm run dev:preview` to try the Launcher without a control plane. This opt-in Vite development mode serves fixture scenarios and simulates Start and Reset on the same origin, regardless of `VITE_API_BASE_URL`. Normal development uses the backend proxy. Production builds and `vite preview` serve no Launcher fixtures.

## API types and build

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

The Launcher uses the following provisional contract while the backend routes are being implemented:

| Request | Expected data |
| --- | --- |
| `GET /scenarios` | A JSON array with positive integer `id`, string `title`, and `difficulty` of `easy`, `medium`, or `hard`. |
| `POST /runs` | Sends `spec_id`, `responder`, `mode: "training"`, `approval_policy: "manual"`, and an integer `seed`. Expects a JSON object with a positive integer `id`. |
| `POST /environment/reset` | Sends an empty request and expects `204 No Content` to confirm completion. |

The shell's local control plane currently implements `/health`. Once the routes are in OpenAPI, regenerate the schema, confirm the Firebase authentication requirements and reset completion semantics, and verify all three calls against the backend. The server should omit answer keys from the scenario list.

With the control plane running on port 8000, run `npm run generate:api` from `web/` and commit the updated `src/api/schema.d.ts`. Run `npm run check:api` to check the generated types against the live OpenAPI schema. A clean `npm ci` and `npm run build` use the committed types and can run with the control plane offline.

Vite's development proxy is local only. A production host can forward `/api/*` to the control plane before rewriting page URLs to `index.html`. Alternatively, set `VITE_API_BASE_URL` at build time to a control-plane origin configured to allow the frontend via CORS.
