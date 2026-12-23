"""予算の割り当て・目標の書き込みと、予定取引の削除の Tool(確認つき2段階)。

1. preview_assignments / preview_targets: 何も書かずに「今の値 → 新しい値」を返し、
   確認トークンを発行する。
2. apply_budget_changes: トークンを受け取り、プレビュー後に YNAB 側が変わっていないことを
   確かめてから書く。

予定取引の削除は別の組: preview_delete_scheduled_transaction → apply_delete_scheduled_transaction。
確認トークンは種類ごとに別で、割り当て・目標のトークンでは削除できず、逆もできない。

どれも環境変数 YNAB_ALLOW_WRITE=1 のときだけ動く。記録済みの取引・カテゴリ・口座・予算の削除や、
予定取引の作成・編集は扱わない。
"""

from typing import Any, Literal, NotRequired, TypedDict
from uuid import uuid4

from mcp.server.fastmcp import Context

from . import aggregations, writes
from .client import (
    WRITE_DISABLED_MESSAGE,
    YnabApiError,
    YnabClient,
    YnabNotFoundError,
)
from .config import load_settings
from .server import mcp
from .tools import _amounts, _client, _resolve_budget_id

APPLY_NOTE = (
    "まだ何も書き込んでいない。この内容をユーザーに見せ、明示的な同意を得てから "
    "apply_budget_changes に confirmation_token を渡すこと。同意が無ければ適用しない。"
)

RETRY_NOTE = (
    "自動で再送しない。二重入力・二重適用を避けるため、YNAB(list_transactions / "
    "list_scheduled_transactions / list_payees)で実際の状態を確かめてから、"
    "必要ならプレビューからやり直すこと。"
)


class AssignmentChange(TypedDict):
    """割り当ての変更1件。

    金額は budgeted / budgeted_milliunits / delta / delta_milliunits のどれか1つ。
    """

    category_id: str
    budgeted: NotRequired[float]
    budgeted_milliunits: NotRequired[int]
    delta: NotRequired[float]
    delta_milliunits: NotRequired[int]


class TargetChange(TypedDict):
    """目標の変更1件。指定しなかった項目は変えない。clear_target=true で目標を外す。"""

    category_id: str
    goal_target: NotRequired[float]
    goal_target_milliunits: NotRequired[int]
    goal_target_date: NotRequired[str]
    goal_needs_whole_amount: NotRequired[bool]
    goal_frequency: NotRequired[Literal["monthly", "weekly", "yearly"]]
    clear_target: NotRequired[bool]


def _require_write() -> None:
    if not load_settings().allow_write:
        raise YnabApiError(WRITE_DISABLED_MESSAGE)


def _pending(ctx: Context) -> writes.PendingStore:
    return ctx.request_context.lifespan_context.pending


def _goal_view(goal: dict) -> dict:
    """目標の状態・変更内容を返却用に整える(goal_target は milliunits と通貨の両方)。"""
    if "goal_target" not in goal:
        return dict(goal)
    view = {k: v for k, v in goal.items() if k != "goal_target"}
    target = goal["goal_target"]
    view["goal_target_milliunits"] = target
    view["goal_target"] = None if target is None else aggregations.milli_to_currency(target)
    return view


def _before_after(before: int, after: int) -> dict:
    values = {"before": before, "after": after, "difference": after - before}
    return _amounts(values, "before", "after", "difference")


@mcp.tool()
async def preview_assignments(
    ctx: Context, month: str, changes: list[AssignmentChange], budget_id: str | None = None
) -> dict:
    """[書き込み・1段目] 指定月の割り当て(Assigned)変更をプレビューし、確認トークンを発行する。

    何も書き込まない。各カテゴリの今の額 → 新しい額と、その月の Ready to Assign の変化
    (見込み)を返す。金額は budgeted(設定後の額)か delta(増減)で、通貨単位か *_milliunits。
    「AからBへ5,000円移す」は [{A, delta: -5000}, {B, delta: 5000}] の2件で表す。
    結果をユーザーに見せて同意を得てから apply_budget_changes を呼ぶこと。
    """
    _require_write()
    client = _client(ctx)
    normalized_month = aggregations.normalize_month(month)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    month_detail = await client.get_month(resolved_budget_id, normalized_month, fresh=True)
    plan = writes.plan_assignments(month_detail, list(changes))

    token = _pending(ctx).issue(
        writes.PendingPlan("assignments", resolved_budget_id, normalized_month, plan)
    )
    return {
        "confirmation_token": token,
        "expires_in_seconds": writes.TOKEN_TTL_SECONDS,
        "kind": "assignments",
        "budget_id": resolved_budget_id,
        "month": normalized_month,
        "changes": [
            {
                "category_id": i["category_id"],
                "category_name": i["category_name"],
                "category_group_name": i["category_group_name"],
                **_before_after(i["before"], i["after"]),
            }
            for i in plan["items"]
        ],
        "ready_to_assign": _before_after(
            plan["ready_to_assign_before"], plan["ready_to_assign_after"]
        ),
        "warnings": [
            f"{i['category_name']} の割り当てがマイナスになる"
            f"({aggregations.milli_to_currency(i['after'])})。"
            for i in plan["items"]
            if i["after"] < 0
        ],
        "note": APPLY_NOTE,
    }


@mcp.tool()
async def preview_targets(
    ctx: Context, changes: list[TargetChange], budget_id: str | None = None
) -> dict:
    """[書き込み・1段目] カテゴリの目標(ターゲット)変更をプレビューし、確認トークンを発行する。

    何も書き込まない。各カテゴリの今の目標と、送る変更内容を返す。goal_target は通貨単位か
    goal_target_milliunits。goal_frequency(monthly/weekly/yearly)を指定すると既存の目標を
    その周期の NEED 目標に置き換える(yearly は goal_target_date 必須)。
    結果をユーザーに見せて同意を得てから apply_budget_changes を呼ぶこと。
    """
    _require_write()
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    groups = await client.get_categories(resolved_budget_id, fresh=True)
    plan = writes.plan_targets(groups, list(changes))

    token = _pending(ctx).issue(writes.PendingPlan("targets", resolved_budget_id, None, plan))
    return {
        "confirmation_token": token,
        "expires_in_seconds": writes.TOKEN_TTL_SECONDS,
        "kind": "targets",
        "budget_id": resolved_budget_id,
        "changes": [
            {
                "category_id": i["category_id"],
                "category_name": i["category_name"],
                "category_group_name": i["category_group_name"],
                "before": _goal_view(i["before"]),
                "requested": _goal_view(i["body"]),
            }
            for i in plan["items"]
        ],
        "note": APPLY_NOTE,
    }


@mcp.tool()
async def apply_budget_changes(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの変更を YNAB に書き込む。

    ユーザーがプレビュー内容に同意したときだけ呼ぶこと。トークンは1回限り・10分で失効。
    プレビュー後に YNAB 側の値(対象カテゴリの額・目標、その月の Ready to Assign)が
    変わっていたら何も書かずに止める。適用後は読み直して反映後の値を返す。
    """
    _require_write()
    settings = load_settings()
    pending = _pending(ctx).take(confirmation_token, kinds=("assignments", "targets"))
    client = _client(ctx)
    writes.ensure_log_writable(settings.write_log_path)
    if pending.kind == "assignments":
        return await _apply_assignments(client, pending, settings.write_log_path)
    return await _apply_targets(client, pending, settings.write_log_path)


DELETE_NOTE = (
    "まだ何も削除していない。この内容(消す対象の全項目)をユーザーに見せ、明示的な同意を得てから "
    "apply_delete_scheduled_transaction に confirmation_token を渡すこと。"
    "削除は元に戻せない。同意が無ければ適用しない。"
)


DELETE_UNCONFIRMED_NOTE = (
    "失敗と決まったわけではない。削除を再送しない(このToolでも、プレビューからのやり直しでも)。"
    "YNAB の画面か読み直し(list_scheduled_transactions)で状態を確かめ、ユーザーに伝えること。"
)


def _drift_error(drift: list[dict]) -> YnabApiError:
    return YnabApiError(
        "プレビューの後に YNAB 側の値が変わったため、何も書き込まずに中止しました。"
        f"プレビューからやり直してください。変わった項目: {drift}"
    )


def _partial_error(done: list[str], error: Exception) -> YnabApiError:
    return YnabApiError(
        f"途中で失敗しました: {error} 。適用済み(記録済み)のカテゴリ: {done or 'なし'}。"
        "残りは書き込んでいません。get_categories で状態を確かめてください。"
    )


async def _apply_assignments(client: YnabClient, pending: writes.PendingPlan, log_path) -> dict:
    plan, budget_id, month = pending.plan, pending.budget_id, pending.month
    category_ids = [i["category_id"] for i in plan["items"]]
    current = await client.get_month(budget_id, month, fresh=True)
    drift = writes.find_drift(plan["snapshot"], writes.assignment_snapshot(current, category_ids))
    if drift:
        raise _drift_error(drift)

    done: list[str] = []
    for item in plan["items"]:
        try:
            await client.update_month_category(budget_id, month, item["category_id"], item["after"])
        except YnabApiError as e:
            raise _partial_error(done, e) from e
        writes.append_log(
            log_path,
            {
                "kind": "assignment",
                "budget_id": budget_id,
                "month": month,
                "category_id": item["category_id"],
                "category_name": item["category_name"],
                "before_milliunits": item["before"],
                "after_milliunits": item["after"],
            },
        )
        done.append(item["category_name"])

    reread = await client.get_month(budget_id, month, fresh=True)
    by_id = {c["id"]: c for c in reread["categories"]}
    return {
        "applied": True,
        "kind": "assignments",
        "budget_id": budget_id,
        "month": month,
        "changes": [
            {
                "category_id": i["category_id"],
                "category_name": i["category_name"],
                **_amounts(
                    {
                        "before": i["before"],
                        "requested": i["after"],
                        "now": by_id[i["category_id"]]["budgeted"],
                    },
                    "before",
                    "requested",
                    "now",
                ),
                "matches_request": by_id[i["category_id"]]["budgeted"] == i["after"],
            }
            for i in plan["items"]
        ],
        "ready_to_assign": _amounts(
            {"before": plan["ready_to_assign_before"], "now": reread["to_be_budgeted"]},
            "before",
            "now",
        ),
    }


async def _apply_targets(client: YnabClient, pending: writes.PendingPlan, log_path) -> dict:
    plan, budget_id = pending.plan, pending.budget_id
    category_ids = [i["category_id"] for i in plan["items"]]
    current = await client.get_categories(budget_id, fresh=True)
    drift = writes.find_drift(plan["snapshot"], writes.target_snapshot(current, category_ids))
    if drift:
        raise _drift_error(drift)

    done: list[str] = []
    for item in plan["items"]:
        try:
            await client.update_category(budget_id, item["category_id"], item["body"])
        except YnabApiError as e:
            raise _partial_error(done, e) from e
        writes.append_log(
            log_path,
            {
                "kind": "target",
                "budget_id": budget_id,
                "month": None,
                "category_id": item["category_id"],
                "category_name": item["category_name"],
                "before": item["before"],
                "after": item["body"],
            },
        )
        done.append(item["category_name"])

    reread = await client.get_categories(budget_id, fresh=True)
    by_id = {c["id"]: c for g in reread for c in g.get("categories", [])}
    return {
        "applied": True,
        "kind": "targets",
        "budget_id": budget_id,
        "changes": [
            {
                "category_id": i["category_id"],
                "category_name": i["category_name"],
                "before": _goal_view(i["before"]),
                "requested": _goal_view(i["body"]),
                "now": _goal_view(writes.goal_state(by_id[i["category_id"]])),
            }
            for i in plan["items"]
        ],
    }


# --- 予定取引の削除 -----------------------------------------------------------------


def _scheduled_view(state: dict) -> dict:
    """予定取引の全項目を返却用に整える(金額は milliunits と通貨の両方)。"""
    view = dict(state)
    view.update(_amounts(state, "amount"))
    view["subtransactions"] = [
        {**sub, **_amounts(sub, "amount")} for sub in state["subtransactions"]
    ]
    return view


@mcp.tool()
async def preview_delete_scheduled_transaction(
    ctx: Context, scheduled_transaction_id: str, budget_id: str | None = None
) -> dict:
    """[書き込み・1段目] 予定取引1件の削除をプレビューし、確認トークンを発行する。

    何も削除しない。消す対象の全項目(次の日付・頻度・金額・支払先・カテゴリ・口座・メモ・分割)と
    確認トークンを返す。1回に1件だけ。対象の id は list_scheduled_transactions で調べる。
    結果をユーザーに見せて明示的な同意を得てから apply_delete_scheduled_transaction を呼ぶこと。
    削除は元に戻せない(YNAB の API に復元は無い)。
    """
    _require_write()
    client = _client(ctx)
    resolved_budget_id = await _resolve_budget_id(client, budget_id)
    scheduled = await client.list_scheduled_transactions(resolved_budget_id, fresh=True)
    plan = writes.plan_scheduled_delete(scheduled, scheduled_transaction_id)

    token = _pending(ctx).issue(
        writes.PendingPlan("scheduled_delete", resolved_budget_id, None, plan)
    )
    return {
        "confirmation_token": token,
        "expires_in_seconds": writes.TOKEN_TTL_SECONDS,
        "kind": "scheduled_delete",
        "budget_id": resolved_budget_id,
        "scheduled_transaction": _scheduled_view(plan["item"]),
        "irreversible": True,
        "note": DELETE_NOTE,
    }


def _utf8_safe(value: Any) -> Any:
    """UTF-8 にできない文字(対になっていないサロゲート)を \\udXXX の表記に置き換える。"""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {_utf8_safe(k): _utf8_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_utf8_safe(v) for v in value]
    return value


@mcp.tool()
async def apply_delete_scheduled_transaction(ctx: Context, confirmation_token: str) -> dict:
    """[書き込み・2段目] プレビューで発行した確認トークンの予定取引を YNAB から削除する。

    ユーザーがプレビュー内容に明示的に同意したときだけ呼ぶこと。削除は元に戻せない。
    トークンは1回限り・10分で失効。割り当て・目標用のトークン(apply_budget_changes 用)は使えない。
    直前にキャッシュを使わず読み直し、プレビュー時から1項目でも変わっていたら何も消さずに止める。
    削除は1回だけ送り、自動で再送しない。送った後に対象を1件読み直し、404 か、id が対象と一致して
    deleted=true のときだけ applied=true・status="confirmed" を返す(削除の応答の deleted は、
    真偽値なら response_deleted に入れるだけで、消えた証拠にしない)。
    それ以外は applied=false・status="unconfirmed" で、
    unconfirmed_reason は still_present(まだ残っている)か reread_failed(読み直せなかった)。
    unconfirmed は「失敗したのでもう一度消す」ではない。再送せず、YNAB の画面か読み直しで確かめる。
    消す前の全項目は送る直前に、結果は読み直しの後に、変更記録に残す(2行は attempt_id で対にする)。
    """
    _require_write()
    settings = load_settings()
    pending = _pending(ctx).take(confirmation_token, kinds=("scheduled_delete",))
    client = _client(ctx)
    writes.ensure_log_writable(settings.write_log_path)

    budget_id, plan = pending.budget_id, pending.plan
    item = plan["item"]
    current = await client.list_scheduled_transactions(budget_id, fresh=True)
    drift = writes.find_drift(plan["snapshot"], writes.scheduled_snapshot(current, item["id"]))
    if drift:
        raise _drift_error(drift)

    # 戻り値に入れる対象の表示は送る前に作る(送った後に失敗しうる処理を減らす)
    view = _utf8_safe(_scheduled_view(item))
    log_base = {
        "kind": "scheduled_transaction_delete",
        "budget_id": budget_id,
        "target_id": item["id"],
        # 試行ごとの目印。同じ対象への適用が重なっても、before_send と result の行を対にできる
        "attempt_id": uuid4().hex,
    }
    # 送る前に書く。この後にプロセスが落ちても、送ったかもしれないことと未確認が記録に残る。
    # ここで書けなければ例外になり、DELETE は送らない。
    writes.append_log(
        settings.write_log_path,
        {
            **log_base,
            "stage": "before_send",
            "status": "unconfirmed",
            "scheduled_transaction": item,
        },
    )

    # DELETE は1回だけ送る。送った後はどんな失敗でも例外にせず「未確認」として返し、記録する。
    response_deleted = response_note = send_error = reread_error = None
    try:
        response = await client.delete_scheduled_transaction(budget_id, item["id"])
        # 外から来た値はそのまま持ち回らない。真偽値のときだけ使う
        value = response.get("deleted") if isinstance(response, dict) else None
        if isinstance(value, bool):
            response_deleted = value
        else:
            response_note = "DELETE の応答の deleted を真偽値として読み取れない"
    except Exception as e:
        send_error = f"{type(e).__name__}: {e}"

    # 応答の deleted は消えた証拠にしない。1件取得の読み直し(キャッシュなし)だけで判定する。
    # 消えたとするのは、404 か、id が対象と一致して deleted が真偽値の true のときだけ。
    # find_scheduled_transaction は使わない(200 の null と 404 がどちらも None になるため)
    reason = None
    try:
        actual = await client.get_scheduled_transaction(budget_id, item["id"])
        deleted = actual.get("deleted") if isinstance(actual, dict) else None
        if not isinstance(deleted, bool) or actual.get("id") != item["id"]:
            raise ValueError("応答から削除されたかどうかを読み取れない")
        if not deleted:
            reason = "still_present"
    except YnabNotFoundError:
        pass
    except Exception as e:
        reason = "reread_failed"
        reread_error = f"{type(e).__name__}: {e}"

    gone = reason is None
    outcome = _utf8_safe(
        {
            "status": "confirmed" if gone else "unconfirmed",
            "unconfirmed_reason": reason,
            "response_deleted": response_deleted,
            "response_note": response_note,
            "send_error": send_error,
            "reread_error": reread_error,
        }
    )
    # _try_log(OSError だけを受ける)は使わない。送信後は、どんな失敗でも結果を返す
    log_error = None
    try:
        writes.append_log(settings.write_log_path, {**log_base, "stage": "result", **outcome})
    except Exception as e:
        log_error = f"書き込み後に変更記録へ書けませんでした: {type(e).__name__}: {e}"

    result = {
        "applied": gone,
        "confirmed": gone,
        "confirmed_gone": gone,
        "kind": "scheduled_delete",
        "budget_id": budget_id,
        "attempt_id": log_base["attempt_id"],
        **outcome,
        "deleted" if gone else "target": view,
    }
    if not gone:
        found = (
            "読み直すと予定取引がまだ残っている。"
            if reason == "still_present"
            else "読み直せず、消えたかどうか分からない。"
        )
        result["warning"] = f"削除は未確認。{found}{DELETE_UNCONFIRMED_NOTE}"
    if log_error:
        result["log_error"] = _utf8_safe(log_error)
    return result


def _try_log(path, record: dict) -> str | None:
    """書き込み後の変更記録。書けなくても例外にせず、理由を返す(書き込みは済んでいるため)。"""
    try:
        writes.append_log(path, record)
    except OSError as e:
        return f"書き込み後に変更記録へ書けませんでした: {e}"
    return None
