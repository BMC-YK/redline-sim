# target-app

The small online store that gets broken on purpose. It runs on the GCE VM.

Three FastAPI services (storefront, orders, inventory) share one image and use Redis + their own Postgres, so a checkout request passes through all three. A load generator sends steady fake shopper traffic during runs.

**Agent-built:** the services' business logic and the load generator are written by the agentic build workflow (`tools/build-workflow/`) from the spec in `spec/`. They are checked by the contract tests in `tests/contract/` , which check the services, and reviewed by a human before merging.

**Hand-written:** `services/common/` holds the dormant fault and decoy knobs, the private token-protected admin API that only the control plane's Approval Gate may call, and the telemetry sender that posts logs and metrics to the control plane every 5 seconds. The agent-built services call this code; they don't reimplement it.
