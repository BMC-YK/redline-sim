# tools

Developer tools that are not part of the product.

`build-workflow/` is the agentic build workflow. Three agents build the target app's storefront, orders, and inventory services and its load generator from a human-written spec (MD FILES). The Planner reads the spec & contract tests and splits the work into small coding tasks. The Coder writes each task's code into `target-app/`. The Reviewer runs the contract tests and a "smoke checkout" and sends failures back to the Coder. The loop stops after 3 rounds or its token budget, logs every step, and opens the result as a PR. Nothing merges without human review!

`prompts/` holds each agent's role instructions. These should be generic. considering project-specific requirements live in the target app's spec, not here.
