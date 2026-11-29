# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

`ynab_mcp` is a personal, read-only MCP server for [YNAB](https://www.ynab.com/) (You Need A Budget). It exposes budgets/categories/transactions and server-computed daily/weekly/monthly spending summaries as MCP tools, for use from Claude Desktop / Claude Code. No write operations exist or are planned.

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
- `src/ynab_mcp/config.py` — env var loading (`YNAB_API_TOKEN` required; `YNAB_DEFAULT_BUDGET_ID` / `YNAB_MCP_CACHE_TTL` / `YNAB_MCP_WEEK_START` optional). `load_settings()` is only called from `lifespan`, so importing `server`/`tools` never requires a token to be set.
- `src/ynab_mcp/client.py` — async YNAB API client (`httpx.AsyncClient`), translates 401/429/404 into Japanese human-readable `YnabApiError`, routes every request through `cache.py`.
- `src/ynab_mcp/cache.py` — in-process dict-based TTL cache, no persistence.
- `src/ynab_mcp/aggregations.py` — pure functions only (period range resolution, transfer exclusion, category summarization, monthly-budget pace proration). Covered by `tests/test_aggregations.py`.
- `src/ynab_mcp/tools.py` — the tools (`list_budgets`, `get_categories`, `list_accounts`, `list_transactions`, `get_period_summary`); glues `client` + `aggregations`, contains no aggregation logic of its own. Output shaping is covered by `tests/test_tools.py` with a fake client.
- `src/ynab_mcp/prompts.py` — `daily_review` / `weekly_review` / `monthly_review` prompt templates.

## Conventions / constraints

- Read-only: never add write tools (category/budget/transaction mutation) without first updating `docs/requirements.ja.md`.
- `budget_id` is optional on every tool; resolution order is explicit arg → `YNAB_DEFAULT_BUDGET_ID` → sole budget if only one exists → error asking the caller to specify one.
- `get_categories` returns a list of groups when `month` is omitted, and a dict (`month`, `to_be_budgeted`, `category_groups`) when it is given. The month view also includes hidden categories that carry amounts, so it reconciles with the YNAB app.
- Amounts are always returned as both `_milliunits` (YNAB's native unit) and a currency-converted value.
- Sign convention: spending is represented as a positive value in tool output (`get_period_summary`'s `total_spent` and `by_category[].spent`), even though YNAB's raw API returns spending as negative `amount`. The conversion happens in `tools.py`; `aggregations.py` functions keep the API's raw sign.
- `until_date` and `category_id` filtering on `list_transactions` happen client-side in `tools.py` because the YNAB API has no `until_date` param; `type` (`uncategorized`/`unapproved`) is passed straight through to the API.
- Amounts, dates, and other YNAB-shaped inputs to `aggregations.py` are plain `dict`/`date` — no Pydantic models; FastMCP's type-hint-driven JSON Schema generation is relied on for tool I/O.
