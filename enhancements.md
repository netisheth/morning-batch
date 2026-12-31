# Enhancements

Improvements we have agreed on but not built yet.

## Step 4: approval with pause and resume

### 1. Record which forecast a plan came from

- **Today:** `plans` has no `forecast_id`. To trace a wrong quantity back to its forecast, you have to search `tool_log`.
- **Change:** add a `forecast_id` column to `plans`, filled in by `optimize_plan`. It already receives the ID as an input.
- **Why:** a wrong quantity can be traced to its demand numbers, both when debugging and in the evals.
- **Done when:** a test shows that every new plan names the forecast it was made from.

### 2. Let the database enforce links between tables

- **Today:** links such as `orders.plan_id` are plain text. Our code checks that the plan exists, but SQLite would accept an order for a missing plan.
- **Change:** add foreign keys for `plans.forecast_id`, for `plan_id` in `approval_requests`, `approvals`, `orders` and `transfers`, and for `orders.replaces_order_id`.
- **Watch out:** SQLite ignores foreign keys unless each connection runs `PRAGMA foreign_keys = ON`, so this belongs in `open_store`. `reset_store` drops tables in creation order, which may need to change.
- **Priority:** optional for a prototype. A real system should have it.
- **Done when:** a test shows that SQLite refuses an order for a plan that does not exist.

See `notebooks/diagrams/8_database.svg` for the current tables. Update it when these are built.
