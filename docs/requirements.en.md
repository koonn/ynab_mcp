# YNAB MCP Server — Requirements

> **Stale snapshot (2026-12-01):** this English version predates the write feature (assignments and targets, two-step preview/apply, `YNAB_ALLOW_WRITE`). See the Japanese version, section 4.4 of the requirements and 4.6 of the design.

> This is an English snapshot for LLM input. The canonical document is `requirements.ja.md`; if they diverge, the Japanese version wins.

## 1. Purpose & Background

Read household financial data recorded in [YNAB](https://www.ynab.com/) (You Need A Budget) from an LLM (Claude Desktop / Claude Code), to support interactive **Daily / Weekly / Monthly spending review and planning**. This is a personal, single-user tool for the author only; distribution and multi-user support are out of scope.

## 2. Scope

### In scope

- **Read-only** access to the YNAB API
- Per-period (daily / weekly / monthly) spending aggregation, plus a prorated "pace" indicator derived from the monthly budget
- Category and transaction retrieval for drill-down
- Returning structured data (JSON); prose/formatting is left to the client-side LLM

### Out of scope

- **All writes** (adding categories, changing budgets, creating/editing transactions, etc.)
- OAuth authentication
- Multi-user / distribution features
- Server-side persistence (DB/file cache) or delta-request sync
- Server-side Markdown / pre-formatted text generation

## 3. Runtime Environment

| Client | Role | Main use |
|---|---|---|
| Claude Desktop | Primary | Interactive spending review |
| Claude Code | Secondary | Automation such as generating Obsidian markdown |

- The same server code is **registered separately** in both clients (MCP config lives in different files/scopes).
- Transport is **stdio** (a subprocess launched by the client, JSON-RPC over standard I/O). It is not a network server.

## 4. Functional Requirements

### 4.1 MVP Tools

| Tool | Summary | Key params |
|---|---|---|
| `list_budgets` | Return the list of budgets (foundation for multi-budget) | none |
| `get_categories` | Return categories (with groups) and current-month budgeted/balance | `budget_id` (optional) |
| `list_transactions` | Return transactions (raw data for drill-down) | `budget_id` (optional), period, category, etc. |
| `get_period_summary` | Server-side deterministic aggregation of spending for a period (daily/weekly/monthly) | `budget_id` (optional), period spec |

- `budget_id` is **optional** on all tools; when omitted, a single default budget is used. The parameter is present from the start to enable future multi-budget switching.
- `accounts` / `payees` / `scheduled_transactions` are out of MVP scope; add when needed.

### 4.2 Weekly / Daily Budget Comparison

- YNAB **only has the concept of a monthly budget**; there is no weekly/daily "budget."
- Therefore each period summary returns both:
  1. **Actuals** (real spending for the period)
  2. A **prorated pace indicator from the monthly budget** (e.g. monthly budget ÷ days-in-month × days elapsed), **explicitly labeled as a reference value**.

### 4.3 Prompts

- Provide fixed-format review Prompts for Daily / Weekly / Monthly.
- Resources are not used (parameterized queries dominate, so Tools are the natural fit).

## 5. Non-functional Requirements

### 5.1 Auth & Secrets

- Auth is a **Personal Access Token (PAT)**.
- The token is injected via the client config (`.mcp.json` / Desktop settings) `env` block as `${YNAB_API_TOKEN}`; the real value is exported as a shell environment variable.
- **No token value is ever committed to the repository** (no `.env` file either).

### 5.2 Aggregation Strategy

- Hybrid: server-side deterministic aggregation tools (`get_period_summary`, etc.) coexist with raw-data drill-down tools (`list_transactions`, etc.).
- Monetary calculations are done server-side, not delegated to the LLM (to avoid omissions/miscalculations).

### 5.3 Caching

- **In-process memory cache** only (TTL of a few minutes). No persistence, no delta requests.
- YNAB API rate limit is **200 requests/hour**; unlikely to be reached under personal use.

### 5.4 Output Format

- All tools return **structured JSON**; formatting/prose is left to the client-side LLM.

### 5.5 Error Handling

- Minimal handling: translate major cases (401 auth / 429 rate limit / 404 not found, etc.) into human-readable messages.

### 5.6 Testing

- Unit-test only the aggregation/pace-calculation logic with mock data.
- No CI/coverage setup (revisit if the audience widens).

## 6. Cost & Constraints

- Using the YNAB API is free (no extra charge with a YNAB subscription).
- Rate limit: 200 requests/hour.

## 7. Key Decisions Summary

| Item | Decision |
|---|---|
| Language/runtime | Python |
| Tooling | `uv` + `pyproject.toml` + `ruff` + `pytest`, command via `[project.scripts]` |
| Auth | PAT |
| MCP primitives | Tools-centric + Prompts (no Resources) |
| Transport | stdio |
| Aggregation | Hybrid (server aggregation + raw-data tool) |
| Cache | In-process memory (TTL minutes) |
| Output | Structured JSON |
| Write | Out of scope |

> For rejected options and rationale, see the appendix of `docs/design.en.md` and the handover note in `.claude/handovers/`.
