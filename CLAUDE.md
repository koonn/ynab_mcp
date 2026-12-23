# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

`ynab_mcp` is a personal MCP server for [YNAB](https://www.ynab.com/) (You Need A Budget). It exposes budgets/categories/transactions and server-computed daily/weekly/monthly spending summaries as MCP tools, for use from Claude Desktop / Claude Code. The only writes are category assignments (budgeted), category targets, deleting a single scheduled transaction, creating a single transaction or scheduled transaction, updating a single transaction or scheduled transaction, deleting a single transaction, and renaming a single payee, behind a two-step preview/apply flow that runs only when `YNAB_ALLOW_WRITE=1`.

Source of truth for requirements/design: `docs/requirements.ja.md` and `docs/design.ja.md` (Japanese = authoritative; the `.en.md` counterparts are LLM-input snapshots only, not to be edited independently).

## Commands

- Install deps: `uv sync`
- Lint: `uv run ruff check .`
- Format: `uv run ruff format .`
- Test (all): `uv run pytest`
- Test (single): `uv run pytest tests/test_aggregations.py::TestCalculatePace::test_zero_monthly_budget_does_not_raise`
- Run server (stdio, requires `YNAB_API_TOKEN`): `uv run ynab-mcp`
- Import smoke test (no token required): `uv run python -c "from ynab_mcp.server import mcp"`
- List registered tools/prompts without a real token:
  `uv run python -c "import asyncio; from ynab_mcp.server import mcp; print(asyncio.run(mcp.list_tools()))"`

## Architecture

- `src/ynab_mcp/server.py` — `FastMCP` instance, `lifespan` (owns the single `YnabClient` for the process lifetime), `main()` entry point (`mcp.run()`, stdio transport).
- `src/ynab_mcp/config.py` — env var loading (`YNAB_API_TOKEN` required; `YNAB_DEFAULT_BUDGET_ID` / `YNAB_MCP_CACHE_TTL` / `YNAB_MCP_WEEK_START` optional). `load_settings()` is called only at run time (in `lifespan` and inside tool functions), never at import, so importing `server`/`tools` never requires a token to be set.
- `src/ynab_mcp/client.py` — async YNAB API client (`httpx.AsyncClient`), translates 401/429/404 into Japanese human-readable `YnabApiError`, routes every request through `cache.py`.
- `src/ynab_mcp/cache.py` — in-process dict-based TTL cache, no persistence.
- `src/ynab_mcp/aggregations.py` — pure functions only (period range resolution, transfer exclusion, category summarization, monthly-budget pace proration). Covered by `tests/test_aggregations.py`.
- `src/ynab_mcp/tools.py` — the read tools (`list_budgets`, `get_categories`, `list_accounts`, `list_payees`, `list_transactions`, `list_scheduled_transactions`, `get_period_summary`); glues `client` + `aggregations`, contains no aggregation logic of its own. Output shaping is covered by `tests/test_tools.py` with a fake client.
- `src/ynab_mcp/writes.py` — pure parts of the write flow: building assignment/target plans from fresh YNAB data, the snapshot compared at apply time (`find_drift`), the in-process single-use confirmation-token store (`PendingStore`, 10 min TTL), and the JSONL change log. Covered by `tests/test_writes.py`.
- `src/ynab_mcp/apply_flow.py` — shared apply mechanics (before_send record → send once → re-read → result record). Used by every apply except the scheduled-transaction delete, which keeps its own flow. Outcomes are tested in `tests/test_apply_outcomes.py`.
- `src/ynab_mcp/write_tools.py` — `preview_assignments` / `preview_targets` / `apply_budget_changes`, and the scheduled-transaction delete pair `preview_delete_scheduled_transaction` / `apply_delete_scheduled_transaction`. Covered by `tests/test_write_tools.py`, which runs the real `YnabClient` against an `httpx.MockTransport` fake YNAB.
- `src/ynab_mcp/create_plans.py` / `src/ynab_mcp/create_tools.py` — create flow: pure planning (account/category resolution by id or name, validation, post-create comparison) and `preview_create_transaction` / `preview_create_scheduled_transaction` / `apply_create_transaction` / `apply_create_scheduled_transaction`. Covered by `tests/test_create_tools.py` (same `httpx.MockTransport` style).
- `src/ynab_mcp/edit_plans.py` / `src/ynab_mcp/edit_tools.py` — edit flow: pure planning (before→after per field, full-state PUT body, snapshot, post-write discrepancy check, payee resolution/rename rules) and `preview_update_transaction` / `apply_update_transaction`, `preview_update_scheduled_transaction` / `apply_update_scheduled_transaction`, `preview_delete_transaction` / `apply_delete_transaction`, `preview_rename_payee` / `apply_rename_payee`. Covered by `tests/test_edit_tools.py` (`httpx.MockTransport` fake YNAB). `list_payees` (read) lives in `tools.py`.
- `src/ynab_mcp/prompts.py` — `daily_review` / `weekly_review` / `monthly_review` prompt templates.

## Conventions / constraints

- Writes are limited to assignments and targets (`docs/requirements.ja.md` 4.4), deleting one scheduled transaction at a time (4.5, owner decision 2026-12-03), and creating one transaction or scheduled transaction at a time (4.6, owner decision 2026-12-04; no transfers/splits), and editing/deleting one transaction, editing one scheduled transaction, renaming one payee (4.7; edits exclude transfers/splits). Never add other write tools (category/group/account mutation, payee merge/hide, bulk operations) without first updating the requirements.
- Every write goes through preview → token → apply. Apply re-reads with `fresh=True` and refuses if the snapshot (target categories' budgeted/goal fields, and the month's `to_be_budgeted`; for scheduled-transaction delete, every field of the target) changed. Tokens are kind-scoped: each apply tool accepts only its own kind (`PendingStore.take(kinds=...)`) and rejects other kinds without consuming them. Writes are gated twice: `_require_write()` in the tools and `allow_write` in `YnabClient._patch` / `_put` / `_post` / `_delete`. Both clear the whole cache.
- Create flow: amounts come in as a positive `amount` plus an explicit `direction` (`expense`/`income`); the sign is applied once in `create_plans._signed_milliunits`. After POST, apply re-reads the created entity with `fresh=True`. Never auto-retry a POST (double entry).
- Edit flow: unspecified fields are preserved by sending the full current state in the PUT (YNAB PUT is a full replace, not a patch); apply re-reads with `fresh=True`, refuses on drift of the target's every field or of the new account/category/payee, then re-reads after the write (unchanged fields are checked too). Never auto-retry a PUT/DELETE/PATCH. 404 is `YnabNotFoundError` (used to decide "gone" after a delete). Scheduled-transaction edit is `confirmed` only when `date_next` equals the requested date (or, with no date requested, the previewed `date_next`); a match on `date_first` alone is `unconfirmed`.
- Apply outcome (all writes, requirements 4.8): `applied: true` only when a re-read proves the request (`status: confirmed`); otherwise `mismatch` / `unconfirmed` / `send_failed` / `not_sent`. The re-read must name the target (matching `id`; `null`/other/no id is unconfirmed), and a missing category, a missing compared field, or a non-int64 amount is unconfirmed (a present `null` is compared as a value). `payee_name` ignores case only for transaction create/update (API v1.92), not scheduled transactions or payee rename. `goal_target` 0 removes the target like `null`, except a Credit Card Payment `TBD` target; `preview_targets` marks a removing 0 with `effect` and rejects it when combined with other goal settings. Write the `before_send` line first (no line, no send); after sending, never raise. Only `YnabApiError.rejected` statuses count as `send_failed`; timeouts, 5xx and unreadable responses are unknown and get re-read.
- Scheduled-transaction delete: the DELETE response's `deleted` is not proof (issue #4). Log `stage: before_send` before sending; `applied: true` only when a single fresh GET returns 404, or the matching `id` with boolean `deleted: true` (not via `find_scheduled_transaction`: a 200 `null` also returns None there), else `status: unconfirmed`.
- Never run a real apply against YNAB from tests or scripts; previews against real data are fine (they only GET).
- The API spec now names paths `/plans/{plan_id}/...`; this code still uses `/budgets/...`, which works.
- `budget_id` is optional on every tool; resolution order is explicit arg → `YNAB_DEFAULT_BUDGET_ID` → sole budget if only one exists → error asking the caller to specify one.
- `get_categories` returns a list of groups when `month` is omitted, and a dict (`month`, `to_be_budgeted`, `category_groups`) when it is given. The month view also includes hidden categories that carry amounts, so it reconciles with the YNAB app.
- Amounts are always returned as both `_milliunits` (YNAB's native unit) and a currency-converted value.
- Sign convention: spending is represented as a positive value in tool output (`get_period_summary`'s `total_spent` and `by_category[].spent`), even though YNAB's raw API returns spending as negative `amount`. The conversion happens in `tools.py`; `aggregations.py` functions keep the API's raw sign.
- `until_date` and `category_id` filtering on `list_transactions` happen client-side in `tools.py` (the YNAB API has an `until_date` param, but this server doesn't send it); `type` (`uncategorized`/`unapproved`) is passed straight through to the API.
- Amounts, dates, and other YNAB-shaped inputs to `aggregations.py` are plain `dict`/`date` — no Pydantic models; FastMCP's type-hint-driven JSON Schema generation is relied on for tool I/O.
