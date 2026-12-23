"""取引・予定取引の修正と取引の削除、支払先の名前変更のための、確認つき2段階の純粋な部品。

対象の今の状態(前)と指定から「前→後」の項目ごとの差分と PUT/PATCH の送信本体を作り、適用時に照合する
控え(snapshot)と、適用後に読み直した実体との照合(find_edit_discrepancies)を持つ。
HTTP も MCP も入れない。指定しなかった項目は変えない(送信本体は今の値で埋めた全項目)。
金額は positive な amount と direction(expense / income)で受ける(create_plans と同じ)。
"""

from datetime import date
from typing import Any

from .create_plans import (
    CLEARED_VALUES,
    FLAG_COLORS,
    MAX_MEMO_LENGTH,
    MAX_PAYEE_NAME_LENGTH,
    MAX_YEARS_AHEAD,
    SCHEDULED_FREQUENCIES,
    _blank,
    _candidates,
    _category_rows,
    _norm,
    _parse_date,
    _signed_milliunits,
    _text,
    add_years,
    resolve_account,
    resolve_category,
)
from .writes import SUBTRANSACTION_FIELDS, ChangeRequestError, scheduled_state

MAX_RENAME_LENGTH = 500
RESERVED_PAYEE_PREFIXES = (
    "transfer :",
    "starting balance",
    "manual balance adjustment",
    "reconciliation balance adjustment",
)
TRANSACTION_FIELDS = (
    "date",
    "amount",
    "memo",
    "cleared",
    "approved",
    "flag_color",
    "account_id",
    "account_name",
    "payee_id",
    "payee_name",
    "category_id",
    "category_name",
    "transfer_account_id",
)


def direction_of(amount: int) -> str:
    return "expense" if amount < 0 else "income"


# --- 支払先 -------------------------------------------------------------------------


def _is_transfer_payee(payee: dict) -> bool:
    return bool(payee.get("transfer_account_id"))


def resolve_payee(payees: list[dict], ref: Any) -> dict:
    """支払先を ID または名前で決める。

    戻り値は {"payee_id", "payee_name", "is_new"}。名前が既存の支払先に無ければ新規作成扱い
    (YNAB が名前から作る)。名前が複数に当たるときはエラー(候補つき)。
    """
    name = _text(ref, "payee", MAX_PAYEE_NAME_LENGTH, True)
    live = [p for p in payees if not p.get("deleted")]
    by_id = [p for p in live if p["id"] == name]
    matches = by_id or [p for p in live if _norm(p["name"]) == _norm(name)]
    if len(matches) > 1:
        raise ChangeRequestError(
            f"支払先の名前 {name!r} が複数に当たります。ID で指定してください。候補: "
            + "、".join(f"{p['name']} ({p['id']})" for p in matches)
        )
    if matches:
        payee = matches[0]
        if _is_transfer_payee(payee):
            raise ChangeRequestError("振替の支払先(Transfer : ...)は今回は対象外です。")
        return {"payee_id": payee["id"], "payee_name": payee["name"], "is_new": False}
    if _norm(name).startswith("transfer :"):
        raise ChangeRequestError("振替の支払先(Transfer : ...)は今回は対象外です。")
    return {"payee_id": None, "payee_name": name, "is_new": True}


def payee_state(payee: dict) -> dict:
    return {
        "id": payee["id"],
        "name": payee["name"],
        "hidden": bool(payee.get("hidden")),
        "transfer_account_id": payee.get("transfer_account_id"),
    }


def find_payee(payees: list[dict], payee_id: str) -> dict | None:
    return next((p for p in payees if p["id"] == payee_id and not p.get("deleted")), None)


def _same_name(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def _name_conflict(payees: list[dict], payee_id: str, new_name: str) -> dict | None:
    return next(
        (
            p
            for p in payees
            if p["id"] != payee_id and not p.get("deleted") and _same_name(p["name"], new_name)
        ),
        None,
    )


def resolve_payee_for_rename(payees: list[dict], ref: Any) -> dict:
    """名前変更の対象の支払先を ID または名前で1つに決める(振替の支払先は不可)。"""
    if not isinstance(ref, str) or not ref.strip():
        raise ChangeRequestError("payee(支払先の ID または名前)を指定してください。")
    live = [p for p in payees if not p.get("deleted")]
    ref = ref.strip()
    matches = [p for p in live if p["id"] == ref] or [
        p for p in live if _norm(p["name"]) == _norm(ref)
    ]
    if len(matches) > 1:
        raise ChangeRequestError(
            f"支払先の名前 {ref!r} が複数に当たります。ID で指定してください。候補: "
            + "、".join(f"{p['name']} ({p['id']})" for p in matches)
        )
    if not matches:
        similar = [p["name"] for p in live if _norm(ref) in _norm(p["name"])]
        raise ChangeRequestError(
            f"支払先が見つかりません: {ref!r}。名前が近い候補: {_candidates(similar) or 'なし'}"
        )
    if _is_transfer_payee(matches[0]):
        raise ChangeRequestError("振替の支払先(Transfer : ...)は名前を変えられません。")
    return matches[0]


def payee_rename_snapshot(payees: list[dict], payee_id: str, new_name: str) -> dict:
    """適用時に照合する値: 対象の支払先の今の状態と、新しい名前を既に使っている別の支払先の有無。"""
    payee = find_payee(payees, payee_id)
    conflict = _name_conflict(payees, payee_id, new_name)
    return {
        "payee": None if payee is None else payee_state(payee),
        "name_taken_by": None if conflict is None else conflict["id"],
    }


def plan_payee_rename(payees: list[dict], ref: Any, new_name: Any) -> dict:
    payee = resolve_payee_for_rename(payees, ref)
    name = _text(new_name, "new_name", MAX_RENAME_LENGTH, True)
    if any(name.casefold().startswith(prefix) for prefix in RESERVED_PAYEE_PREFIXES):
        raise ChangeRequestError(
            f"{name!r} は YNAB が予約している名前(Transfer : / Starting Balance など)で始まるため"
            "使えません。"
        )
    if name == payee["name"]:
        raise ChangeRequestError(f"名前が今と同じです: {name!r}")
    conflict = _name_conflict(payees, payee["id"], name)
    if conflict:
        raise ChangeRequestError(
            f"{name!r} は別の支払先({conflict['name']}、{conflict['id']})が既に使っています"
            "(大文字小文字は区別されない)。"
        )
    state = payee_state(payee)
    return {
        "item": state,
        "before": payee["name"],
        "after": name,
        "body": {"name": name},
        "expected": {"name": name},
        "snapshot": payee_rename_snapshot(payees, payee["id"], name),
    }


def find_payee_discrepancies(plan: dict, actual: dict) -> list[dict]:
    pairs = [
        ("name", plan["after"], actual.get("name")),
        ("hidden", plan["item"]["hidden"], bool(actual.get("hidden"))),
        ("deleted", False, bool(actual.get("deleted"))),
    ]
    return [{"field": f, "requested": r, "actual": a} for f, r, a in pairs if r != a]


# --- 取引・予定取引の状態 ---------------------------------------------------------------


def transaction_state(transaction: dict) -> dict:
    """取引の全項目(分割を含む)。適用時の照合と、変更・削除前の記録に使う。"""
    state = {"id": transaction["id"]}
    state.update({key: transaction.get(key) for key in TRANSACTION_FIELDS})
    state["subtransactions"] = [
        {key: sub.get(key) for key in SUBTRANSACTION_FIELDS}
        for sub in transaction.get("subtransactions") or []
        if not sub.get("deleted")
    ]
    return state


def _live_target(target: dict | None, label: str, target_id: str) -> dict:
    if target is None or target.get("deleted"):
        raise ChangeRequestError(f"{label}が見つかりません: {target_id}")
    return target


def _reject_unsupported(state: dict, label: str) -> None:
    if state["transfer_account_id"]:
        raise ChangeRequestError(
            f"振替の{label}は今回は対象外です。YNAB アプリで操作してください。"
        )
    if state["subtransactions"]:
        raise ChangeRequestError(
            f"分割の{label}は今回は対象外です。YNAB アプリで操作してください。"
        )


# --- 修正の計画 -------------------------------------------------------------------------


def _edit_snapshot(
    target: dict | None, accounts: list[dict], groups: list[dict], payees: list[dict], refs: dict
) -> dict:
    """適用時に照合する値: 対象の全項目と、変更後に使う口座・カテゴリ・支払先が今も使えること。"""
    snapshot: dict[str, Any] = {"target": target}
    if refs.get("account_id"):
        account = next((a for a in accounts if a["id"] == refs["account_id"]), None)
        snapshot["account"] = (
            None
            if account is None or account.get("deleted")
            else {"name": account["name"], "closed": bool(account.get("closed"))}
        )
    if refs.get("category_id"):
        category = next((c for c in _category_rows(groups) if c["id"] == refs["category_id"]), None)
        snapshot["category"] = None if category is None else {"name": category["name"]}
    if refs.get("payee_id"):
        payee = find_payee(payees, refs["payee_id"])
        snapshot["payee"] = None if payee is None else {"name": payee["name"]}
    return snapshot


def edit_snapshot(
    target: dict | None,
    accounts: list[dict],
    groups: list[dict],
    payees: list[dict],
    plan: dict,
) -> dict:
    """適用時に取り直す控え。target はすでに整形済みの状態(または None=見つからない)。"""
    return _edit_snapshot(target, accounts, groups, payees, plan["refs"])


def _check_amount_args(amount: Any, direction: Any) -> int | None:
    if amount is None and direction is None:
        return None
    if amount is None or direction is None:
        raise ChangeRequestError(
            "金額を変えるときは amount(正の額)と direction(expense / income)を"
            "両方指定してください。"
        )
    return _signed_milliunits(amount, direction)


def _resolve_edit_fields(
    state: dict,
    accounts: list[dict],
    groups: list[dict],
    payees: list[dict],
    request: dict,
) -> tuple[dict, list[dict], list[str], dict]:
    """取引・予定取引に共通の項目の変更を解決する。(新しい値, 差分, 警告, 参照) を返す。

    新しい値は {account_id, amount, payee(resolve_payee の結果), category_id, memo, flag_color}
    のうち変わるものだけ。差分は項目ごとの前→後。
    """
    new: dict[str, Any] = {}
    changes: list[dict] = []
    warnings: list[str] = []
    refs: dict[str, Any] = {}

    def add(field, before, after, **extra):
        changes.append({"field": field, "before": before, "after": after, **extra})

    if request.get("account") is not None:
        account = resolve_account(accounts, request["account"])
        refs["account_id"] = account["id"]
        if account["id"] != state["account_id"]:
            new["account_id"] = account["id"]
            add(
                "account",
                state["account_name"],
                account["name"],
                before_id=state["account_id"],
                after_id=account["id"],
            )

    amount = _check_amount_args(request.get("amount"), request.get("direction"))
    if amount is not None and amount != state["amount"]:
        new["amount"] = amount
        add("amount", state["amount"], amount)

    if request.get("category") is not None:
        category = resolve_category(groups, request["category"])
        refs["category_id"] = category["id"]
        if category["id"] != state["category_id"]:
            new["category_id"] = category["id"]
            add(
                "category",
                state["category_name"],
                f"{category['category_group_name']} / {category['name']}",
                before_id=state["category_id"],
                after_id=category["id"],
            )

    if request.get("payee") is not None:
        payee = resolve_payee(payees, request["payee"])
        refs["payee_id"] = payee["payee_id"]
        if payee["payee_id"] != state["payee_id"] or payee["is_new"]:
            new["payee"] = payee
            add(
                "payee",
                state["payee_name"],
                payee["payee_name"],
                before_id=state["payee_id"],
                after_id=payee["payee_id"],
            )
            if payee["is_new"]:
                warnings.append(
                    f"支払先 {payee['payee_name']!r} は既存に無いため、新しい支払先として作られる。"
                    "既存の支払先に合わせたいなら ID か正確な名前で指定し直すこと。"
                )

    if request.get("memo") is not None:
        memo = _text(request["memo"], "memo", MAX_MEMO_LENGTH)  # 空文字はメモを消す
        if memo != _blank(state["memo"]):
            new["memo"] = memo
            add("memo", state["memo"], memo)

    flag = request.get("flag_color")
    if flag is not None and request.get("clear_flag"):
        raise ChangeRequestError("flag_color と clear_flag は同時に指定できません。")
    if flag is not None and flag not in FLAG_COLORS:
        raise ChangeRequestError(f"flag_color は {FLAG_COLORS} のどれかです: {flag!r}")
    if (flag is not None or request.get("clear_flag")) and flag != state["flag_color"]:
        new["flag_color"] = flag  # clear_flag のときは None(旗を外す)
        add("flag_color", state["flag_color"], flag)

    return new, changes, warnings, refs


def _expected_from(state: dict, new: dict) -> dict:
    """適用後に実体がこうなっているはずの値(変えない項目は前の値のまま)。"""
    expected = {
        "account_id": new.get("account_id", state["account_id"]),
        "amount": new.get("amount", state["amount"]),
        "category_id": new.get("category_id", state["category_id"]),
        "memo": new["memo"] if "memo" in new else _blank(state["memo"]),
        "flag_color": new["flag_color"] if "flag_color" in new else state["flag_color"],
    }
    payee = new.get("payee")
    if payee is None:
        expected["payee_id"] = state["payee_id"]
    elif payee["payee_id"] is not None:
        expected["payee_id"] = payee["payee_id"]
    else:
        expected["payee_name"] = payee["payee_name"]
    return expected


def _payee_body(state: dict, new: dict) -> dict:
    payee = new.get("payee")
    if payee is None:
        return {"payee_id": state["payee_id"]}
    if payee["payee_id"] is not None:
        return {"payee_id": payee["payee_id"]}
    return {"payee_id": None, "payee_name": payee["payee_name"]}


def _after_state(state: dict, changes: list[dict], date_key: str) -> dict:
    """プレビューに見せる変更後の状態(名前つき)。変えない項目は前の値のまま。"""
    after = dict(state)
    for c in changes:
        field = c["field"]
        if field in ("account", "category", "payee"):
            after[f"{field}_id"], after[f"{field}_name"] = c["after_id"], c["after"]
        else:
            after[date_key if field == "date" else field] = c["after"]
    return after


def plan_transaction_edit(
    transaction: dict | None,
    transaction_id: str,
    accounts: list[dict],
    groups: list[dict],
    payees: list[dict],
    request: dict,
    on_date: date,
) -> dict:
    """1件の取引の修正計画。指定した項目だけ変え、振替・分割は対象外、未来の日付は拒む。"""
    state = transaction_state(_live_target(transaction, "取引", transaction_id))
    _reject_unsupported(state, "取引")

    new, changes, warnings, refs = _resolve_edit_fields(state, accounts, groups, payees, request)
    if request.get("date") is not None:
        when = _parse_date(request["date"])
        if when > on_date:
            raise ChangeRequestError(
                f"取引の日付は今日({on_date.isoformat()})以前にしてください: {when.isoformat()}。"
                "未来の日付は YNAB の取引にできません。"
            )
        if when.isoformat() != state["date"]:
            new["date"] = when.isoformat()
            changes.insert(0, {"field": "date", "before": state["date"], "after": new["date"]})
    cleared = request.get("cleared")
    if cleared is not None:
        if cleared not in CLEARED_VALUES:
            raise ChangeRequestError(f"cleared は {CLEARED_VALUES} のどちらかです: {cleared!r}")
        if state["cleared"] == "reconciled":
            raise ChangeRequestError("照合済み(reconciled)の取引の cleared は変えられません。")
        if cleared != state["cleared"]:
            new["cleared"] = cleared
            changes.append({"field": "cleared", "before": state["cleared"], "after": cleared})
    approved = request.get("approved")
    if approved is not None:
        if not isinstance(approved, bool):
            raise ChangeRequestError(f"approved は true / false で指定してください: {approved!r}")
        if approved != state["approved"]:
            new["approved"] = approved
            changes.append({"field": "approved", "before": state["approved"], "after": approved})

    if not _specified(request):
        raise ChangeRequestError("変更する項目が1つも指定されていません。")
    if not changes:
        raise ChangeRequestError("指定された値はすべて今と同じです。変更はありません。")

    body = {
        "account_id": new.get("account_id", state["account_id"]),
        "date": new.get("date", state["date"]),
        "amount": new.get("amount", state["amount"]),
        "category_id": new.get("category_id", state["category_id"]),
        "memo": new["memo"] if "memo" in new else _blank(state["memo"]),
        "flag_color": new["flag_color"] if "flag_color" in new else state["flag_color"],
        "cleared": new.get("cleared", state["cleared"]),
        "approved": new.get("approved", state["approved"]),
        **_payee_body(state, new),
    }
    expected = {
        **_expected_from(state, new),
        "date": body["date"],
        "cleared": body["cleared"],
        "approved": body["approved"],
    }
    plan = {
        "item": state,
        "after": _after_state(state, changes, "date"),
        "changes": changes,
        "body": body,
        "expected": expected,
        "refs": refs,
        "warnings": warnings,
    }
    plan["snapshot"] = _edit_snapshot(state, accounts, groups, payees, refs)
    return plan


def _specified(request: dict) -> bool:
    return any(v is not None and v is not False for v in request.values())


def plan_scheduled_edit(
    scheduled: dict | None,
    scheduled_transaction_id: str,
    accounts: list[dict],
    groups: list[dict],
    payees: list[dict],
    request: dict,
    on_date: date,
) -> dict:
    """1件の予定取引の修正計画。振替・分割は対象外。日付は今日より後〜5年先まで。"""
    state = scheduled_state(_live_target(scheduled, "予定取引", scheduled_transaction_id))
    _reject_unsupported(state, "予定取引")

    new, changes, warnings, refs = _resolve_edit_fields(state, accounts, groups, payees, request)
    limit = add_years(on_date, MAX_YEARS_AHEAD)
    send_date = state["date_next"]
    if request.get("date") is not None:
        when = _parse_date(request["date"])
        if when <= on_date:
            raise ChangeRequestError(
                f"予定取引の日付は今日({on_date.isoformat()})より後にしてください: "
                f"{when.isoformat()}。"
            )
        if when > limit:
            raise ChangeRequestError(
                f"予定取引の日付は{MAX_YEARS_AHEAD}年先({limit.isoformat()})までです: "
                f"{when.isoformat()}"
            )
        if when.isoformat() != state["date_next"]:
            new["date"] = when.isoformat()
            changes.insert(0, {"field": "date", "before": state["date_next"], "after": new["date"]})
            send_date = new["date"]
    elif date.fromisoformat(state["date_next"]) <= on_date:
        raise ChangeRequestError(
            f"この予定取引の次の日付({state['date_next']})が今日以前のため、YNAB が更新を"
            "受け付けません。date に今日より後の日付を指定してください。"
        )
    frequency = request.get("frequency")
    if frequency is not None:
        if frequency not in SCHEDULED_FREQUENCIES:
            raise ChangeRequestError(
                f"frequency は {SCHEDULED_FREQUENCIES} のどれかです: {frequency!r}"
            )
        if frequency != state["frequency"]:
            new["frequency"] = frequency
            changes.append({"field": "frequency", "before": state["frequency"], "after": frequency})

    if not _specified(request):
        raise ChangeRequestError("変更する項目が1つも指定されていません。")
    if not changes:
        raise ChangeRequestError("指定された値はすべて今と同じです。変更はありません。")

    body = {
        "account_id": new.get("account_id", state["account_id"]),
        "date": send_date,
        "amount": new.get("amount", state["amount"]),
        "category_id": new.get("category_id", state["category_id"]),
        "memo": new["memo"] if "memo" in new else _blank(state["memo"]),
        "flag_color": new["flag_color"] if "flag_color" in new else state["flag_color"],
        "frequency": new.get("frequency", state["frequency"]),
        **_payee_body(state, new),
    }
    expected = {**_expected_from(state, new), "frequency": body["frequency"]}
    if "date" in new:
        # 変更前から date_first が同じ日付なら、date_first の一致では反映を確かめられない
        key = "date_next" if new["date"] == state["date_first"] else "date"
        expected[key] = new["date"]
    plan = {
        "item": state,
        "after": _after_state(state, changes, "date_next"),
        "changes": changes,
        "body": body,
        "expected": expected,
        "refs": refs,
        "warnings": warnings,
    }
    plan["snapshot"] = _edit_snapshot(state, accounts, groups, payees, refs)
    return plan


def find_edit_discrepancies(expected: dict, actual: dict, scheduled: bool) -> list[dict]:
    """適用後に期待する値(変えない項目は前の値)と、読み直した実体の食い違いを返す(空なら一致)。"""
    pairs = [
        (key, value, _blank(actual.get(key)) if key in ("memo", "payee_name") else actual.get(key))
        for key, value in expected.items()
        if key != "date"
    ]
    pairs += [
        ("transfer_account_id", None, actual.get("transfer_account_id")),
        ("deleted", False, bool(actual.get("deleted"))),
    ]
    if "date" in expected:
        if scheduled:
            # 予定取引の date がどちらに反映されるかは API 仕様に書かれていない(first / next)
            ok = expected["date"] in (actual.get("date_first"), actual.get("date_next"))
            if not ok:
                pairs.append(("date", expected["date"], actual.get("date_next")))
        else:
            pairs.append(("date", expected["date"], actual.get("date")))
    return [
        {"field": field, "requested": requested, "actual": got}
        for field, requested, got in pairs
        if requested != got
    ]


# --- 取引の削除 -------------------------------------------------------------------------


def plan_transaction_delete(transaction: dict | None, transaction_id: str) -> dict:
    """1件の取引の削除計画(消す対象の全項目と照合用の控え)。"""
    state = transaction_state(_live_target(transaction, "取引", transaction_id))
    warnings = []
    if state["transfer_account_id"]:
        warnings.append("振替の取引。YNAB は振替の相手側の取引も一緒に消す。")
    if state["subtransactions"]:
        warnings.append("分割の取引。分割の内訳もすべて消える。")
    return {"item": state, "warnings": warnings, "snapshot": {"target": state}}


def delete_snapshot(transaction: dict | None) -> dict:
    live = transaction is not None and not transaction.get("deleted")
    return {"target": transaction_state(transaction) if live else None}
