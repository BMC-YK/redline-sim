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

Once it's running, it logs a report every 5 s (`checkout ok=15 failed=0 ...`). Each service prints its telemetry events to stdout every 5 s.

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
| `TELEMETRY_URL` | all | unset → events go to stdout |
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

### Telemetry → control plane `POST /ingest`

Every 5 s each service sends the window since its last send to `TELEMETRY_URL`, in the control plane's `/ingest` format (`control-plane/app/bus/events.py`): **one event per POST**, with the header `Authorization: Bearer <SERVICE_TOKEN>`.

```json
{"run_id": 42, "service": "orders", "data": {"kind": "metric", "name": "request_count", "value": 15}}
{"run_id": 42, "service": "orders", "data": {"kind": "log", "level": "info", "message": "order d069... confirmed: total 3298 cents"}}
```

- **Only during a run.** `run_id` is the integer last set with `PUT /admin/run-context`. While no run is set, nothing is sent.
- `service`: `storefront`, `orders`, or `inventory`.
- **Metrics:** five per window, sent first, covering only the window since the previous send. A window with no requests sends no metrics.
  - `checkout_error_rate`: `error_count / request_count`, a fraction from 0 to 1.
  - `checkout_p95_latency_ms`: the nearest-rank p95 of request latency in the window.
  - `request_count`: requests that are not `/health` or `/admin/*`.
  - `error_count`: responses with status ≥ 500, plus unhandled exceptions. A 4xx such as a 409 out-of-stock is a business outcome, not an error.
  - `memory_mb`: the process's resident memory (VmRSS) at send time.
- **Logs:** the service's log records at INFO and above from the window, oldest first, with lowercase levels (`info`, `warning`, `error`) and messages cut to 1,000 characters. At most 20 per window; when there are more, WARNING and above go first and INFO fills the rest. The sender's own failure warnings are never sent.
- **Delivery** is fire-and-forget: a 2 s timeout per POST, no retries. A failure logs a warning and drops the rest of the window, so `/ingest` may see gaps. A metric that `/ingest` rejects with 422 is skipped silently and the window continues.
- **No `TELEMETRY_URL`:** the same events are written to stdout, one JSON line each, whether or not a run is set (`run_id` is `null` outside a run). Logs go to stderr, so stdout carries nothing but events.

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
| `GET` | `/admin/run-context` | | `{"run_id": int or null}` |
| `PUT` | `/admin/run-context` | `{"run_id": int}` | `{"run_id": int}` (idempotent) |
| `DELETE` | `/admin/run-context` | | `{"run_id": null}` (idempotent) |

`run_id` is the control plane's run id, an integer from 1 to 2147483647; anything else gets **422**.

The run context is stored per service, in the file named by `RUN_CONTEXT_PATH` on the `knob-state` volume, so it survives a crash or restart. Set it on all three services at the start of a run, and clear it at the end.

Before the run id changes (`PUT` with a different id, or `DELETE`), the service first sends its pending telemetry window under the old id, so the end of one run is never reported under the next run or dropped. The call can therefore take up to a few seconds.

### Load control (load generator, port 8090)

The store sits idle outside runs (`LOADGEN_PAUSED=true` in compose). The control plane's Runner:

- **at run start:** set the run context on all three services, then `POST :8090/resume` with `X-Admin-Token: <ADMIN_TOKEN>`.
- **at run end, in this order:**
  1. `POST :8090/pause` with `X-Admin-Token: <ADMIN_TOKEN>`. This stops *new* requests only.
  2. Poll `GET :8090/status` until `in_flight` is 0, for at most 15 s. Each request gives up after `LOADGEN_TIMEOUT_S` (15 s), so waiting longer never helps.
  3. Clear the run context on all three services (`DELETE /admin/run-context`). This flushes their last telemetry under the finished run.

`/pause` and `/resume` return the status below. A missing or wrong token gets 401, as on `/admin/*`.

`GET :8090/status` is open: `{"paused": bool, "rate": float, "in_flight": int, "totals": {"checkout": {"ok": n, "http_503": n, ...}, "products": {...}}}`. Outcome keys are `ok`, `out_of_stock`, `http_<code>`, `timeout`, and `connection_error`.

## Known limitations

- **Stock can drift after an inventory timeout.** When orders stops waiting for `/reserve` (a timeout, or a connection error after the request was sent), it marks the order `failed`, but inventory may still commit the stock decrement afterwards. Reservations aren't recorded per order and there's no release endpoint, so that stock stays reserved. This happens most during F4 (slow dependency). It's accepted because it's harmless in Redline: each product starts with 1,000,000 units, nothing in Redline reads or checks stock consistency between orders and inventory, and a release step would conflict with F4's fix, `enable_orders_timeout_fallback`, which accepts timed-out orders as `pending_reservation` instead of failing them.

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
