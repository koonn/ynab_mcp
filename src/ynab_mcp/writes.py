"""予算の割り当て・目標の書き込みと、予定取引の削除のための、確認つき2段階の部品。

プレビュー(plan_*)で「今の値 → 新しい値」と、適用時に照合する値の控え(snapshot)を作る。
適用時は同じ控えを取り直して比べ(find_drift)、1つでも違えば書き込まない。
ここには HTTP も MCP も入れない(純粋な関数とプロセス内の保管庫だけ)。
"""

import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .aggregations import MILLIUNITS_PER_UNIT

TOKEN_TTL_SECONDS = 600

# 目標の状態として控える項目。適用前にこれが1つでも変わっていたら止める。
GOAL_FIELDS = (
    "goal_type",
    "goal_target",
    "goal_target_date",
    "goal_needs_whole_amount",
    "goal_cadence",
    "goal_cadence_frequency",
    "goal_day",
)
# 予定取引の状態として控える項目(削除前の記録にも使う。作り直せるだけの情報)。
SCHEDULED_FIELDS = (
    "date_first",
    "date_next",
    "frequency",
    "amount",
    "memo",
    "flag_color",
    "account_id",
    "account_name",
    "payee_id",
    "payee_name",
    "category_id",
    "category_name",
    "transfer_account_id",
)
SUBTRANSACTION_FIELDS = (
    "id",
    "amount",
    "memo",
    "payee_id",
    "payee_name",
    "category_id",
    "category_name",
    "transfer_account_id",
)
GOAL_FREQUENCIES = ("monthly", "weekly", "yearly")
# クレジットカードの支払いカテゴリが入るグループ(API に専用の欄は無いので名前で見分ける)
CREDIT_CARD_GROUP = "Credit Card Payments"
# goal_frequency は、読み直しでは goal_cadence の値で返る
GOAL_CADENCES = {"monthly": 1, "weekly": 2, "yearly": 13}


class ChangeRequestError(ValueError):
    """変更の指定が不正なときのエラー(人間向けメッセージ)。"""


def to_milliunits(amount: float) -> int:
    return round(amount * MILLIUNITS_PER_UNIT)


def _pick_amount(item: dict, *keys: str) -> tuple[str, int]:
    """keys のうち指定されたちょうど1つを (キー名, milliunits) で返す。

    キー名が *_milliunits ならそのまま、そうでなければ通貨単位として milliunits に直す。
    """
    given = [k for k in keys if item.get(k) is not None]
    if len(given) != 1:
        raise ChangeRequestError(
            f"{item.get('category_id')!r}: {' / '.join(keys)} のうちちょうど1つを指定してください。"
        )
    key = given[0]
    value = item[key]
    if key.endswith("_milliunits"):
        if not isinstance(value, int) or isinstance(value, bool):
            raise ChangeRequestError(f"{key} は整数で指定してください: {value!r}")
        return key, value
    return key, to_milliunits(value)


def _check_unique(category_ids: list[str]) -> None:
    seen = set()
    for cid in category_ids:
        if cid in seen:
            raise ChangeRequestError(f"同じカテゴリが2回指定されています: {cid}")
        seen.add(cid)


def _live(categories: dict[str, dict], category_id: str) -> dict:
    category = categories.get(category_id)
    if category is None or category.get("deleted"):
        raise ChangeRequestError(f"カテゴリが見つかりません: {category_id}")
    return category


# --- 割り当て(Assigned / budgeted) ---------------------------------------------


def plan_assignments(month_detail: dict, requests: list[dict]) -> dict:
    """月の詳細(GET months/{month})と変更指定から、割り当て変更の計画を作る。

    requests の各要素: category_id と、budgeted / budgeted_milliunits(設定後の額)
    または delta / delta_milliunits(今の額からの増減)のどれか1つ。
    """
    if not requests:
        raise ChangeRequestError("変更が1件も指定されていません。")
    _check_unique([r.get("category_id") for r in requests])
    categories = {c["id"]: c for c in month_detail["categories"]}

    items = []
    for request in requests:
        category = _live(categories, request.get("category_id"))
        before = category["budgeted"]
        key, value = _pick_amount(
            request, "budgeted", "budgeted_milliunits", "delta", "delta_milliunits"
        )
        after = before + value if key.startswith("delta") else value
        items.append(
            {
                "category_id": category["id"],
                "category_name": category["name"],
                "category_group_name": category.get("category_group_name"),
                "before": before,
                "after": after,
            }
        )

    net = sum(i["after"] - i["before"] for i in items)
    rta_before = month_detail["to_be_budgeted"]
    return {
        "items": items,
        "ready_to_assign_before": rta_before,
        "ready_to_assign_after": rta_before - net,
        "snapshot": assignment_snapshot(month_detail, [i["category_id"] for i in items]),
    }


def assignment_snapshot(month_detail: dict, category_ids: list[str]) -> dict:
    """適用時に照合する値: 対象カテゴリの budgeted と、その月の Ready to Assign。"""
    categories = {c["id"]: c for c in month_detail["categories"]}
    snapshot: dict[str, Any] = {"ready_to_assign": month_detail["to_be_budgeted"]}
    for cid in category_ids:
        category = categories.get(cid)
        snapshot[f"budgeted:{cid}"] = None if category is None else category["budgeted"]
    return snapshot


# --- 目標(ターゲット) ------------------------------------------------------------


def goal_state(category: dict) -> dict:
    return {key: category.get(key) for key in GOAL_FIELDS}


def target_body(request: dict) -> dict:
    """目標の変更指定を、PATCH /categories/{id} の category 本体に直す。"""
    if request.get("clear_target"):
        others = [k for k in request if k not in ("category_id", "clear_target")]
        if any(request[k] is not None for k in others):
            raise ChangeRequestError("clear_target は他の目標項目と同時に指定できません。")
        return {"goal_target": None}

    body: dict[str, Any] = {}
    if request.get("goal_target") is not None or request.get("goal_target_milliunits") is not None:
        _, target = _pick_amount(request, "goal_target", "goal_target_milliunits")
        if target < 0:
            raise ChangeRequestError("goal_target は0以上で指定してください。")
        body["goal_target"] = target
    for key in ("goal_target_date", "goal_needs_whole_amount", "goal_frequency"):
        if request.get(key) is not None:
            body[key] = request[key]

    frequency = body.get("goal_frequency")
    if frequency is not None:
        if frequency not in GOAL_FREQUENCIES:
            raise ChangeRequestError(f"goal_frequency は {GOAL_FREQUENCIES} のどれかです。")
        if "goal_target" not in body:
            raise ChangeRequestError("goal_frequency を指定するときは goal_target も必要です。")
        if frequency == "yearly" and "goal_target_date" not in body:
            raise ChangeRequestError("yearly の目標には goal_target_date が必要です。")
        if frequency == "weekly" and "goal_target_date" in body:
            raise ChangeRequestError("weekly の目標には goal_target_date を指定できません。")
    if not body:
        raise ChangeRequestError(f"{request.get('category_id')!r}: 変更する目標項目がありません。")
    return body


def plan_targets(category_groups: list[dict], requests: list[dict]) -> dict:
    """カテゴリ一覧(GET /categories)と変更指定から、目標変更の計画を作る。"""
    if not requests:
        raise ChangeRequestError("変更が1件も指定されていません。")
    _check_unique([r.get("category_id") for r in requests])
    categories = {c["id"]: c for g in category_groups for c in g.get("categories", [])}
    credit_card_ids = {
        c["id"]
        for g in category_groups
        if g.get("name") == CREDIT_CARD_GROUP
        for c in g.get("categories", [])
    }

    items = []
    for request in requests:
        category = _live(categories, request.get("category_id"))
        item = {
            "category_id": category["id"],
            "category_name": category["name"],
            "category_group_name": category.get("category_group_name"),
            "before": goal_state(category),
            "body": target_body(request),
            "credit_card": category["id"] in credit_card_ids,
        }
        # 解除になる 0 に周期や期日を添えると、見せた変更と違うことが起きる
        if zero_removes(item) and len(item["body"]) > 1:
            raise ChangeRequestError(
                f"{category['name']}: 目標額 0 は目標の解除なので、周期・期日などの目標の設定とは"
                "一緒に指定できません。目標を外すなら、金額だけを 0 にするか、"
                "clear_target=true を指定してください。"
            )
        items.append(item)
    return {
        "items": items,
        "snapshot": target_snapshot(category_groups, [i["category_id"] for i in items]),
    }


def target_snapshot(category_groups: list[dict], category_ids: list[str]) -> dict:
    categories = {c["id"]: c for g in category_groups for c in g.get("categories", [])}
    return {
        f"goal:{cid}": None if cid not in categories else goal_state(categories[cid])
        for cid in category_ids
    }


def target_discrepancies(item: dict, category: dict) -> list[dict]:
    """目標の変更(計画の1件)と、読み直したカテゴリの食い違いを返す(空なら一致)。"""
    expected = expected_goal(item)
    missing = object()
    found = []
    for key, value in expected.items():
        actual = category.get(key, missing)
        # 外した後の goal_target は 0 で返っても外れたとみなす
        removed = key == "goal_target" and value is None and actual == 0
        if actual != value and not removed:
            found.append(
                {"field": key, "requested": value, "actual": None if actual is missing else actual}
            )
    return found


def _zero_is_amount(item: dict) -> bool:
    """goal_target の 0 が目標額になるのは、クレジットカード支払いの TBD(期限までに完済)だけ。"""
    return item["credit_card"] and (
        item["before"]["goal_type"] == "TBD" or "goal_target_date" in item["body"]
    )


def zero_removes(item: dict) -> bool:
    """goal_target に 0 を送ることで目標が外れるか。"""
    return item["body"].get("goal_target") == 0 and not _zero_is_amount(item)


def expected_goal(item: dict) -> dict:
    """目標の変更(計画の1件)の後に、読み直したカテゴリが持つはずの値。

    goal_target は null でも 0 でも目標が外れる(YNAB API v1.90)。ただしクレジットカード支払いの
    TBD(期限までに完済)の目標だけは 0 が有効な目標額。
    """
    body = item["body"]
    if zero_removes(item) or ("goal_target" in body and body["goal_target"] is None):
        return {"goal_type": None, "goal_target": None}
    expected = {k: v for k, v in body.items() if k != "goal_frequency"}
    if body.get("goal_target") == 0:  # ここに来る 0 は目標額
        expected["goal_type"] = "TBD"
    if "goal_frequency" in body:
        expected["goal_type"] = "NEED"
        expected["goal_cadence"] = GOAL_CADENCES[body["goal_frequency"]]
        expected["goal_cadence_frequency"] = 1
    return expected


# --- 予定取引の削除 ---------------------------------------------------------------


def scheduled_state(scheduled: dict) -> dict:
    """予定取引の全項目(分割を含む)。適用時の照合と、削除前の記録に使う。"""
    state = {"id": scheduled["id"]}
    state.update({key: scheduled.get(key) for key in SCHEDULED_FIELDS})
    state["subtransactions"] = [
        {key: sub.get(key) for key in SUBTRANSACTION_FIELDS}
        for sub in scheduled.get("subtransactions") or []
        if not sub.get("deleted")
    ]
    return state


def find_scheduled(
    scheduled_transactions: list[dict], scheduled_transaction_id: str
) -> dict | None:
    for scheduled in scheduled_transactions:
        if scheduled["id"] == scheduled_transaction_id and not scheduled.get("deleted"):
            return scheduled
    return None


def plan_scheduled_delete(
    scheduled_transactions: list[dict], scheduled_transaction_id: str
) -> dict:
    """予定取引の一覧と id から、削除の計画(消す対象の全項目と照合用の控え)を作る。"""
    scheduled = find_scheduled(scheduled_transactions, scheduled_transaction_id)
    if scheduled is None:
        raise ChangeRequestError(f"予定取引が見つかりません: {scheduled_transaction_id}")
    state = scheduled_state(scheduled)
    return {"item": state, "snapshot": {"scheduled_transaction": state}}


def scheduled_snapshot(scheduled_transactions: list[dict], scheduled_transaction_id: str) -> dict:
    scheduled = find_scheduled(scheduled_transactions, scheduled_transaction_id)
    return {"scheduled_transaction": None if scheduled is None else scheduled_state(scheduled)}


# --- 照合 -------------------------------------------------------------------------


def find_drift(expected: dict, actual: dict) -> list[dict]:
    """プレビュー時の控えと今の値を比べ、違う項目を返す(空なら変わっていない)。"""
    return [
        {"item": key, "at_preview": expected[key], "now": actual.get(key)}
        for key in expected
        if actual.get(key) != expected[key]
    ]


# --- 確認トークンの保管庫 ---------------------------------------------------------


@dataclass
class PendingPlan:
    kind: Literal[
        "assignments",
        "targets",
        "scheduled_delete",
        "transaction_create",
        "scheduled_create",
        "transaction_update",
        "scheduled_update",
        "transaction_delete",
        "payee_rename",
    ]
    budget_id: str
    month: str | None
    plan: dict
    created_at: float = 0.0


@dataclass
class PendingStore:
    """プレビューで発行した確認トークンと計画を、プロセス内にだけ持つ。使い切り・期限つき。"""

    ttl_seconds: int = TOKEN_TTL_SECONDS
    clock: Callable[[], float] = time.monotonic
    _plans: dict[str, PendingPlan] = field(default_factory=dict)

    def issue(self, pending: PendingPlan) -> str:
        self._drop_expired()
        pending.created_at = self.clock()
        token = secrets.token_urlsafe(16)
        self._plans[token] = pending
        return token

    def take(self, token: str, kinds: tuple[str, ...] | None = None) -> PendingPlan:
        """トークンの計画を取り出す。取り出した時点で使用済みになる(再利用不可)。

        kinds を渡すと、その種類のトークンだけを受け付ける。違う種類なら取り出さずに断る
        (トークンは消費しない。正しい適用Toolでなら使える)。
        """
        self._drop_expired()
        pending = self._plans.get(token)
        if pending is None:
            raise ChangeRequestError(
                "確認トークンが無効です(期限切れ・使用済み・サーバー再起動のいずれか)。"
                "プレビューからやり直してください。"
            )
        if kinds is not None and pending.kind not in kinds:
            raise ChangeRequestError(
                f"この確認トークンは種類({pending.kind})が違うため、このToolでは使えません。"
                "プレビューを出したToolに対応する適用Toolに渡してください。"
            )
        del self._plans[token]
        return pending

    def _drop_expired(self) -> None:
        now = self.clock()
        for token in [t for t, p in self._plans.items() if now - p.created_at > self.ttl_seconds]:
            del self._plans[token]


# --- 変更の記録 -------------------------------------------------------------------


def ensure_log_writable(path: Path) -> None:
    """書き込み前に、記録先へ追記できることを確かめる(記録できないなら書き込まない)。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8"):
        pass


def append_log(path: Path, record: dict) -> None:
    """適用した変更を JSON Lines で1行追記する。"""
    line = {"applied_at": datetime.now().astimezone().isoformat(timespec="seconds"), **record}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
