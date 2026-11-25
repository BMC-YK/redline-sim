# target-app

The small online store that gets broken on purpose. It runs on the GCE VM.

Three FastAPI services (storefront, orders, inventory) share one image and use Redis + their own Postgres, so a checkout request passes through all three. A load generator sends steady fake shopper traffic during runs.

The services and the load generator are hand-written. `services/common/` holds the code they share: the private token-protected admin API that only the control plane calls, the telemetry sender that posts logs and metrics to the control plane every 5 seconds, health checks, and logging. In phase 2 it will also hold the dormant fault knobs.

## Run it

```bash
docker compose -f target-app/docker-compose.vm.yml up --build
```

This starts `target-db` (Postgres 16), `redis`, `inventory`, `orders`, `storefront` and `loadgen`. Published ports: storefront `8001`, orders `8002`, inventory `8003`, loadgen control `8090`.

The load generator **starts paused**. To send traffic:

```bash
curl -X POST localhost:8090/resume -H "X-Admin-Token: dev-admin-token"
```

Once it's running, it logs a report every 5 s (`checkout ok=15 failed=0 ...`). Each service prints a telemetry batch to stdout every 5 s.

On the VM, `.github/workflows/deploy.yml` runs this same compose file with `infra/vm/docker-compose.deploy.yml` layered on top. The overlay swaps in the image from Artifact Registry. On the VM, `TELEMETRY_URL` comes from the deploy workflow, and `ADMIN_TOKEN`, `SERVICE_TOKEN` and `TARGET_DB_PASSWORD` come from Secret Manager via `infra/vm/startup.sh`. Keep the service names and env var names in sync with those files.

All three services and the load generator run from **one image** (`Dockerfile`). The container command picks the app: `uvicorn services.<name>.main:app` or `python -m loadgen.loadgen`.

## Services and endpoints

A checkout goes `POST /checkout` (storefront) → `POST /orders` (orders) → `POST /reserve` (inventory).

| Service | Endpoint | Notes |
|---|---|---|
| storefront | `GET /products` | Cached in Redis (`PRODUCTS_CACHE_TTL_S`, default 10 s). Header `X-Cache: hit` or `miss`. If Redis is down, falls back to inventory. |
| storefront | `POST /checkout` `{"items": [{"sku", "qty"}], "customer_id"?}` | Relays the orders response and status code. `504` on orders timeout, `502` if orders is unreachable. |
| orders | `POST /orders` (same body) | Saves the order as `pending`, reserves stock, then marks it `confirmed` (201). Inventory 409/404 → `rejected` (same code). Inventory timeout → `failed` (504). Inventory error → `failed` (502). Database error → 503. |
| orders | `GET /orders/{id}` | 404 if unknown. |
| inventory | `GET /products` | `[{"sku", "name", "price_cents", "stock"}]` |
| inventory | `GET /stock/{sku}` | `{"sku", "stock"}`, 404 if unknown. |
| inventory | `POST /reserve` `{"order_id"?, "items": [{"sku", "qty"}]}` | All-or-nothing in one transaction. Returns `{"order_id", "items": [{"sku", "name", "qty", "unit_price_cents"}], "total_cents"}`. Out of stock → **409** `{"detail": {"error": "out_of_stock", "sku", "requested", "available"}}`. Unknown sku → 404. Stock never goes negative (guarded `UPDATE` plus a `CHECK` constraint). |
| all | `GET /health` | See *Contracts*. |
| all | `/admin/*` | Private, token protected. See *Contracts*. |

Each line's `qty` is 1–100, with up to 20 lines per request.

Data: the target app has its own Postgres (`redline_target`), separate from the control plane's. Tables are created at startup with `create_all`. Inventory seeds 10 products, `SKU-1001` … `SKU-1010`, with 1,000,000 stock each. At 3 checkouts/s that lasts far longer than a day. It also seeds **`SKU-1099`, which always has stock 0**, so the 409 path can be tested against a live stack. The load generator never orders it. Seeding runs only on an empty `products` table, so run `docker compose ... down -v` to reseed.

## Configuration

Every setting comes from an env var. An empty value means "use the default".

| Variable | Used by | Default |
|---|---|---|
| `ADMIN_TOKEN` | all services, loadgen | unset → admin API and loadgen pause/resume reject everything (compose: `dev-admin-token`) |
| `SERVICE_TOKEN` | all | `""` (compose: `dev-service-token`) |
| `TELEMETRY_URL` | all | unset → batches go to stdout |
| `RUN_CONTEXT_PATH` | all | unset → in memory only (compose: `/var/lib/redline/<service>-run-context.json` on the `knob-state` volume) |
| `DATABASE_URL` | orders, inventory | `postgresql+asyncpg://redline:redline@target-db:5432/redline_target` |
| `REDIS_URL` | storefront | `redis://redis:6379/0` |
| `ORDERS_URL` / `ORDERS_TIMEOUT_S` | storefront | `http://orders:8000` / `10` |
| `INVENTORY_URL` | storefront, orders | `http://inventory:8000` |
| `INVENTORY_TIMEOUT_S` | storefront / orders | `3` / `5` |
| `PRODUCTS_CACHE_TTL_S` | storefront | `10` |
| `STOREFRONT_URL` | loadgen | `http://storefront:8000` |
| `LOADGEN_RATE` | loadgen | `3` checkouts/s (plus one `GET /products` per three checkouts) |
| `LOADGEN_PAUSED` | loadgen | `false` (compose: `true`) |
| `LOADGEN_TIMEOUT_S` | loadgen | `15` |

## Contracts

### Telemetry batch → control plane `POST /ingest`

> **Known mismatch:** the control plane's `/ingest` (on `main`) expects a different contract: an `Authorization: Bearer` token, one event per POST, an integer `run_id`, and only the metrics `checkout_error_rate` and `checkout_p95_latency_ms`. See `control-plane/app/bus/events.py`. Until the sender below is adapted, batches sent to a real `/ingest` are rejected and dropped. The stdout fallback is unaffected.

Each service sends one batch every 5 s to `TELEMETRY_URL` with the header `X-Service-Token: <SERVICE_TOKEN>`, as a JSON body:

```json
{
  "run_id": "uuid-or-null",
  "service": "orders",
  "sent_at": "2026-11-25T02:59:15.419940+00:00",
  "metrics": {"request_count": 15, "error_count": 0, "error_rate": 0.0, "p95_latency_ms": 38.09, "memory_mb": 87.89},
  "logs": [{"recorded_at": "2026-11-25T02:59:10.426055+00:00", "level": "INFO", "message": "order d069... confirmed: total 3298 cents"}]
}
```

- `run_id`: whatever was last set with `PUT /admin/run-context`, otherwise `null`. It is an opaque string (1–128 chars). The control plane sends UUIDs.
- `service`: `storefront`, `orders`, or `inventory`.
- Timestamps are ISO-8601 with a UTC offset.
- `metrics` covers only the window since the previous batch:
  - `request_count` counts requests that are not `/health` or `/admin/*`.
  - `error_count` counts responses with status ≥ 500, plus unhandled exceptions. A 4xx such as a 409 out-of-stock is a business outcome, not an error.
  - `error_rate` is `error_count / request_count`, or 0.0 when there were no requests.
  - `p95_latency_ms` is the nearest-rank p95 of request latency in the window, or 0.0.
  - `memory_mb` is the process's resident memory (VmRSS) at send time.
- `logs`: the service's log records at INFO and above from the window, oldest first. At most 500 per batch; when there are more, the oldest are dropped.
- Delivery is fire-and-forget: a 2 s timeout, no retries. A failure logs a warning and drops the batch, so `/ingest` may see gaps. Any 2xx counts as accepted. If `TELEMETRY_URL` is unset, the same JSON is written to stdout, one batch per line. Logs go to stderr, so stdout carries nothing but batches.

### `GET /health` (all services)

Always HTTP **200** while the process can answer, so Docker's health check measures liveness. Dependency health is in the body:

```json
{"service": "orders", "status": "degraded", "dependencies": {"postgres": true, "inventory": false}}
```

- Each service checks only its **direct** dependencies, with no cascading:
  - storefront → `redis`, `orders`, `inventory`
  - orders → `postgres`, `inventory`
  - inventory → `postgres`
- A downstream service counts as up if its `/health` answers HTTP 200 within 3 s. Its own dependencies are not considered. The Postgres and Redis checks time out after 2 s.
- `status` is `"ok"` only if every dependency is `true`. The control plane's recovery probe should check each service itself.

### Admin API (all services)

Every request needs `X-Admin-Token: <ADMIN_TOKEN>`. A missing or wrong token gets **401**, and so does every request if `ADMIN_TOKEN` is unset.

| Method | Path | Body | Response |
|---|---|---|---|
| `GET` | `/admin/run-context` | | `{"run_id": str or null}` |
| `PUT` | `/admin/run-context` | `{"run_id": str}` | `{"run_id": str}` (idempotent) |
| `DELETE` | `/admin/run-context` | | `{"run_id": null}` (idempotent) |

The run context is stored per service, in the file named by `RUN_CONTEXT_PATH` on the `knob-state` volume, so it survives a crash or restart. Set it on all three services at the start of a run, and clear it at the end.

### Load control (load generator, port 8090)

The store sits idle outside runs (`LOADGEN_PAUSED=true` in compose). The control plane's Runner:

- **at run start:** `POST :8090/resume` with `X-Admin-Token: <ADMIN_TOKEN>`
- **at run end:** `POST :8090/pause` with `X-Admin-Token: <ADMIN_TOKEN>`

Both return the status below. A missing or wrong token gets 401, as on `/admin/*`.

`GET :8090/status` is open: `{"paused": bool, "rate": float, "in_flight": int, "totals": {"checkout": {"ok": n, "http_503": n, ...}, "products": {...}}}`. Outcome keys are `ok`, `out_of_stock`, `http_<code>`, `timeout`, and `connection_error`.

## Logs

Logs are JSON lines on stderr: `{"ts", "level", "service", "logger", "message", "exc_info"?}`. Failures are written so a responder can diagnose them from the message alone, for example:

- `orders: database error on POST /orders: connection refused: ...`
- `... QueuePool limit reached: QueuePool limit of size 1 overflow 0 reached, connection timed out ...`
- `... database timeout`
- `timeout calling inventory /reserve after 5.0s for order <id>`
- `checkout failed: orders returned HTTP 503: database unavailable`
- `redis unavailable reading product cache, falling back to inventory: ...`

## Tests

Unit tests run in-process: the real apps and lifespans, wired together with `httpx.ASGITransport`, using SQLite (aiosqlite) and fakeredis. No containers are needed. Dependencies are managed with [uv](https://docs.astral.sh/uv/) (`uv.lock`); ruff, mypy and pytest settings live in `pyproject.toml`. These are the same checks CI runs. From `target-app/`:

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy .
uv run pytest
```

After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`.

Smoke tests run against a live compose stack. They resume the load generator briefly and pause it again:

```bash
docker compose -f target-app/docker-compose.vm.yml up --build -d
cd target-app && REDLINE_SMOKE=1 uv run pytest -m smoke
```
