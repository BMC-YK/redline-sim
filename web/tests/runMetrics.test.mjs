import assert from "node:assert/strict";
import { test } from "node:test";
import { recordMetric } from "../src/hooks/runMetrics.ts";

test("interleaved checkout readings stay separate by service", () => {
  const orders = recordMetric({}, "checkout_error_rate", "orders", 0.2);
  const both = recordMetric(orders, "checkout_error_rate", "storefront", 0);
  const updated = recordMetric(both, "checkout_error_rate", "orders", 0.3);

  assert.deepEqual([...updated.checkout_error_rate], [
    ["orders", 0.3],
    ["storefront", 0],
  ]);
  assert.deepEqual([...both.checkout_error_rate], [
    ["orders", 0.2],
    ["storefront", 0],
  ]);
});
