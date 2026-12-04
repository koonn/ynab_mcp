"""取引・予定取引の修正、取引の削除、支払先の名前変更の Tool(確認つき2段階)。

1. preview_*: 何も書かずに、対象の今の状態と「変える前→変えた後」(項目ごと)と確認トークンを返す。
2. apply_*: トークンを受けて、直前にキャッシュを使わず読み直し、プレビュー時から対象が変わって
   いたら何も書かずに止める。書いた後はキャッシュを使わず読み直して、頼んだとおりか照合した結果
   (confirmed / status / discrepancies)を返し、読み直した結果も変更記録(JSONL)に残す。

送信は自動で再送しない。確認できなかった場合は confirmed=false の「未確認」で返す。
振替・分割の取引は修正の対象外(取引の削除は警告つきで可)。YNAB_ALLOW_WRITE=1 のときだけ動く。
"""

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from mcp.server.fastmcp import Context

from . import create_plans, edit_plans, writes
from .client import YnabApiError
from .config import Settings, load_settings
from .server import mcp
from .tools import _amounts, _client, _resolve_budget_id
from .write_tools import RETRY_NOTE, _drift_error, _pending, _require_write, _try_log

FlagColor = Literal["red", "orange", "yellow", "green", "blue", "purple"]
Direction = Literal["expense", "income"]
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
    "まだ何も書き込んでいない。この内容(特に金額の符号と、変わる項目)をユーザーに見せ、"
    "明示的な同意を得てから {tool} に confirmation_token を渡すこと。同意が無ければ適用しない。"
)
DELETE_NOTE = (
    "まだ何も削除していない。消える内容をユーザーに見せ、明示的な同意を得てから "
    "apply_delete_transaction に confirmation_token を渡すこと。削除は元に戻せない。"
)


# --- 返却用の整形 -------------------------------------------------------------------


def _view(state: dict) -> dict:
    """取引・予定取引の状態を返却用に整える(金額は milliunits と通貨の両方、支出/収入つき)。"""
    view = dict(state)
    view.update(_amounts(state, "amount"))
    view["direction"] = edit_plans.direction_of(state["amount"])
    view["subtransactions"] = [
        {**sub, **_amounts(sub, "amount")} for sub in state.get("subtransactions", [])
    ]
    return view


def _change_view(change: dict) -> dict:
    if change["field"] != "amount":
        return change
    return {
        "field": "amount",
        "before": _view({"amount": change["before"]})["amount"],
        "after": _view({"amount": change["after"]})["amount"],
        "before_milliunits": change["before"],
        "after_milliunits": change["after"],
        "before_direction": edit_plans.direction_of(change["before"]),
        "after_direction": edit_plans.direction_of(change["after"]),
    }


async def _fresh_refs(client, budget_id: str) -> tuple[list[dict], list[dict], list[dict]]:
    accounts = await client.list_accounts(budget_id, fresh=True)
    groups = await client.get_categories(budget_id, fresh=True)
    payees = await client.list_payees(budget_id, fresh=True)
    return accounts, groups, payees


# --- 適用後の共通処理(読み直し・記録・結果) ------------------------------------------------


async def _send(settings: Settings, log_base: dict, send: Callable[[], Awaitable[Any]]) -> Any:
    """書き込みを1回だけ送る。失敗したら記録して、確認できていないことを伝えて投げ直す。"""
    try:
        return await send()
    except YnabApiError as e:
        _try_log(settings.write_log_path, {**log_base, "status": "send_failed", "error": str(e)})
        raise YnabApiError(
            f"送信が失敗しました: {e} 。反映されたかどうか確認できていません。{RETRY_NOTE}"
        ) from e


async def _reread(reread: Callable[[], Awaitable[dict | None]]) -> tuple[dict | None, str | None]:
    """キャッシュを使わず読み直す。(実体, 読めなかった理由) を返す。"""
    try:
        return await reread(), None
    except YnabApiError as e:
        return None, f"書き込み後の読み直しに失敗した: {e}"


def _finish(
    settings: Settings,
    log_base: dict,
    result: dict,
    status: str,
    discrepancies: list[dict],
    actual: Any,
    problem: str | None,
) -> dict:
    """読み直しの結果を変更記録に残し、status / confirmed / 食い違いを結果へ足して返す。"""
    log_error = _try_log(
        settings.write_log_path,
        {
            **log_base,
            "status": status,
            "discrepancies": discrepancies,
            "actual": actual,
            "problem": problem,
        },
    )
    result.update(
        {
            "applied": True,
            "status": status,
            "confirmed": status == "confirmed",
            "discrepancies": discrepancies,
        }
    )
    if status != "confirmed":
        reason = problem or "読み直した内容が頼んだ内容と食い違っている(discrepancies)。"
        result["warning"] = f"書き込みを送ったが、内容を確認できていない。{reason}{RETRY_NOTE}"
    if log_error:
        result["log_error"] = log_error
    return result


# --- 取引・予定取引の修正 -------------------------------------------------------------------


async def _preview_update(
    ctx: Context, scheduled: bool, target_id: str, request: dict, budget_id: str | None
) -> dict:
    _require_write()
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    if scheduled:
        target = await client.find_scheduled_transaction(resolved_budget_id, target_id)
    else:
        target = await client.find_transaction(resolved_budget_id, target_id)
    accounts, groups, payees = await _fresh_refs(client, resolved_budget_id)
    planner = edit_plans.plan_scheduled_edit if scheduled else edit_plans.plan_transaction_edit
    plan = planner(target, target_id, accounts, groups, payees, request, create_plans.today())

    kind = "scheduled_update" if scheduled else "transaction_update"
    token = _pending(ctx).issue(writes.PendingPlan(kind, resolved_budget_id, None, plan))
    apply_tool = "apply_update_scheduled_transaction" if scheduled else "apply_update_transaction"
    return {
        "confirmation_token": token,
        "expires_in_seconds": writes.TOKEN_TTL_SECONDS,
        "kind": kind,
        "budget_id": resolved_budget_id,
        "target_id": target_id,
        "changes": [_change_view(c) for c in plan["changes"]],
        "before": _view(plan["item"]),
        "after": _view(plan["after"]),
        "warnings": plan["warnings"],
        "note": PREVIEW_NOTE.format(tool=apply_tool),
    }


@mcp.tool()
async def preview_update_transaction(
    ctx: Context,
    transaction_id: str,
    date: str | None = None,
    direction: Direction | None = None,
    amount: float | None = None,
    account: str | None = None,
    category: str | None = None,
    payee: str | None = None,
    memo: str | None = None,
    flag_color: FlagColor | None = None,
    clear_flag: bool = False,
    cleared: Literal["uncleared", "cleared"] | None = None,
    approved: bool | None = None,
    budget_id: str | None = None,
) -> dict:
    """[書き込み・1段目] 1件の取引の修正をプレビューし、確認トークンを発行する。

    何も書き込まない。指定した項目だけ変え、指定しない項目は今のまま。結果は項目ごとの
    「変える前→変えた後」(changes)と、
    変更前後の全項目。transaction_id は list_transactions で調べる。
    金額を変えるときは amount(円・常に正)と direction(expense / income)を両方指定する。
    口座・カテゴリ・支払先は ID でも名前でも指定でき、名前が複数に当たるときはエラーで候補を返す
    (支払先が既存に無い名前なら新しい支払先として作られる。警告が出る)。memo は空文字でメモを消す。
    旗は flag_color で付け替え、clear_flag=true で外す。date は今日以前のみ(未来は拒む)。
    振替・分割の取引は対象外でエラー。結果をユーザーに見せて明示的な同意を得てから
    apply_update_transaction を呼ぶこと。
    """
    request = {
        "date": date,
        "direction": direction,
        "amount": amount,
        "account": account,
        "category": category,
        "payee": payee,
        "memo": memo,
        "flag_color": flag_color,
        "clear_flag": clear_flag,
        "cleared": cleared,
        "approved": approved,
    }
    return await _preview_update(ctx, False, transaction_id, request, budget_id)


@mcp.tool()
async def preview_update_scheduled_transaction(
    ctx: Context,
    scheduled_transaction_id: str,
    date: str | None = None,
    frequency: Frequency | None = None,
    direction: Direction | None = None,
    amount: float | None = None,
    account: str | None = None,
    category: str | None = None,
    payee: str | None = None,
    memo: str | None = None,
    flag_color: FlagColor | None = None,
    clear_flag: bool = False,
    budget_id: str | None = None,
) -> dict:
    """[書き込み・1段目] 1件の予定取引の修正をプレビューし、確認トークンを発行する。

    何も書き込まない。指定した項目だけ変え、指定しない項目は今のまま。結果は項目ごとの
    「変える前→変えた後」(changes)。scheduled_transaction_id は
    list_scheduled_transactions で調べる。
    date は次の日付(今日より後〜5年先まで)、frequency は never/daily/weekly/everyOtherWeek/
    twiceAMonth/every4Weeks/monthly/everyOtherMonth/every3Months/every4Months/twiceAYear/yearly/
    everyOtherYear。金額・口座・カテゴリ・支払先・メモ・旗の指定は
    preview_update_transaction と同じ。
    振替・分割の予定取引は対象外でエラー。結果をユーザーに見せて明示的な同意を得てから
    apply_update_scheduled_transaction を呼ぶこと。
    """
    request = {
        "date": date,
        "frequency": frequency,
        "direction": direction,
        "amount": amount,
        "account": account,
        "category": category,
        "payee": payee,
        "memo": memo,
        "flag_color": flag_color,
        "clear_flag": clear_flag,
    }
    return await _preview_update(ctx, True, scheduled_transaction_id, request, budget_id)


async def _apply_update(ctx: Context, token: str, scheduled: bool) -> dict:
    _require_write()
    settings = load_settings()
    kind = "scheduled_update" if scheduled else "transaction_update"
    pending = _pending(ctx).take(token, kinds=(kind,))
    client = _client(ctx)
    writes.ensure_log_writable(settings.write_log_path)

    budget_id, plan = pending.budget_id, pending.plan
    item = plan["item"]
    find = client.find_scheduled_transaction if scheduled else client.find_transaction
    to_state = writes.scheduled_state if scheduled else edit_plans.transaction_state

    # 直前にキャッシュを使わず読み直し、プレビュー時から対象・参照先が変わっていたら止める
    current = await find(budget_id, item["id"])
    accounts, groups, payees = await _fresh_refs(client, budget_id)
    now_state = None if current is None or current.get("deleted") else to_state(current)
    drift = writes.find_drift(
        plan["snapshot"], edit_plans.edit_snapshot(now_state, accounts, groups, payees, plan)
    )
    if drift:
        raise _drift_error(drift)

    log_base = {
        "kind": "scheduled_transaction_update" if scheduled else "transaction_update",
        "budget_id": budget_id,
        "target_id": item["id"],
        "before": item,
        "changes": plan["changes"],
        "requested": plan["body"],
    }
    update = client.update_scheduled_transaction if scheduled else client.update_transaction
    await _send(settings, log_base, lambda: update(budget_id, item["id"], plan["body"]))

    actual, problem = await _reread(lambda: find(budget_id, item["id"]))
    discrepancies: list[dict] = []
    status = "unconfirmed"
    if actual is not None:
        discrepancies = edit_plans.find_edit_discrepancies(plan["expected"], actual, scheduled)
        status = "mismatch" if discrepancies else "confirmed"
    elif problem is None:
        problem = "書き込み後の読み直しで対象が見つからない。"

    result = {
        "kind": kind,
        "budget_id": budget_id,
        "target_id": item["id"],
        "changes": [_change_view(c) for c in plan["changes"]],
        "requested_after": _view(plan["after"]),
    }
    return _finish(settings, log_base, result, status, discrepancies, actual, problem)


@mcp.tool()
async def apply_update_transaction(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの取引の修正を YNAB に書く。

    ユーザーがプレビュー内容に明示的に同意したときだけ呼ぶこと。トークンは1回限り・10分で失効。
    他の種類のトークンは使えない。直前にキャッシュを使わず読み直し、プレビュー時から対象が
    変わっていたら何も書かずに止める。書いた後に読み直して頼んだとおりか照合し、confirmed(true/
    false)と食い違いを返す。confirmed が false なら未確認なので、自動で再送せず YNAB で状態を
    確かめること。修正前後と読み直しの結果は変更記録に残る。
    """
    return await _apply_update(ctx, confirmation_token, scheduled=False)


@mcp.tool()
async def apply_update_scheduled_transaction(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの予定取引の修正を YNAB に書く。

    ユーザーがプレビュー内容に明示的に同意したときだけ呼ぶこと。トークンは1回限り・10分で失効。
    他の種類のトークンは使えない。直前にキャッシュを使わず読み直し、プレビュー時から対象が
    変わっていたら何も書かずに止める。書いた後に読み直して頼んだとおりか照合し、confirmed(true/
    false)と食い違いを返す。confirmed が false なら未確認なので、自動で再送せず YNAB で状態を
    確かめること。修正前後と読み直しの結果は変更記録に残る。
    """
    return await _apply_update(ctx, confirmation_token, scheduled=True)


# --- 取引の削除 -----------------------------------------------------------------------


@mcp.tool()
async def preview_delete_transaction(
    ctx: Context, transaction_id: str, budget_id: str | None = None
) -> dict:
    """[書き込み・1段目] 取引1件の削除をプレビューし、確認トークンを発行する。

    何も削除しない。消す対象の全項目(日付・金額・口座・カテゴリ・支払先・メモ・旗・分割)と
    確認トークンを返す。1回に1件だけ。対象の id は list_transactions で調べる。振替・分割の
    取引は警告つきで対象にできる(振替は相手側も消える)。結果をユーザーに見せて明示的な同意を
    得てから apply_delete_transaction を呼ぶこと。削除は元に戻せない(API に復元は無い)。
    """
    _require_write()
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    transaction = await client.find_transaction(resolved_budget_id, transaction_id)
    plan = edit_plans.plan_transaction_delete(transaction, transaction_id)
    token = _pending(ctx).issue(
        writes.PendingPlan("transaction_delete", resolved_budget_id, None, plan)
    )
    return {
        "confirmation_token": token,
        "expires_in_seconds": writes.TOKEN_TTL_SECONDS,
        "kind": "transaction_delete",
        "budget_id": resolved_budget_id,
        "transaction": _view(plan["item"]),
        "irreversible": True,
        "warnings": plan["warnings"],
        "note": DELETE_NOTE,
    }


@mcp.tool()
async def apply_delete_transaction(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの取引を YNAB から削除する。

    ユーザーがプレビュー内容に明示的に同意したときだけ呼ぶこと。削除は元に戻せない。
    トークンは1回限り・10分で失効。他の種類のトークンは使えない。直前にキャッシュを使わず読み直し、
    プレビュー時から1項目でも変わっていたら何も消さずに止める。削除の応答を確かめ、さらに読み直して
    消えたこと(または deleted=true)を確かめ、confirmed(true/false)で返す。消した全項目と読み直しの
    結果は変更記録に残る。confirmed が false なら未確認なので、自動で再送せず YNAB で確かめること。
    """
    _require_write()
    settings = load_settings()
    pending = _pending(ctx).take(confirmation_token, kinds=("transaction_delete",))
    client = _client(ctx)
    writes.ensure_log_writable(settings.write_log_path)

    budget_id, plan = pending.budget_id, pending.plan
    item = plan["item"]
    current = await client.find_transaction(budget_id, item["id"])
    drift = writes.find_drift(plan["snapshot"], edit_plans.delete_snapshot(current))
    if drift:
        raise _drift_error(drift)

    log_base = {
        "kind": "transaction_delete",
        "budget_id": budget_id,
        "target_id": item["id"],
        "transaction": item,
    }
    response = await _send(
        settings, log_base, lambda: client.delete_transaction(budget_id, item["id"])
    )
    response_deleted = bool(response.get("deleted"))

    actual, problem = await _reread(lambda: client.find_transaction(budget_id, item["id"]))
    discrepancies: list[dict] = []
    status = "unconfirmed"
    if problem is None:
        gone = actual is None or bool(actual.get("deleted"))
        status = "confirmed" if gone else "mismatch"
        if not gone:
            discrepancies = [{"field": "deleted", "requested": True, "actual": False}]
    result = {
        "kind": "transaction_delete",
        "budget_id": budget_id,
        "deleted": _view(item),
        "response_deleted": response_deleted,
        "confirmed_gone": status == "confirmed",
    }
    log_base["response_deleted"] = response_deleted
    return _finish(settings, log_base, result, status, discrepancies, actual, problem)


# --- 支払先の名前変更 -----------------------------------------------------------------


@mcp.tool()
async def preview_rename_payee(
    ctx: Context, payee: str, new_name: str, budget_id: str | None = None
) -> dict:
    """[書き込み・1段目] 支払先1件の名前変更をプレビューし、確認トークンを発行する。

    何も書き込まない。payee は ID または名前(list_payees で調べる)で、名前が複数に当たるときは
    エラーで候補を返す。new_name が別の支払先と同じ(大文字小文字は区別されない)・YNAB 予約の名前
    (Transfer : など)で始まる・今と同じ、のときはエラー。振替の支払先は対象外。変わるのは
    この支払先の名前で、過去の取引の支払先名も同時に新しい名前で表示される。
    結果をユーザーに見せて明示的な同意を得てから apply_rename_payee を呼ぶこと。
    """
    _require_write()
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    payees = await client.list_payees(resolved_budget_id, fresh=True)
    plan = edit_plans.plan_payee_rename(payees, payee, new_name)
    token = _pending(ctx).issue(writes.PendingPlan("payee_rename", resolved_budget_id, None, plan))
    return {
        "confirmation_token": token,
        "expires_in_seconds": writes.TOKEN_TTL_SECONDS,
        "kind": "payee_rename",
        "budget_id": resolved_budget_id,
        "payee_id": plan["item"]["id"],
        "change": {"field": "name", "before": plan["before"], "after": plan["after"]},
        "note": PREVIEW_NOTE.format(tool="apply_rename_payee"),
    }


@mcp.tool()
async def apply_rename_payee(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの支払先の名前変更を YNAB に書く。

    ユーザーがプレビュー内容に明示的に同意したときだけ呼ぶこと。トークンは1回限り・10分で失効。
    他の種類のトークンは使えない。直前にキャッシュを使わず読み直し、支払先が変わっていたり新しい
    名前を別の支払先が使い始めていたら何も書かずに止める。書いた後に読み直して照合し、
    confirmed(true/false)と食い違いを返す。confirmed が false なら未確認なので、自動で再送せず
    YNAB で確かめること。変更前後と読み直しの結果は変更記録に残る。
    """
    _require_write()
    settings = load_settings()
    pending = _pending(ctx).take(confirmation_token, kinds=("payee_rename",))
    client = _client(ctx)
    writes.ensure_log_writable(settings.write_log_path)

    budget_id, plan = pending.budget_id, pending.plan
    item = plan["item"]
    payees = await client.list_payees(budget_id, fresh=True)
    drift = writes.find_drift(
        plan["snapshot"], edit_plans.payee_rename_snapshot(payees, item["id"], plan["after"])
    )
    if drift:
        raise _drift_error(drift)

    log_base = {
        "kind": "payee_rename",
        "budget_id": budget_id,
        "target_id": item["id"],
        "before": plan["before"],
        "requested": plan["body"],
    }
    await _send(
        settings, log_base, lambda: client.update_payee(budget_id, item["id"], plan["body"])
    )

    async def reread():
        return edit_plans.find_payee(await client.list_payees(budget_id, fresh=True), item["id"])

    actual, problem = await _reread(reread)
    discrepancies: list[dict] = []
    status = "unconfirmed"
    if actual is not None:
        discrepancies = edit_plans.find_payee_discrepancies(plan, actual)
        status = "mismatch" if discrepancies else "confirmed"
    elif problem is None:
        problem = "書き込み後の読み直しで支払先が見つからない。"
    result = {
        "kind": "payee_rename",
        "budget_id": budget_id,
        "payee_id": item["id"],
        "change": {"field": "name", "before": plan["before"], "after": plan["after"]},
    }
    return _finish(settings, log_base, result, status, discrepancies, actual, problem)
