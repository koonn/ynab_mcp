import unicodedata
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
    """YNABのBudget一覧(id・名前・最終更新日時・通貨の書式)を返す。

    各Toolの budget_id は省略でき、そのときは環境変数 YNAB_DEFAULT_BUDGET_ID、
    Budgetが1つだけならそれ、の順で決まる。決まらずにエラーになったら、ここで id を調べて渡す。
    """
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


def _amounts(source: dict, *keys: str) -> dict:
    """指定キーの金額を、milliunitsと通貨換算値の両方にして返す。"""
    out = {}
    for key in keys:
        out[f"{key}_milliunits"] = source[key]
        out[key] = aggregations.milli_to_currency(source[key])
    return out


def _category(c: dict) -> dict:
    return {"id": c["id"], "name": c["name"], **_amounts(c, "budgeted", "activity", "balance")}


async def _month_categories(client: YnabClient, budget_id: str, month: str) -> dict:
    """指定月のカテゴリを、当月版と同じグループ構造に組み直す。

    月エンドポイントのカテゴリは平らな配列なので、グループ名と並びは当月の一覧から引く。
    非表示カテゴリは、その月に金額があれば含める(落とすとYNABアプリの数字と合わなくなる)。
    """
    month_detail = await client.get_month(budget_id, month)
    by_group: dict[str, list[dict]] = {}
    for c in month_detail["categories"]:
        has_amount = any(c[key] for key in ("budgeted", "activity", "balance"))
        if c.get("deleted") or (c.get("hidden") and not has_amount):
            continue
        by_group.setdefault(c["category_group_id"], []).append(
            {**_category(c), "hidden": bool(c.get("hidden"))}
        )

    groups = await client.get_categories(budget_id)
    category_groups = [
        {"id": g["id"], "name": g["name"], "categories": by_group.pop(g["id"])}
        for g in groups
        if g["id"] in by_group
    ]
    # 当月の一覧に無いグループのカテゴリも、黙って落とさず返す
    group_names = {
        c["category_group_id"]: c.get("category_group_name") for c in month_detail["categories"]
    }
    category_groups += [
        {"id": group_id, "name": group_names[group_id], "categories": categories}
        for group_id, categories in by_group.items()
    ]
    return {
        "month": month_detail["month"],
        **_amounts(month_detail, "to_be_budgeted"),
        "category_groups": category_groups,
    }


@mcp.tool()
async def get_categories(
    ctx: Context, budget_id: str | None = None, month: str | None = None
) -> list[dict] | dict:
    """カテゴリグループとカテゴリのbudgeted/activity/balanceを返す。

    month を省略すると当月分をグループの配列で返す。
    month (YYYY-MM または YYYY-MM-01) を指定すると、その月の
    {month, to_be_budgeted(Ready to Assign), category_groups} を返す。
    """
    client = _client(ctx)
    normalized_month = aggregations.normalize_month(month) if month is not None else None
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    if normalized_month:
        return await _month_categories(client, resolved_budget_id, normalized_month)

    groups = await client.get_categories(resolved_budget_id)
    result = []
    for group in groups:
        categories = [
            _category(c)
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
async def list_accounts(ctx: Context, budget_id: str | None = None) -> list[dict]:
    """口座一覧と現在の残高を返す(削除済みは除く。閉鎖済みは closed=true で含む)。

    残高はYNABの生の符号(クレジットカードの未払いはマイナス)。過去時点の残高ではない。
    """
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    accounts = await client.list_accounts(resolved_budget_id)
    return [
        {
            "id": a["id"],
            "name": a["name"],
            "type": a["type"],
            "on_budget": a["on_budget"],
            "closed": a["closed"],
            **_amounts(a, "balance", "cleared_balance", "uncleared_balance"),
        }
        for a in accounts
        if not a.get("deleted")
    ]


@mcp.tool()
async def list_payees(
    ctx: Context, budget_id: str | None = None, name: str | None = None
) -> list[dict]:
    """支払先(payee)の一覧を返す(削除済みは除く)。name を渡すと名前の部分一致で絞る。

    id・名前・hidden・is_transfer(振替の支払先なら true。名前を変えられない)を含む。
    支払先の名前変更(preview_rename_payee)や取引の支払先の指定に使う id を調べるのに使う。
    """
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    payees = await client.list_payees(resolved_budget_id)
    if name:
        needle = unicodedata.normalize("NFKC", name).strip().casefold()
        payees = [
            p for p in payees if needle in unicodedata.normalize("NFKC", p["name"]).casefold()
        ]
    return [
        {
            "id": p["id"],
            "name": p["name"],
            "hidden": bool(p.get("hidden")),
            "is_transfer": bool(p.get("transfer_account_id")),
        }
        for p in payees
    ]


@mcp.tool()
async def list_transactions(
    ctx: Context,
    budget_id: str | None = None,
    since_date: str | None = None,
    until_date: str | None = None,
    category_id: str | None = None,
    type: Literal["uncategorized", "unapproved"] | None = None,
) -> list[dict]:
    """取引明細を返す(深掘り用の生データ)。

    since_date / until_date は YYYY-MM-DD で、両端を含む。since_date を省くと1年前以降だけになる
    (YNAB API の既定)ので、見たい期間の始まりを渡す(until_date と category_id は取得後に
    このサーバーで絞る)。type は uncategorized(カテゴリ未設定)か unapproved(未承認)。
    金額は YNAB の生の符号(支出はマイナス、収入はプラス)で、get_period_summary の spent
    (支出が正)とは向きが逆。振替も除かずに含む。
    返す項目は id・日付・口座名・支払先名・カテゴリの id と名前・金額・メモ・approved。
    """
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
            "account_name": t.get("account_name"),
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
async def list_scheduled_transactions(ctx: Context, budget_id: str | None = None) -> list[dict]:
    """予定取引(scheduled transaction)の一覧を返す。削除済みは除く。

    id・次の日付・頻度・金額・支払先・カテゴリ・口座・メモを含む。金額の符号はYNABの生のまま
    (支出はマイナス)。解約済みの定期支払いが残っていないかの確認や、削除の対象 id の特定に使う。
    """
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    scheduled = await client.list_scheduled_transactions(resolved_budget_id)
    return [
        {
            "id": t["id"],
            "date_first": t.get("date_first"),
            "date_next": t.get("date_next"),
            "frequency": t.get("frequency"),
            "account_name": t.get("account_name"),
            "payee_name": t.get("payee_name"),
            "category_name": t.get("category_name"),
            "amount_milliunits": t["amount"],
            "amount": aggregations.milli_to_currency(t["amount"]),
            "memo": t.get("memo"),
            "is_split": bool(t.get("subtransactions")),
        }
        for t in scheduled
    ]


@mcp.tool()
async def get_period_summary(
    ctx: Context,
    period: Literal["daily", "weekly", "monthly"],
    budget_id: str | None = None,
    date: str | None = None,
) -> dict:
    """期間(daily/weekly/monthly)の支出実績と、月次予算からの按分ペース指標を返す。

    date(YYYY-MM-DD、省略時は今日)を含む日・週・月が対象。週の始まりは環境変数
    YNAB_MCP_WEEK_START(既定は月曜)。振替は除き、収入も差し引いた正味の額を、支出を正として
    total_spent と by_category[].spent に返す(収入のほうが多いとマイナスになる)。
    ペース指標はYNABに存在しない週次/日次予算の代わりの参考値。按分のもとは今月の割り当て
    (非表示のカテゴリを除く)の合計で、過去の date を渡してもその月ではなく今月の予算で按分する。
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
