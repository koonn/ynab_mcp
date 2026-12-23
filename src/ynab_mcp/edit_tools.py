"""取引・予定取引の修正、取引の削除、支払先の名前変更の Tool(確認つき2段階)。

1. preview_*: 何も書かずに、対象の今の状態と「変える前→変えた後」(項目ごと)と確認トークンを返す。
2. apply_*: トークンを受けて、直前にキャッシュを使わず読み直し、プレビュー時から対象が変わって
   いたら何も書かずに止める。書いた後はキャッシュを使わず読み直して、頼んだとおりか照合した結果
   (confirmed / status / discrepancies)を返し、読み直した結果も変更記録(JSONL)に残す。

applied=true は confirmed のときだけ。status は confirmed / mismatch(読み直すと違う) /
unconfirmed(確かめられない) / send_failed(YNAB が断った)。送る直前と読み直しの後の2行を記録する。
送った後は例外にしない。送信は自動で再送しない。
振替・分割の取引は修正の対象外(取引の削除は警告つきで可)。YNAB_ALLOW_WRITE=1 のときだけ動く。
"""

from typing import Literal

from mcp.server.fastmcp import Context

from . import create_plans, edit_plans, writes
from .apply_flow import (
    Attempt,
    Unverifiable,
    apply_once,
    require_amount,
    require_entity,
    require_fields,
    since_date_hint,
)
from .client import YnabNotFoundError
from .config import load_settings
from .server import mcp
from .tools import _amounts, _client, _resolve_budget_id
from .write_tools import _drift_error, _pending, _require_write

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

    extra = {"applied_payee_name": None}
    new_date = next((c["after"] for c in plan["changes"] if c["field"] == "date"), None)
    if scheduled:
        extra.update(date_first=None, date_next=None)

    async def check(_response, found):
        found["actual"] = actual = await find(budget_id, item["id"])
        if actual is None:
            raise Unverifiable("書き込み後の読み直しで対象が見つからない。")
        require_entity(actual, item["id"])
        fields = [*plan["expected"], "payee_name", "transfer_account_id", "deleted"]
        if scheduled:
            fields.append("date_first")
        require_fields(actual, fields)
        require_amount(actual, "amount")
        extra["applied_payee_name"] = actual["payee_name"]
        if scheduled:
            extra.update(date_first=actual["date_first"], date_next=actual["date_next"])
        found_diff = edit_plans.find_edit_discrepancies(plan["expected"], actual, scheduled)
        # 初回日だけが指定日になった場合は、次回の予定に反映されたとは言えないが、違うとも言えない
        if (
            scheduled
            and new_date is not None
            and [d["field"] for d in found_diff] == ["date_next"]
            and actual["date_first"] == new_date
        ):
            raise Unverifiable(
                f"date_first は指定日だが、次回日が違う(指定日 {new_date}、"
                f"date_first {actual['date_first']}、date_next {actual['date_next']})。"
            )
        return found_diff

    result = {
        "kind": kind,
        "budget_id": budget_id,
        "target_id": item["id"],
        "changes": [_change_view(c) for c in plan["changes"]],
        "requested_after": _view(plan["after"]),
    }
    outcome = await apply_once(
        Attempt(settings.write_log_path, log_base),
        lambda: update(budget_id, item["id"], plan["body"]),
        check,
        extra,
        # 日付を変える場合は、変更前後の早いほうから
        hint="" if scheduled else since_date_hint(item["date"], plan["body"]["date"]),
    )
    return {**result, **outcome}


@mcp.tool()
async def apply_update_transaction(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの取引の修正を YNAB に書く。

    ユーザーがプレビュー内容に明示的に同意したときだけ呼ぶこと。トークンは1回限り・10分で失効。
    他の種類のトークンは使えない。直前にキャッシュを使わず読み直し、プレビュー時から対象が
    変わっていたら何も書かずに止める。書いた後に読み直して頼んだとおりと確かめられたときだけ
    applied=true・status="confirmed"。それ以外は applied=false で、status は mismatch(読み直すと
    違う。discrepancies) / unconfirmed(確かめられない) / send_failed(YNAB が断った)。
    自動で再送せず、YNAB で状態を確かめるまで送り直さないこと。修正前後と結果は変更記録に残る。
    """
    return await _apply_update(ctx, confirmation_token, scheduled=False)


@mcp.tool()
async def apply_update_scheduled_transaction(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの予定取引の修正を YNAB に書く。

    ユーザーがプレビュー内容に明示的に同意したときだけ呼ぶこと。トークンは1回限り・10分で失効。
    他の種類のトークンは使えない。直前にキャッシュを使わず読み直し、プレビュー時から対象が
    変わっていたら何も書かずに止める。書いた後に読み直して頼んだとおりと確かめられたときだけ
    applied=true・status="confirmed"。それ以外は applied=false で、status は mismatch(読み直すと
    違う。discrepancies) / unconfirmed(確かめられない) / send_failed(YNAB が断った)。
    自動で再送せず、YNAB で状態を確かめるまで送り直さないこと。修正前後と結果は変更記録に残る。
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
    プレビュー時から1項目でも変わっていたら何も消さずに止める。削除の後に読み直し、404 か、id が
    一致して deleted=true のときだけ applied=true・status="confirmed"(対象は deleted)。それ以外は
    applied=false(対象は target)で、status は mismatch(まだ残っている) / unconfirmed(確かめ
    られない) / send_failed(YNAB が断った)。自動で再送せず、YNAB で状態を確かめるまで
    送り直さないこと。消す全項目と結果は変更記録に残る。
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
    extra = {"response_deleted": None}
    deleted_view = _view(item)

    async def send():
        response = await client.delete_transaction(budget_id, item["id"])
        # 外から来た値はそのまま持ち回らない。真偽値のときだけ使う(消えた証拠にはしない)
        value = response.get("deleted") if isinstance(response, dict) else None
        if isinstance(value, bool):
            extra["response_deleted"] = value

    async def check(_response, found):
        # find_transaction は使わない(200 の null と 404 がどちらも None になるため)
        try:
            actual = await client.get_transaction(budget_id, item["id"])
        except YnabNotFoundError:
            return []
        found["actual"] = actual
        require_entity(actual, item["id"])
        if not isinstance(actual.get("deleted"), bool):
            raise Unverifiable("読み直しの応答から削除されたかどうかを読み取れない。")
        if actual["deleted"]:
            return []
        return [{"field": "deleted", "requested": True, "actual": False}]

    outcome = await apply_once(
        Attempt(settings.write_log_path, log_base),
        send,
        check,
        extra,
        hint=since_date_hint(item["date"]),
    )
    gone = outcome["confirmed"]
    return {
        "kind": "transaction_delete",
        "budget_id": budget_id,
        "deleted" if gone else "target": deleted_view,
        "confirmed_gone": gone,
        **outcome,
    }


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
    名前を別の支払先が使い始めていたら何も書かずに止める。書いた後に読み直して頼んだとおりと
    確かめられたときだけ applied=true・status="confirmed"。それ以外は applied=false で、status は
    mismatch / unconfirmed / send_failed。自動で再送せず、YNAB で確かめるまで送り直さないこと。
    変更前後と結果は変更記録に残る。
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

    async def check(_response, found):
        payees = await client.list_payees(budget_id, fresh=True)
        found["actual"] = actual = edit_plans.find_payee(payees, item["id"])
        if actual is None:
            raise Unverifiable("書き込み後の読み直しで支払先が見つからない。")
        require_fields(actual, ["name", "hidden", "deleted"])
        return edit_plans.find_payee_discrepancies(plan, actual)

    outcome = await apply_once(
        Attempt(settings.write_log_path, log_base),
        lambda: client.update_payee(budget_id, item["id"], plan["body"]),
        check,
    )
    return {
        "kind": "payee_rename",
        "budget_id": budget_id,
        "payee_id": item["id"],
        "change": {"field": "name", "before": plan["before"], "after": plan["after"]},
        **outcome,
    }
