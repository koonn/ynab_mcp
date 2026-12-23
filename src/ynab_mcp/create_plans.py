"""取引・予定取引の作成のための、確認つき2段階の純粋な部品。

口座・カテゴリの解決(ID でも名前でも)、入力の検証、API に送る本体の組み立て、
作成後に読み直した内容と頼んだ内容の照合を持つ。HTTP も MCP も入れない。
金額の符号は direction(expense / income)で明示的に受け、amount は常に正の額で受ける。
"""

import math
import re
import unicodedata
from datetime import date
from typing import Any

from .writes import ChangeRequestError, to_milliunits

SCHEDULED_FREQUENCIES = (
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
)
FLAG_COLORS = ("red", "orange", "yellow", "green", "blue", "purple")
DIRECTIONS = ("expense", "income")
CLEARED_VALUES = ("uncleared", "cleared")
MAX_YEARS_AHEAD = 5
MAX_PAYEE_NAME_LENGTH = 200
MAX_MEMO_LENGTH = 500
MAX_CANDIDATES = 20


def today() -> date:
    """今日の日付(ローカル日付)。テストで差し替えられるよう関数にしてある。"""
    return date.today()


def add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 2/29 → 平年
        return d.replace(year=d.year + years, day=28)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().casefold()


# --- 口座・カテゴリの解決 -----------------------------------------------------------


def _candidates(names: list[str]) -> str:
    shown = names[:MAX_CANDIDATES]
    more = f" ほか{len(names) - len(shown)}件" if len(names) > len(shown) else ""
    return "、".join(shown) + more


def resolve_account(accounts: list[dict], ref: Any) -> dict:
    """口座を ID または名前で1つに決める。0件・複数件ならエラー(候補つき)。"""
    if not isinstance(ref, str) or not ref.strip():
        raise ChangeRequestError("account(口座の ID または名前)を指定してください。")
    live = [a for a in accounts if not a.get("deleted")]
    by_id = [a for a in live if a["id"] == ref.strip()]
    matches = by_id or [a for a in live if _norm(a["name"]) == _norm(ref)]
    if len(matches) > 1:
        raise ChangeRequestError(
            f"口座の名前 {ref!r} が複数に当たります。ID で指定してください。候補: "
            + "、".join(f"{a['name']} ({a['id']})" for a in matches)
        )
    if not matches:
        open_names = [a["name"] for a in live if not a.get("closed")]
        raise ChangeRequestError(
            f"口座が見つかりません: {ref!r}。候補: {_candidates(open_names) or 'なし'}"
        )
    account = matches[0]
    if account.get("closed"):
        raise ChangeRequestError(f"口座 {account['name']!r} は閉じられています。")
    return account


def _category_rows(category_groups: list[dict]) -> list[dict]:
    rows = []
    for group in category_groups:
        if group.get("deleted"):
            continue
        for category in group.get("categories", []):
            if category.get("deleted"):
                continue
            rows.append(
                {
                    **category,
                    "category_group_name": category.get("category_group_name") or group["name"],
                }
            )
    return rows


def resolve_category(category_groups: list[dict], ref: Any) -> dict:
    """カテゴリを ID または名前(「グループ/カテゴリ」も可)で1つに決める。"""
    if not isinstance(ref, str) or not ref.strip():
        raise ChangeRequestError("category はカテゴリの ID または名前で指定してください。")
    rows = _category_rows(category_groups)
    by_id = [c for c in rows if c["id"] == ref.strip()]
    if by_id:
        return by_id[0]
    visible = [c for c in rows if not c.get("hidden")]
    matches = [
        c
        for c in visible
        if _norm(c["name"]) == _norm(ref)
        or _norm(f"{c['category_group_name']}/{c['name']}") == _norm(ref)
    ]
    if len(matches) > 1:
        raise ChangeRequestError(
            f"カテゴリの名前 {ref!r} が複数に当たります。"
            "ID か「グループ/カテゴリ」で指定してください。"
            "候補: "
            + "、".join(f"{c['category_group_name']} / {c['name']} ({c['id']})" for c in matches)
        )
    if not matches:
        names = [f"{c['category_group_name']} / {c['name']}" for c in visible]
        raise ChangeRequestError(
            f"カテゴリが見つかりません: {ref!r}。候補: {_candidates(names) or 'なし'}"
        )
    return matches[0]


# --- 入力の検証 ---------------------------------------------------------------------


def _parse_date(value: Any) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ChangeRequestError(f"date は YYYY-MM-DD 形式で指定してください: {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise ChangeRequestError(f"date が日付として不正です: {value!r}") from e


def _signed_milliunits(amount: Any, direction: Any) -> int:
    """正の額と direction から、YNAB の符号つき milliunits を作る(支出はマイナス)。"""
    if direction not in DIRECTIONS:
        raise ChangeRequestError(
            f"direction は {DIRECTIONS} のどちらかを明示してください: {direction!r}"
        )
    if (
        isinstance(amount, bool)
        or not isinstance(amount, (int, float))
        or not math.isfinite(amount)
    ):
        raise ChangeRequestError(f"amount は数値(円)で指定してください: {amount!r}")
    if amount <= 0 or to_milliunits(amount) <= 0:
        raise ChangeRequestError(
            "amount は正の額で指定してください(符号は direction で決まる。支出も正の額で渡す): "
            f"{amount!r}"
        )
    magnitude = to_milliunits(amount)
    return -magnitude if direction == "expense" else magnitude


def _text(value: Any, name: str, max_length: int, required: bool = False) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ChangeRequestError(f"{name} を指定してください。")
        return None
    if not isinstance(value, str):
        raise ChangeRequestError(f"{name} は文字列で指定してください: {value!r}")
    value = value.strip()
    if len(value) > max_length:
        raise ChangeRequestError(f"{name} は{max_length}文字以内にしてください({len(value)}文字)。")
    return value


def _build_item(
    accounts: list[dict], category_groups: list[dict], request: dict
) -> tuple[dict, list[str]]:
    """取引・予定取引に共通の項目を検証して解決する。(item, warnings) を返す。"""
    if request.get("transfer_account"):
        raise ChangeRequestError(
            "振替(transfer_account)は今回は対象外です。YNAB アプリで入力してください。"
        )
    if request.get("subtransactions"):
        raise ChangeRequestError(
            "分割(subtransactions)は今回は対象外です。YNAB アプリで入力してください。"
        )
    account = resolve_account(accounts, request.get("account"))
    amount = _signed_milliunits(request.get("amount"), request.get("direction"))
    payee_name = _text(request.get("payee_name"), "payee_name", MAX_PAYEE_NAME_LENGTH, True)
    if _norm(payee_name).startswith("transfer :"):
        raise ChangeRequestError("振替の支払先(Transfer : ...)は今回は対象外です。")
    memo = _text(request.get("memo"), "memo", MAX_MEMO_LENGTH)
    flag_color = request.get("flag_color")
    if flag_color is not None and flag_color not in FLAG_COLORS:
        raise ChangeRequestError(f"flag_color は {FLAG_COLORS} のどれかです: {flag_color!r}")

    warnings = []
    category = None
    if request.get("category") is not None:
        category = resolve_category(category_groups, request["category"])
    else:
        warnings.append("カテゴリが未指定。YNAB 上で未分類の取引になる。")

    item = {
        "account_id": account["id"],
        "account_name": account["name"],
        "category_id": category["id"] if category else None,
        "category_name": category["name"] if category else None,
        "category_group_name": category["category_group_name"] if category else None,
        "payee_name": payee_name,
        "direction": request["direction"],
        "amount": amount,
        "memo": memo,
        "flag_color": flag_color,
    }
    return item, warnings


def plan_create_transaction(
    accounts: list[dict], category_groups: list[dict], request: dict, on_date: date
) -> dict:
    """普通の取引の作成計画。日付は今日以前(未来は予定取引を使う)。"""
    item, warnings = _build_item(accounts, category_groups, request)
    when = _parse_date(request.get("date"))
    if when > on_date:
        raise ChangeRequestError(
            f"取引の日付は今日({on_date.isoformat()})以前にしてください: {when.isoformat()}。"
            "未来の日付は YNAB の取引にできません。予定取引(preview_create_scheduled_transaction)"
            "を使ってください。"
        )
    cleared = request.get("cleared") or "uncleared"
    if cleared not in CLEARED_VALUES:
        raise ChangeRequestError(f"cleared は {CLEARED_VALUES} のどちらかです: {cleared!r}")
    approved = request.get("approved", True)
    if not isinstance(approved, bool):
        raise ChangeRequestError(f"approved は true / false で指定してください: {approved!r}")
    item.update({"date": when.isoformat(), "cleared": cleared, "approved": approved})
    return _plan(item, accounts, category_groups, warnings)


def plan_create_scheduled(
    accounts: list[dict], category_groups: list[dict], request: dict, on_date: date
) -> dict:
    """予定取引の作成計画。日付は今日より後〜5年先まで。"""
    item, warnings = _build_item(accounts, category_groups, request)
    when = _parse_date(request.get("date"))
    limit = add_years(on_date, MAX_YEARS_AHEAD)
    if when <= on_date:
        raise ChangeRequestError(
            f"予定取引の日付は今日({on_date.isoformat()})より後にしてください: {when.isoformat()}。"
            "今日以前の日付は普通の取引(preview_create_transaction)を使ってください。"
        )
    if when > limit:
        raise ChangeRequestError(
            f"予定取引の日付は{MAX_YEARS_AHEAD}年先({limit.isoformat()})までです: "
            f"{when.isoformat()}"
        )
    frequency = request.get("frequency")
    if frequency not in SCHEDULED_FREQUENCIES:
        raise ChangeRequestError(
            f"frequency は {SCHEDULED_FREQUENCIES} のどれかです: {frequency!r}"
        )
    item.update({"date": when.isoformat(), "frequency": frequency})
    return _plan(item, accounts, category_groups, warnings)


def _plan(item: dict, accounts: list[dict], groups: list[dict], warnings: list[str]) -> dict:
    return {
        "item": item,
        "warnings": warnings,
        "snapshot": create_snapshot(accounts, groups, item["account_id"], item["category_id"]),
    }


# --- 適用時の照合・送信本体・読み直しの照合 -------------------------------------------


def create_snapshot(
    accounts: list[dict], category_groups: list[dict], account_id: str, category_id: str | None
) -> dict:
    """適用時に照合する値: 口座とカテゴリが今も同じ名前で使えること。"""
    account = next((a for a in accounts if a["id"] == account_id), None)
    snapshot: dict[str, Any] = {
        "account": None
        if account is None or account.get("deleted")
        else {"name": account["name"], "closed": bool(account.get("closed"))}
    }
    if category_id is not None:
        category = next(
            (c for c in _category_rows(category_groups) if c["id"] == category_id), None
        )
        snapshot["category"] = None if category is None else {"name": category["name"]}
    return snapshot


def transaction_body(item: dict) -> dict:
    """POST /transactions の transaction 本体。import_id は付けない。"""
    body = {
        "account_id": item["account_id"],
        "date": item["date"],
        "amount": item["amount"],
        "payee_name": item["payee_name"],
        "cleared": item["cleared"],
        "approved": item["approved"],
    }
    return _with_optional(body, item)


def scheduled_body(item: dict) -> dict:
    """POST /scheduled_transactions の scheduled_transaction 本体。"""
    body = {
        "account_id": item["account_id"],
        "date": item["date"],
        "amount": item["amount"],
        "payee_name": item["payee_name"],
        "frequency": item["frequency"],
    }
    return _with_optional(body, item)


def _with_optional(body: dict, item: dict) -> dict:
    for key in ("category_id", "memo", "flag_color"):
        if item.get(key) is not None:
            body[key] = item[key]
    return body


def _blank(value: Any) -> Any:
    return (value.strip() or None) if isinstance(value, str) else value


def find_discrepancies(item: dict, actual: dict, scheduled: bool) -> list[dict]:
    """頼んだ内容(item)と、作成後に読み直した実体(actual)の食い違いを返す(空なら一致)。"""
    pairs = [
        ("account_id", item["account_id"], actual.get("account_id")),
        ("category_id", item["category_id"], actual.get("category_id")),
        ("amount", item["amount"], actual.get("amount")),
        ("memo", item["memo"], _blank(actual.get("memo"))),
        ("flag_color", item["flag_color"], actual.get("flag_color")),
        ("transfer_account_id", None, actual.get("transfer_account_id")),
        ("deleted", False, bool(actual.get("deleted"))),
    ]
    if scheduled:
        pairs += [
            ("date", item["date"], actual.get("date_first")),
            ("frequency", item["frequency"], actual.get("frequency")),
        ]
    else:
        pairs += [
            ("date", item["date"], actual.get("date")),
            ("cleared", item["cleared"], actual.get("cleared")),
            ("approved", item["approved"], actual.get("approved")),
        ]
    found = [
        {"field": field, "requested": requested, "actual": got}
        for field, requested, got in pairs
        if requested != got
    ]
    name = _blank(actual.get("payee_name"))
    if not same_payee_name(item["payee_name"], name, scheduled):
        found.append({"field": "payee_name", "requested": item["payee_name"], "actual": name})
    return found


def same_payee_name(requested: str, actual: Any, scheduled: bool) -> bool:
    """送った payee_name と付いた名前が同じ支払先を指すか。

    取引の作成・更新は、大文字・小文字を区別せず既存の支払先を使う(YNAB API v1.92)。
    予定取引はそう書かれていないので、文字どおりに比べる。
    """
    if scheduled or not isinstance(actual, str):
        return requested == actual
    return requested.lower() == actual.lower()


def compared_fields(scheduled: bool) -> list[str]:
    """find_discrepancies が読み直しの応答に要る欄。"""
    common = ["account_id", "category_id", "amount", "payee_name", "memo", "flag_color"]
    common += ["transfer_account_id", "deleted"]
    if scheduled:
        return common + ["date_first", "frequency"]
    return common + ["date", "cleared", "approved"]
