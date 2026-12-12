# YNAB MCP Server — Design

> **Stale snapshot (2026-12-01):** this English version predates the write feature (assignments and targets, two-step preview/apply, `YNAB_ALLOW_WRITE`). See the Japanese version, section 4.4 of the requirements and 4.6 of the design.

> This is an English snapshot for LLM input. The canonical document is `design.ja.md`; if they diverge, the Japanese version wins. For requirements see `docs/requirements.en.md`.

## 1. Architecture Overview

```
┌─────────────────┐   stdio (JSON-RPC)   ┌──────────────────┐   HTTPS   ┌──────────┐
│ Claude Desktop  │ ───────────────────▶ │  ynab-mcp        │ ────────▶ │ YNAB API │
│ / Claude Code   │ ◀─────────────────── │  (subprocess)    │ ◀──────── │          │
└─────────────────┘   structured JSON     └──────────────────┘           └──────────┘
                                              │
                                     in-process memory cache (TTL)
```

- The client launches the server as a **subprocess** and communicates via JSON-RPC over stdio (not a long-running daemon).
- The server calls the YNAB API over HTTPS, aggregates/formats results, and returns structured JSON.
- The auth token is read from the `YNAB_API_TOKEN` environment variable.

## 2. Tech Stack

| Item | Choice |
|---|---|
| Language | Python |
| Package management | `uv` + `pyproject.toml` |
| Lint/Format | `ruff` |
| Testing | `pytest` |
| MCP implementation | Python MCP SDK (`mcp` package) |
| HTTP client | `httpx` (sync/async per SDK) |
| Command | `ynab-mcp` via `[project.scripts]` |

## 3. Module Layout (proposed)

```
ynab_mcp/
├── pyproject.toml
├── README.md
├── docs/
│   ├── requirements.ja.md / requirements.en.md
│   └── design.ja.md / design.en.md
├── src/ynab_mcp/
│   ├── __init__.py
│   ├── server.py          # MCP entry point: register tools/prompts, start stdio
│   ├── config.py          # env (YNAB_API_TOKEN), default budget_id, etc.
│   ├── client.py          # YNAB API client (HTTP + cache + error translation)
│   ├── cache.py           # in-process memory TTL cache
│   ├── aggregations.py    # period aggregation & prorated pace (pure functions, tested)
│   ├── tools.py           # tool implementations (compose client + aggregations)
│   └── prompts.py         # daily/weekly/monthly fixed prompts
└── tests/
    └── test_aggregations.py   # unit tests for aggregation/pace (mock data)
```

- The key design point is to **extract `aggregations.py` as pure functions**, isolating them from API/cache so only they are unit-tested.

## 4. Tool Interface Design

All tools return structured JSON. Amounts follow YNAB's convention of **milliunits (1/1000 of the currency unit)**; the converted currency value is also included in the response.

### 4.1 `list_budgets`
- Input: none
- Output: `[{ "id": str, "name": str, "last_modified_on": str, "currency": {...} }, ...]`

### 4.2 `get_categories`
- Input: `budget_id?: str`
- Output: category-group → category hierarchy. Each category includes current-month `budgeted` / `activity` / `balance` (both milliunits and converted value).

### 4.3 `list_transactions`
- Input: `budget_id?: str`, `since_date?: str(YYYY-MM-DD)`, `until_date?: str`, `category_id?: str`, `type?: "uncategorized"|"unapproved"`
- Output: array of transactions (date, payee, category, amount, memo, etc.). Raw data for drill-down.
- Note: the YNAB API supports both `since_date` and `until_date`, but this server does not send `until_date` to the API; the upper-bound filter is **applied server-side**.

### 4.4 `get_period_summary`
- Input: `budget_id?: str`, `period: "daily"|"weekly"|"monthly"`, `date?: str(YYYY-MM-DD, default today)`
- Output:
  ```json
  {
    "period": "weekly",
    "range": { "start": "2026-07-06", "end": "2026-07-12" },
    "actual": { "total_spent": <converted>, "by_category": [ ... ] },
    "pace": {
      "monthly_budget": <converted>,
      "prorated_target": <converted>,
      "note": "Prorated reference value from the monthly budget. YNAB has no weekly/daily budget."
    }
  }
  ```

## 5. Aggregation Logic (`aggregations.py`)

### 5.1 Period range resolution
- `daily`: 00:00–23:59 of the given day.
- `weekly`: the week containing the given day (week start weekday fixed in config; default Monday).
- `monthly`: the calendar month containing the given day.

### 5.2 Actuals aggregation
- Sum transactions within the period; also produce a per-category breakdown.
- Handling of transfers / excluded transactions is finalized at implementation time (initially sum spending categories only).

### 5.3 Prorated pace indicator
- Prorate the monthly budget (sum of `budgeted` for the relevant categories) by period length:
  - `daily`: `monthly_budget ÷ days_in_month`
  - `weekly`: `monthly_budget ÷ days_in_month × days_in_period`
  - `monthly`: the monthly budget itself
- Explicitly mark it as a **reference value** via `note`.

## 6. Cache Design (`cache.py`)
- Key: endpoint + params. Value: response. TTL: a few minutes (configurable, default ~300s).
- In-process dict-based; cleared on process exit; no persistence.
- Purpose: ease the rate limit (200/h) and speed up successive queries during a conversation.

## 7. Error Handling (`client.py`)

| API response | Translated (human-readable) message |
|---|---|
| 401 | "The YNAB API token is invalid or expired. Check `YNAB_API_TOKEN`." |
| 429 | "Hit the YNAB API rate limit (200/hour). Wait a bit and retry." |
| 404 | "The specified budget_id / resource was not found." |
| other | Generic message including status code and summary |

## 8. Configuration & Client Registration

### Claude Code (`.mcp.json`)
```json
{
  "mcpServers": {
    "ynab": {
      "command": "uv",
      "args": ["run", "ynab-mcp"],
      "env": { "YNAB_API_TOKEN": "${YNAB_API_TOKEN}" }
    }
  }
}
```

### Claude Desktop
- Add a similar entry under `mcpServers` in the settings file (real value from the shell env).
- Export the real `YNAB_API_TOKEN` in `~/.zshrc` or similar.

## 9. Testing Strategy
- In `tests/test_aggregations.py`, verify period-range resolution, actuals aggregation, and prorated pace using **mock data**.
- API communication, caching, and MCP registration are out of automated-test scope (manual verification).

## Appendix: Rejected Options and Rationale

| Rejected | Reason |
|---|---|
| OAuth | Personal, no distribution; auth-flow/refresh cost not justified → PAT |
| `.env` token management | Mis-commit risk; use client-config `env` injection |
| Single-budget fixed design | Future multi-budget switching is a clear intent; carry `budget_id` from the start (no added cost) |
| Resources-centric | Parameterized queries dominate; Tools fit better |
| Raw-data-only design | Delegating money math to the LLM risks omissions → hybrid |
| Server-aggregation-only (no raw tool) | Cannot serve free-form drill-down → hybrid |
| Weekly/daily actuals only | "Am I on pace?" is unanswerable, failing the planning goal → add prorated pace |
| Delta request + persistent cache | Rate limit rarely reached; not worth the cost → in-memory only |
| Server-side Markdown formatting | Different clients want different formats → structured JSON |
| Write features | Guardrail design for mistakes exceeds scope → out of scope |
| CI/coverage setup | Overkill for a small personal tool → unit-test logic only |
| Single bilingual file | Clarify roles (ja=canonical / en=LLM input) → per-language files |

> The generic, reusable decision axes from this design project are abstracted into a note in the Obsidian vault: "個人用Read-only MCPサーバーの設計プレイブック" (Design Playbook for Personal Read-only MCP Servers).
