from datetime import date as date_
from typing import Literal

from mcp.server.fastmcp import Context

from . import aggregations
from .client import YnabApiError, YnabClient
from .config import load_settings
from .server import mcp


def _client(ctx: Context) -> YnabClient:
    return ctx.request_context.lifespan_context.client


async def _resolve_budget_id(client: YnabClient, budget_id: str | None) -> str:
    if budget_id:
        return budget_id
    settings = load_settings()
    if settings.default_budget_id:
        return settings.default_budget_id
    budgets = await client.list_budgets()
    if len(budgets) == 1:
        return budgets[0]["id"]
    raise YnabApiError(
        "複数のBudgetが存在し、既定のBudgetが未設定です。"
        "budget_id を指定するか、環境変数 YNAB_DEFAULT_BUDGET_ID を設定してください。"
    )


@mcp.tool()
async def list_budgets(ctx: Context) -> list[dict]:
    """YNABのBudget一覧を返す。"""
    budgets = await _client(ctx).list_budgets()
    return [
        {
            "id": b["id"],
            "name": b["name"],
            "last_modified_on": b.get("last_modified_on"),
            "currency_format": b.get("currency_format"),
        }
        for b in budgets
    ]


@mcp.tool()
async def get_categories(ctx: Context, budget_id: str | None = None) -> list[dict]:
    """カテゴリグループとカテゴリ、当月のbudgeted/activity/balanceを返す。"""
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    groups = await client.get_categories(resolved_budget_id)
    result = []
    for group in groups:
        categories = [
            {
                "id": c["id"],
                "name": c["name"],
                "budgeted_milliunits": c["budgeted"],
                "budgeted": aggregations.milli_to_currency(c["budgeted"]),
                "activity_milliunits": c["activity"],
                "activity": aggregations.milli_to_currency(c["activity"]),
                "balance_milliunits": c["balance"],
                "balance": aggregations.milli_to_currency(c["balance"]),
            }
            for c in group.get("categories", [])
            if not c.get("hidden") and not c.get("deleted")
        ]
        if categories:
            result.append(
                {
                    "id": group["id"],
                    "name": group["name"],
                    "categories": categories,
                }
            )
    return result


@mcp.tool()
async def list_transactions(
    ctx: Context,
    budget_id: str | None = None,
    since_date: str | None = None,
    until_date: str | None = None,
    category_id: str | None = None,
    type: Literal["uncategorized", "unapproved"] | None = None,
) -> list[dict]:
    """取引明細を返す(深掘り用の生データ)。日付は YYYY-MM-DD 形式。"""
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    transactions = await client.list_transactions(
        resolved_budget_id, since_date=since_date, transaction_type=type
    )
    if until_date:
        until = date_.fromisoformat(until_date)
        transactions = [t for t in transactions if date_.fromisoformat(t["date"]) <= until]
    if category_id:
        transactions = [t for t in transactions if t.get("category_id") == category_id]
    return [
        {
            "id": t["id"],
            "date": t["date"],
            "payee_name": t.get("payee_name"),
            "category_id": t.get("category_id"),
            "category_name": t.get("category_name"),
            "amount_milliunits": t["amount"],
            "amount": aggregations.milli_to_currency(t["amount"]),
            "memo": t.get("memo"),
            "approved": t.get("approved"),
        }
        for t in transactions
    ]


@mcp.tool()
async def get_period_summary(
    ctx: Context,
    period: Literal["daily", "weekly", "monthly"],
    budget_id: str | None = None,
    date: str | None = None,
) -> dict:
    """期間(daily/weekly/monthly)の支出実績と、月次予算からの按分ペース指標を返す。

    ペース指標はYNABに存在しない週次/日次予算の代わりの参考値。
    """
    client = _client(ctx)
    settings = load_settings()
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    on_date = date_.fromisoformat(date) if date else date_.today()

    start, end = aggregations.resolve_period_range(period, on_date, week_start=settings.week_start)

    all_transactions = await client.list_transactions(resolved_budget_id, since_date=str(start))
    period_transactions = aggregations.filter_transactions(all_transactions, start, end)

    by_category_raw = aggregations.summarize_by_category(period_transactions)
    by_category = [
        {
            "category_id": c["category_id"],
            "category_name": c["category_name"],
            "spent_milliunits": -c["amount_milliunits"],
            "spent": aggregations.milli_to_currency(-c["amount_milliunits"]),
        }
        for c in by_category_raw
    ]
    total_spent_milliunits = aggregations.total_spent(period_transactions)

    category_groups = await client.get_categories(resolved_budget_id)
    monthly_budgeted_milliunits = sum(
        c["budgeted"]
        for group in category_groups
        for c in group.get("categories", [])
        if not c.get("hidden") and not c.get("deleted")
    )
    pace = aggregations.calculate_pace(period, monthly_budgeted_milliunits, on_date, start, end)

    return {
        "period": period,
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "actual": {
            "total_spent_milliunits": total_spent_milliunits,
            "total_spent": aggregations.milli_to_currency(total_spent_milliunits),
            "by_category": by_category,
        },
        "pace": pace,
    }
