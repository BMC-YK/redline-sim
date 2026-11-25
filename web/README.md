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

## API types and build

With the control plane running on port 8000, run `npm run generate:api` from `web/` and commit the updated `src/api/schema.d.ts`. Run `npm run check:api` to check the generated types against the live OpenAPI schema. A clean `npm ci` and `npm run build` use the committed types and can run with the control plane offline.

Vite's development proxy is local only. A production host can forward `/api/*` to the control plane before rewriting page URLs to `index.html`. Alternatively, set `VITE_API_BASE_URL` at build time to a control-plane origin configured to allow the frontend via CORS.
