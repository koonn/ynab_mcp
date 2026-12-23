"""取引・予定取引の作成 Tool(確認つき2段階)。

1. preview_create_transaction / preview_create_scheduled_transaction: 何も書かずに、解決済みの
   内容(口座名・カテゴリ名とグループ名・支払先・日付・頻度・符号つき金額など)と確認トークンを返す。
2. apply_create_transaction / apply_create_scheduled_transaction: トークンを受けて作成し、
   キャッシュを使わず読み直して照合する。頼んだとおりと確かめられたときだけ applied=true。
   status は confirmed / mismatch / unconfirmed / send_failed。

金額は amount(円・常に正)と direction(expense / income)で受ける。符号は direction だけで決まる。
作成の送信は自動で再送しない(送ったか不明な失敗を繰り返すと二重入力になるため)。
振替・分割は対象外。YNAB_ALLOW_WRITE=1 のときだけ動く。
"""

from typing import Literal

from mcp.server.fastmcp import Context

from . import create_plans, writes
from .apply_flow import (
    Attempt,
    Unverifiable,
    apply_once,
    require_amount,
    require_entity,
    require_fields,
    since_date_hint,
)
from .client import YnabClient
from .config import load_settings
from .server import mcp
from .tools import _amounts, _client, _resolve_budget_id
from .write_tools import _drift_error, _pending, _require_write

Direction = Literal["expense", "income"]
FlagColor = Literal["red", "orange", "yellow", "green", "blue", "purple"]
Frequency = Literal[
    "never",
    "daily",
    "weekly",
    "everyOtherWeek",
    "twiceAMonth",
    "every4Weeks",
    "monthly",
    "everyOtherMonth",
    "every3Months",
    "every4Months",
    "twiceAYear",
    "yearly",
    "everyOtherYear",
]

PREVIEW_NOTE = (
    "まだ何も作成していない。この内容(特に金額の符号=支出か収入か)をユーザーに見せ、"
    "明示的な同意を得てから {tool} に confirmation_token を渡すこと。同意が無ければ適用しない。"
)
VIEW_KEYS = (
    "account_id",
    "account_name",
    "category_id",
    "category_name",
    "category_group_name",
    "payee_name",
    "direction",
    "date",
    "frequency",
    "memo",
    "flag_color",
    "cleared",
    "approved",
)


def _view(item: dict) -> dict:
    view = {k: item[k] for k in VIEW_KEYS if k in item}
    view.update(_amounts(item, "amount"))
    return view


async def _preview(ctx: Context, kind: str, planner, request: dict, budget_id, note_tool: str):
    _require_write()
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    accounts = await client.list_accounts(resolved_budget_id, fresh=True)
    groups = await client.get_categories(resolved_budget_id, fresh=True)
    plan = planner(accounts, groups, request, create_plans.today())
    token = _pending(ctx).issue(writes.PendingPlan(kind, resolved_budget_id, None, plan))
    return {
        "confirmation_token": token,
        "expires_in_seconds": writes.TOKEN_TTL_SECONDS,
        "kind": kind,
        "budget_id": resolved_budget_id,
        "to_create": _view(plan["item"]),
        "warnings": plan["warnings"],
        "note": PREVIEW_NOTE.format(tool=note_tool),
    }


@mcp.tool()
async def preview_create_transaction(
    ctx: Context,
    account: str,
    date: str,
    direction: Direction,
    amount: float,
    payee_name: str,
    category: str | None = None,
    memo: str | None = None,
    flag_color: FlagColor | None = None,
    cleared: Literal["uncleared", "cleared"] = "uncleared",
    approved: bool = True,
    transfer_account: str | None = None,
    subtransactions: list[dict] | None = None,
    budget_id: str | None = None,
) -> dict:
    """[書き込み・1段目] 普通の取引(今日以前の日付)の作成をプレビューし、確認トークンを発行する。

    何も書き込まない。口座・カテゴリは ID でも名前でも指定でき、名前が複数に当たるときはエラーで
    候補を返す。amount は円で常に正の額、支出か収入かは direction で明示する(支出は expense)。
    日付は YYYY-MM-DD で今日以前のみ。未来の日付は予定取引(preview_create_scheduled_transaction)
    を使う。振替(transfer_account)・分割(subtransactions)は対象外でエラーになる。
    結果(特に金額の符号)をユーザーに見せ、明示的な同意を得てから
    apply_create_transaction を呼ぶこと。
    """
    request = {
        "account": account,
        "date": date,
        "direction": direction,
        "amount": amount,
        "payee_name": payee_name,
        "category": category,
        "memo": memo,
        "flag_color": flag_color,
        "cleared": cleared,
        "approved": approved,
        "transfer_account": transfer_account,
        "subtransactions": subtransactions,
    }
    return await _preview(
        ctx,
        "transaction_create",
        create_plans.plan_create_transaction,
        request,
        budget_id,
        "apply_create_transaction",
    )


@mcp.tool()
async def preview_create_scheduled_transaction(
    ctx: Context,
    account: str,
    date: str,
    frequency: Frequency,
    direction: Direction,
    amount: float,
    payee_name: str,
    category: str | None = None,
    memo: str | None = None,
    flag_color: FlagColor | None = None,
    transfer_account: str | None = None,
    subtransactions: list[dict] | None = None,
    budget_id: str | None = None,
) -> dict:
    """[書き込み・1段目] 予定取引(将来の1回きり・繰り返し)の作成をプレビューし、トークンを発行する。

    何も書き込まない。date は最初の日付(YYYY-MM-DD)で、今日より後〜5年先まで。frequency の
    never は1回きり。amount は円で常に正の額、支出か収入かは direction で明示する。
    口座・カテゴリは ID でも名前でも指定できる。
    振替・分割は対象外。結果をユーザーに見せ、明示的な同意を得てから
    apply_create_scheduled_transaction を呼ぶこと。
    """
    request = {
        "account": account,
        "date": date,
        "frequency": frequency,
        "direction": direction,
        "amount": amount,
        "payee_name": payee_name,
        "category": category,
        "memo": memo,
        "flag_color": flag_color,
        "transfer_account": transfer_account,
        "subtransactions": subtransactions,
    }
    return await _preview(
        ctx,
        "scheduled_create",
        create_plans.plan_create_scheduled,
        request,
        budget_id,
        "apply_create_scheduled_transaction",
    )


async def _apply(ctx: Context, token: str, kind: str, scheduled: bool) -> dict:
    _require_write()
    settings = load_settings()
    pending = _pending(ctx).take(token, kinds=(kind,))
    client: YnabClient = _client(ctx)
    writes.ensure_log_writable(settings.write_log_path)

    budget_id, plan = pending.budget_id, pending.plan
    item = plan["item"]

    # 口座・カテゴリが、プレビュー時と同じく使えるままか(キャッシュを使わず)
    accounts = await client.list_accounts(budget_id, fresh=True)
    groups = await client.get_categories(budget_id, fresh=True)
    now = create_plans.create_snapshot(accounts, groups, item["account_id"], item["category_id"])
    drift = writes.find_drift(plan["snapshot"], now)
    if drift:
        raise _drift_error(drift)

    log_kind = "scheduled_transaction_create" if scheduled else "transaction_create"
    log_base = {"kind": log_kind, "budget_id": budget_id, "requested": item}
    key = "scheduled_transaction" if scheduled else "transaction"
    create = client.create_scheduled_transaction if scheduled else client.create_transaction
    body = (create_plans.scheduled_body if scheduled else create_plans.transaction_body)(item)
    get = client.get_scheduled_transaction if scheduled else client.get_transaction
    extra = {"created_id": None, "applied_payee_name": None}
    requested_view = _view(item)

    async def check(response, found):
        if response is None:
            raise Unverifiable("応答が無いため作成された id が分からず、読み直せない。")
        created = response.get(key) or {}
        created_id = created.get("id") or next(iter(response.get("transaction_ids") or []), None)
        if not isinstance(created_id, str) or not created_id:
            raise Unverifiable("API の応答に作成された id が無く、読み直せない。")
        extra["created_id"] = created_id
        found["actual"] = actual = await get(budget_id, created_id)
        require_entity(actual, created_id)
        require_fields(actual, create_plans.compared_fields(scheduled))
        require_amount(actual, "amount")
        extra["applied_payee_name"] = actual["payee_name"]
        return create_plans.find_discrepancies(item, actual, scheduled)

    outcome = await apply_once(
        Attempt(settings.write_log_path, log_base),
        lambda: create(budget_id, body),
        check,
        extra,
        hint="" if scheduled else since_date_hint(item["date"]),
    )
    return {
        "kind": kind,
        "budget_id": budget_id,
        "requested": requested_view,
        **outcome,
    }


@mcp.tool()
async def apply_create_transaction(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの取引を YNAB に作成する。

    ユーザーがプレビュー内容に明示的に同意したときだけ呼ぶこと。トークンは1回限り・10分で失効。
    作成後にキャッシュを使わず読み直して頼んだとおりと確かめられたときだけ applied=true・
    status="confirmed"。それ以外は applied=false で、status は mismatch / unconfirmed /
    send_failed(YNAB が断った)。applied=false でも作られていることがあるので、自動で再送せず、
    YNAB で状態を確かめるまで送り直さないこと(二重入力防止)。
    """
    return await _apply(ctx, confirmation_token, "transaction_create", scheduled=False)


@mcp.tool()
async def apply_create_scheduled_transaction(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの予定取引を YNAB に作成する。

    ユーザーがプレビュー内容に明示的に同意したときだけ呼ぶこと。トークンは1回限り・10分で失効。
    作成後にキャッシュを使わず読み直して頼んだとおりと確かめられたときだけ applied=true・
    status="confirmed"。それ以外は applied=false で、status は mismatch / unconfirmed /
    send_failed(YNAB が断った)。applied=false でも作られていることがあるので、自動で再送せず、
    YNAB で状態を確かめるまで送り直さないこと(二重入力防止)。
    """
    return await _apply(ctx, confirmation_token, "scheduled_create", scheduled=True)
