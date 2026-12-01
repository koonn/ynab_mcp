"""予算の割り当て・目標を書き込む Tool(確認つき2段階)。

1. preview_assignments / preview_targets: 何も書かずに「今の値 → 新しい値」を返し、
   確認トークンを発行する。
2. apply_budget_changes: トークンを受け取り、プレビュー後に YNAB 側が変わっていないことを
   確かめてから書く。

どれも環境変数 YNAB_ALLOW_WRITE=1 のときだけ動く。取引の作成・編集・削除は扱わない。
"""

from typing import Literal, NotRequired, TypedDict

from mcp.server.fastmcp import Context

from . import aggregations, writes
from .client import WRITE_DISABLED_MESSAGE, YnabApiError, YnabClient
from .config import load_settings
from .server import mcp
from .tools import _amounts, _client, _resolve_budget_id

APPLY_NOTE = (
    "まだ何も書き込んでいない。この内容をユーザーに見せ、明示的な同意を得てから "
    "apply_budget_changes に confirmation_token を渡すこと。同意が無ければ適用しない。"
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
    pending = _pending(ctx).take(confirmation_token)
    client = _client(ctx)
    writes.ensure_log_writable(settings.write_log_path)
    if pending.kind == "assignments":
        return await _apply_assignments(client, pending, settings.write_log_path)
    return await _apply_targets(client, pending, settings.write_log_path)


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
