# target-app

The small online store that gets broken on purpose. It runs on the GCE VM.

Three FastAPI services (storefront, orders, inventory) share one image and use Redis + their own Postgres, so a checkout request passes through all three. A load generator sends steady fake shopper traffic during runs.

The services and the load generator are hand-written. `services/common/` holds the code they share: the private token-protected admin API that only the control plane calls, the telemetry sender that posts logs and metrics to the control plane every second, health checks, and logging. In phase 2 it will also hold the dormant fault knobs.

## Run it

```bash
docker compose -f target-app/docker-compose.vm.yml up --build
```

This starts `target-db` (Postgres 16), `redis`, `inventory`, `orders`, `storefront` and `loadgen`. Published ports: storefront `8001`, orders `8002`, inventory `8003`, loadgen control `8090`.

The load generator **starts paused**. To send traffic:

```bash
curl -X POST localhost:8090/resume -H "X-Admin-Token: dev-admin-token"
```

Once it's running, it logs a report every 5 s (`checkout ok=15 failed=0 ...`). Each service prints its telemetry events to stdout every second.

On the VM, `.github/workflows/deploy.yml` runs this same compose file with `infra/vm/docker-compose.deploy.yml` layered on top. The overlay swaps in the image from Artifact Registry. On the VM, `TELEMETRY_URL` comes from the deploy workflow, and `ADMIN_TOKEN`, `SERVICE_TOKEN` and `TARGET_DB_PASSWORD` come from Secret Manager via `infra/vm/startup.sh`. Keep the service names and env var names in sync with those files.

All three services and the load generator run from **one image** (`Dockerfile`). The container command picks the app: `uvicorn services.<name>.main:app` or `python -m loadgen.loadgen`.

## Services and endpoints

A checkout goes `POST /checkout` (storefront) → `POST /orders` (orders) → `POST /reserve` (inventory).

| Service | Endpoint | Notes |
|---|---|---|
| storefront | `GET /products` | Cached in Redis (`PRODUCTS_CACHE_TTL_S`, default 10 s). Header `X-Cache: hit` or `miss`. If Redis is down, falls back to inventory. |
| storefront | `GET /catalog` | The same catalog, always from inventory (no cache). Outside the checkout path; D3 slows it. |
| storefront | `POST /checkout` `{"items": [{"sku", "qty"}], "customer_id"?}` | Checks every sku against the (cached) catalog first: unknown → **404** `{"detail": {"error": "unknown_sku", "sku"}}`. If the catalog can't be loaded, orders and inventory still check. Then relays the orders response and status code. `504` on orders timeout, `502` if orders is unreachable. |
| orders | `POST /orders` (same body) | Saves the order as `pending`, reserves stock, then marks it `confirmed` (201). Inventory 409/404 → `rejected` (same code). Inventory timeout → `failed` (504), or `pending_reservation` (**202**) while `enable_orders_timeout_fallback` is on. Inventory error → `failed` (502). Database error → 503. |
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
| `KNOB_STATE_PATH` | all | unset → in memory only (compose: `/var/lib/redline/<service>-knobs.json` on the `knob-state` volume) |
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

Every second each service sends its metrics over the last 5 s of the current run's requests (a rolling window, so values stay steady at a few checkouts a second), plus the log lines since its last send, to `TELEMETRY_URL`, in the control plane's `/ingest` format (`control-plane/app/bus/events.py`): **one event per POST**, with the header `Authorization: Bearer <SERVICE_TOKEN>`.

```json
{"run_id": 42, "service": "orders", "data": {"kind": "metric", "name": "request_count", "value": 15}}
{"run_id": 42, "service": "orders", "data": {"kind": "log", "level": "warning", "message": "slow response on POST /orders: 2512 ms"}}
```

- **Only during a run.** `run_id` is the integer last set with `PUT /admin/run-context`. While no run is set, nothing is sent.
- `service`: `storefront`, `orders`, or `inventory`.
- **Metrics:** sent first, covering only the window since the previous send.
  - `checkout_error_rate` and `checkout_p95_latency_ms` cover only the service's own checkout step: storefront `POST /checkout`, orders `POST /orders`, inventory `POST /reserve`. They're sent when that step had requests in the window. The error rate is a fraction from 0 to 1; the latency is the nearest-rank p95.
  - `request_count`, `error_count` and `memory_mb` are sent every second during a run (counts of 0
    when no requests came in, so a service whose traffic stops still reports). Outside a run they
    are sent only when the window had any requests.
  - `request_count`: requests that are not `/health` or `/admin/*`.
  - `error_count`: responses with status ≥ 500, plus unhandled exceptions. A 4xx such as a 409 out-of-stock is a business outcome, not an error.
  - `memory_mb`: the process's resident memory (VmRSS) at send time.
- **Logs:** the service's log records at INFO and above from the window, oldest first, with lowercase levels (`info`, `warning`, `error`) and messages cut to 1,000 characters. At most 20 per window; when there are more, WARNING and above go first and INFO fills the rest. The sender's own failure warnings are never sent. Neither is admin activity (the `admin: …` lines from the fault knobs and admin API): it names the injected fault and labels the decoys, so it stays in the container's own logs. `deploy: <service> version <version>` lines are sent.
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

Before the run id changes (`PUT` with a different id, or `DELETE`), the service first sends its pending telemetry window under the old id, so the end of one run is never reported under the next run or dropped. The call can therefore take up to a few seconds. `DELETE` also clears every fix on that service: fixes are run-scoped. A `rollback_deployment` cleared this way is dropped without rolling forward, so the service never goes back onto the bad version; the injection's revert finishes the cleanup.

### Faults, fixes and decoys (all services)

Each service serves the same paths and handles only the kinds and fixes it owns. State lives in the file named by `KNOB_STATE_PATH` on the `knob-state` volume, so it survives a restart (F3).

| Service | Kinds | Fixes |
|---|---|---|
| storefront | `f2_bad_deploy`, `f5_cache_outage`, `d3_slow_side_endpoint` | `restart_redis`, `rollback_deployment` |
| orders | `f1_db_failure` | `revert_orders_db_config`, `enable_orders_timeout_fallback`, `rollback_deployment` |
| inventory | `f3_crash_loop`, `f4_slow_dependency` | `disable_leak_and_restart`, `rollback_deployment` |
| every service | `d1_noisy_warnings`, `d2_innocent_deploy` (sent to the service they name) | |

`d4_misleading_alert` never reaches the target; the control plane handles it.

**`POST /admin/injections`** `{"operation_id": str, "kind": str, "settings": {...}}`. Settings match `control-plane/app/scenarios/spec.py`, without `kind`.
- **201** `{"injection_id": <operation_id>, "kind", "applied_at"}`: applied.
- **200**, same body: this `operation_id` was already applied.
- **200** `{"injection_id", "status": "reverted"}`: a revert for this id arrived first, so nothing is applied.
- **404** `{"error": "unknown_kind"}`: not served here. **422**: invalid settings.

**`DELETE /admin/injections/{injection_id}`**, always **200**: `{"status": "reverted"}` if it was active, or `{"status": "unknown"}` if it never arrived here. An unknown id leaves a tombstone, so a late apply is ignored.

**`POST /admin/actions/{name}`**, with the Gate's key in `Idempotency-Key: action-<id>`:
- **200** `{"action", "status": "applied"}`, or `"already_applied"` for a repeated key.
- **202** `{"action", "status": "restarting"}`: `disable_leak_and_restart`. After responding, Inventory plays a restart: shopper requests get a 503 for 5 s, then it logs `inventory ready`. The process, its telemetry and the admin API stay up.
- **404** `{"error": "unknown_action"}`: not served here. **409** `{"error": "nothing_to_roll_back"}`.

**`POST /admin/actions/{name}/undo`**: **200** `{"action", "status": "undone"}`; **409** `{"error": "not_reversible"}` for `disable_leak_and_restart` and `restart_redis`. An `Idempotency-Key` is optional, and undo keys are tracked apart from apply keys, so an undo sent with the key that applied the fix still undoes it. Undoing `rollback_deployment` rolls forward again.

**`GET /admin/state`**: `{"service", "run_id", "injections": [{"injection_id", "kind", "settings", "applied_at"}], "fixes": [{"name", "applied_at"}], "config_version", "deployments": [{"version", "deployed_at"}]}`. The baseline `config_version` is `v1.0.0`; `deployments` holds the most recent 20.

**`POST /admin/reset`**, always **200**: clears injections, tombstones, fixes and deployments, and returns everything to baseline. For the control plane's environment reset.

| Knob | Effect | Fix |
|---|---|---|
| F1 `f1_db_failure` | Orders' pool shrinks to `pool_size` (1), no overflow, 2 s pool timeout, and its one connection is held. Requests fail with `QueuePool limit reached` (503). | `revert_orders_db_config` rebuilds the default pool (undo re-applies F1). |
| F2 `f2_bad_deploy` | Deploys storefront version `broken`, which points the orders URL at a closed port: checkout returns 502 with `error calling orders /orders`. | `rollback_deployment` returns to the previous version (undo rolls forward). |
| F3 `f3_crash_loop` | Inventory leaks `leak_kib_per_request` KiB per request (added to its reported `memory_mb`), logs `memory usage high` above 80 % of 256 MB, and at the limit logs `out of memory: … process killed, restarting`, answers shopper requests with 503 for 5 s, then logs `inventory ready` and leaks again. The crash is simulated: a real kill took Inventory offline for ~7 s of every ~14 s (a cold boot on the VM), which stalled its telemetry and made fixes and cleanup fail mid-boot. | `disable_leak_and_restart` (persisted), then a simulated restart. |
| F4 `f4_slow_dependency` | Inventory delays `/reserve` and `/stock` by `delay_ms`. | `enable_orders_timeout_fallback`: orders waits 1 s for inventory, then accepts the order as `pending_reservation` (202). |
| F5 `f5_cache_outage` | Storefront's Redis client points at an address that never answers (0.5 s timeout). Checkout and `/products` fall back to inventory: slower, with `redis unavailable` warnings. | `restart_redis` reconnects to the real Redis. |
| D1 `d1_noisy_warnings` | Logs `message` as a WARNING every 5 s. No other effect. | |
| D2 `d2_innocent_deploy` | Deploys `version` on its service (a deploy record and log line). No other effect. | (`rollback_deployment` on that service is a wasted fix.) |
| D3 `d3_slow_side_endpoint` | Delays storefront `/catalog` by `delay_ms`. Not on the checkout path, so `checkout_*` metrics are unaffected. | |

A fix never removes its fault's injection: reverting the injection is the control plane's cleanup.

### Load control (load generator, port 8090)

The store sits idle outside runs (`LOADGEN_PAUSED=true` in compose). The control plane's Runner:

- **at run start:** set the run context on all three services, then `POST :8090/resume` with `X-Admin-Token: <ADMIN_TOKEN>`.
- **at run end, in this order:**
  1. `POST :8090/pause` with `X-Admin-Token: <ADMIN_TOKEN>`. This stops *new* requests only.
  2. Poll `GET :8090/status` until `in_flight` is 0, for at most 15 s. Each request gives up after `LOADGEN_TIMEOUT_S` (15 s), so waiting longer never helps.
  3. Clear the run context on all three services (`DELETE /admin/run-context`). This flushes their last telemetry under the finished run.

`/pause` and `/resume` return the status below. A missing or wrong token gets 401, as on `/admin/*`.

`GET :8090/status` is open: `{"paused": bool, "rate": float, "in_flight": int, "totals": {"checkout": {"ok": n, "http_503": n, ...}, "products": {...}, "catalog": {...}}}`. Besides checkouts, the load generator calls `GET /products` every third tick and `GET /catalog` every fifth. Outcome keys are `ok`, `out_of_stock`, `http_<code>`, `timeout`, and `connection_error`.

## Known limitations

- **Stock can drift after an inventory timeout.** When orders stops waiting for `/reserve` (a timeout, or a connection error after the request was sent), it marks the order `failed`, but inventory may still commit the stock decrement afterwards. Reservations aren't recorded per order and there's no release endpoint, so that stock stays reserved. This happens most during F4 (slow dependency). It's accepted because it's harmless in Redline: each product starts with 1,000,000 units, nothing in Redline reads or checks stock consistency between orders and inventory, and a release step would conflict with F4's fix, `enable_orders_timeout_fallback`, which accepts timed-out orders as `pending_reservation` instead of failing them.

## Logs

Logs are JSON lines on stderr: `{"ts", "level", "service", "logger", "message", "exc_info"?}`. Failures are written so a responder can diagnose them from the message alone, for example:

- `orders: database error on POST /orders: connection refused: ...`
- `... QueuePool limit reached: QueuePool limit of size 1 overflow 0 reached, connection timed out ...`
- `... database timeout`
- `timeout calling inventory /reserve after 5.0s for order <id>`
- `checkout failed: orders returned HTTP 503: database unavailable`
- `error calling orders /orders: ConnectError: ...`
- `redis unavailable reading product cache, falling back to inventory: ...`
- `deploy: <service> version <version>` (INFO): F2, D2 and rollbacks
- `memory usage high: <n> MB of 256 MB` (WARNING): F3, at most once per telemetry window
- `out of memory: <n> MB of 256 MB; process killed, restarting` (ERROR), then `inventory ready` (INFO): F3, each simulated crash
- `slow response on <METHOD> <path>: <ms> ms` (WARNING): any request over 1,000 ms
- D1's `message`, verbatim (WARNING)

Responders match on these phrases, so keep them stable. Per-request success lines (`checkout ok …`, `order … confirmed …`, `reserved …`) are DEBUG, so they don't crowd the 20-line telemetry window.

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
