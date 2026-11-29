import calendar
import re
from datetime import date, timedelta
from typing import Literal, TypedDict

Period = Literal["daily", "weekly", "monthly"]

MILLIUNITS_PER_UNIT = 1000
PACE_NOTE = "月次予算からの按分による参考値。YNABに週次/日次予算は存在しない。"


def milli_to_currency(milliunits: int) -> float:
    return milliunits / MILLIUNITS_PER_UNIT


def normalize_month(month: str) -> str:
    """ "YYYY-MM" または "YYYY-MM-01" を、YNAB APIが受け取る "YYYY-MM-01" に揃える。"""
    matched = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])(-01)?", month)
    if not matched:
        raise ValueError(f"month は YYYY-MM か YYYY-MM-01 の形式で指定してください: {month!r}")
    return f"{matched[1]}-{matched[2]}-01"


def resolve_period_range(period: Period, on_date: date, week_start: int = 0) -> tuple[date, date]:
    """period種別と基準日から集計対象日付範囲(両端含む)を返す。

    week_start: 週開始曜日。0=月曜(date.weekday()と同じ規約)。

    weeklyが月をまたぐ場合、range自体は暦どおりの7日間をそのまま返す。
    どちらの月を基準にするかという判断はcalculate_pace側の責務。
    """
    if period == "daily":
        return on_date, on_date
    if period == "weekly":
        offset = (on_date.weekday() - week_start) % 7
        start = on_date - timedelta(days=offset)
        return start, start + timedelta(days=6)
    if period == "monthly":
        start = on_date.replace(day=1)
        last_day = calendar.monthrange(on_date.year, on_date.month)[1]
        return start, on_date.replace(day=last_day)
    raise ValueError(f"unknown period: {period!r}")


def is_transfer(transaction: dict) -> bool:
    return transaction.get("transfer_account_id") is not None


def filter_transactions(
    transactions: list[dict], start: date, end: date, category_id: str | None = None
) -> list[dict]:
    """期間([start, end]両端含む)・カテゴリでフィルタし、送金取引は常に除外する。"""
    out = []
    for t in transactions:
        if is_transfer(t):
            continue
        t_date = date.fromisoformat(t["date"])
        if not (start <= t_date <= end):
            continue
        if category_id is not None and t.get("category_id") != category_id:
            continue
        out.append(t)
    return out


class CategoryTotal(TypedDict):
    category_id: str | None
    category_name: str | None
    amount_milliunits: int
    amount: float


def summarize_by_category(transactions: list[dict]) -> list[CategoryTotal]:
    """カテゴリ別にamount(milliunits)をAPIの生符号のまま合算する(還付はネットする)。

    符号はYNAB APIの生の規約(支出がマイナス)を維持する。
    「支出が正」の規約に揃えるのは呼び出し側(tools.py)の責務。
    """
    totals: dict[str | None, int] = {}
    names: dict[str | None, str | None] = {}
    for t in transactions:
        cid = t.get("category_id")
        totals[cid] = totals.get(cid, 0) + t["amount"]
        names.setdefault(cid, t.get("category_name"))
    return [
        {
            "category_id": cid,
            "category_name": names[cid],
            "amount_milliunits": amt,
            "amount": milli_to_currency(amt),
        }
        for cid, amt in totals.items()
    ]


def total_spent(transactions: list[dict]) -> int:
    """非送金取引のネット支出をmilliunitsで返す(正=支出超過、負=還付超過)。"""
    return -sum(t["amount"] for t in transactions)


class PaceResult(TypedDict):
    monthly_budget: float
    monthly_budget_milliunits: int
    prorated_target: float
    prorated_target_milliunits: int
    note: str


def calculate_pace(
    period: Period,
    monthly_budgeted_milliunits: int,
    on_date: date,
    period_start: date,
    period_end: date,
) -> PaceResult:
    """月次予算からの按分ペース指標を計算する。

    weekly期間が月をまたぐ場合、on_dateが属する月のdays_in_monthを
    「当月」として日割り計算に使う(どちらの月を基準にするかは仕様上曖昧なため、
    この単純化を仕様として固定する)。period_daysは常に実日数を使う。
    """
    days_in_month = calendar.monthrange(on_date.year, on_date.month)[1]
    daily_budget = monthly_budgeted_milliunits / days_in_month
    if period == "monthly":
        prorated = float(monthly_budgeted_milliunits)
    else:
        period_days = (period_end - period_start).days + 1
        prorated = daily_budget * period_days
    prorated_m = round(prorated)
    return {
        "monthly_budget": milli_to_currency(monthly_budgeted_milliunits),
        "monthly_budget_milliunits": monthly_budgeted_milliunits,
        "prorated_target": milli_to_currency(prorated_m),
        "prorated_target_milliunits": prorated_m,
        "note": PACE_NOTE,
    }
