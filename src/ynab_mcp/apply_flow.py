"""適用(apply_*)で共通の「記録して1回だけ送り、読み直して確かめる」部品。

- 送る直前(stage: before_send)と読み直しの後(stage: result)の2行を、同じ attempt_id で残す。
  送る前の行が書けなければ例外になり、送らない。
- 送った後は、どんな失敗でも例外にしない。
- applied=true は、読み直して頼んだとおりと確かめられた(status: confirmed)ときだけ。
- 送信は自動で再送しない。
"""

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import writes
from .client import YnabApiError

RETRY_NOTE = (
    "自動で再送しない。二重入力・二重適用を避けるため、YNAB の画面か読み直し(list_transactions / "
    "list_scheduled_transactions / list_payees / get_categories)で実際の状態を確かめるまで"
    "送り直さず、必要ならその後にプレビューからやり直すこと。"
)
WARNINGS = {
    "mismatch": "読み直した内容が頼んだ内容と違う(discrepancies)。",
    "unconfirmed": "反映されたかどうか確認できていない。",
    "send_failed": "送信を YNAB が断ったため、反映されていない(send_error)。",
}


# YNAB の金額は int64 の milliunits
INT64 = range(-(2**63), 2**63)


class Unverifiable(Exception):
    """読み直しの応答から、反映されたかどうかを確かめられない。"""


def utf8_safe(value: Any) -> Any:
    """UTF-8 にできない文字(対になっていないサロゲート)を \\udXXX の表記に置き換える。"""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {utf8_safe(k): utf8_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [utf8_safe(v) for v in value]
    return value


def safe(value: Any) -> Any:
    """外から来た値を、記録と戻り値に入れられる形にする(できなければ固定の文)。"""
    try:
        cleaned = utf8_safe(value)
        json.dumps(cleaned)
        return cleaned
    except Exception:
        return "(表せない値)"


def safe_rows(rows: list[dict]) -> list[dict]:
    """食い違いの一覧を、形(辞書の一覧)を保ったまま safe にする。"""
    return [{key: safe(value) for key, value in row.items()} for row in rows]


def describe_error(error: Exception) -> str:
    if isinstance(error, (YnabApiError, Unverifiable)):
        return utf8_safe(str(error))
    return utf8_safe(f"{type(error).__name__}: {error}")


def since_date_hint(*dates: str) -> str:
    """取引の確かめ方の案内。list_transactions は since_date が無いと直近1年分しか返さない。"""
    return (
        "list_transactions は since_date が無いと直近1年分しか出ないため、"
        f"since_date={min(dates)} を指定して確かめること。"
    )


def require_entity(value: Any, target_id: str) -> dict:
    """読み直した中身が、頼んだ対象そのものであることを確かめる。"""
    if not isinstance(value, dict) or value.get("id") != target_id:
        raise Unverifiable("読み直しの応答が対象のものではない(中身が空か、id が違うか無い)。")
    return value


def require_fields(value: dict, keys: list[str]) -> None:
    """照合に要る欄が読み直しの応答にあることを確かめる(null は値として照合する)。"""
    missing = [key for key in keys if key not in value]
    if missing:
        raise Unverifiable(f"読み直しの応答に欄が無い: {', '.join(missing)}。")


def require_amount(value: dict, key: str, nullable: bool = False) -> None:
    """読み直した金額が int64 の整数であることを確かめる。"""
    require_fields(value, [key])
    amount = value[key]
    if amount is None and nullable:
        return
    if type(amount) is not int or amount not in INT64:
        raise Unverifiable(f"読み直した {key} が int64 の範囲の整数ではない。")


class Attempt:
    """1回の適用の変更記録。"""

    def __init__(self, path: Path, log_base: dict, attempt_id: str | None = None):
        self._path = path
        self.attempt_id = attempt_id or uuid4().hex
        self._log_base = {**log_base, "attempt_id": self.attempt_id}

    def before_send(self) -> None:
        """送る前の行を書く。書けなければ例外(呼び出し側は送らない)。"""
        record = {**self._log_base, "stage": "before_send", "status": "unconfirmed"}
        writes.append_log(self._path, {k: safe(v) for k, v in record.items()})

    def record(self, outcome: dict) -> str | None:
        """結果の行を書く。書けなくても例外にせず、理由を返す。"""
        try:
            record = {**self._log_base, "stage": "result", **outcome}
            writes.append_log(self._path, {k: safe(v) for k, v in record.items()})
        except Exception as e:
            return utf8_safe(f"書き込み後に変更記録へ書けませんでした: {type(e).__name__}: {e}")
        return None


async def send_once(send: Callable[[], Awaitable[Any]]) -> tuple[Any, str | None, bool]:
    """1回だけ送る。(応答, 失敗の理由, サーバーが断ったか) を返す。

    断られた以外の失敗(時間切れ・5xx・読めない応答など)は、反映されたかもしれない。
    """
    try:
        return await send(), None, False
    except Exception as e:
        return None, describe_error(e), isinstance(e, YnabApiError) and e.rejected


async def apply_once(
    attempt: Attempt,
    send: Callable[[], Awaitable[Any]],
    check: Callable[[Any, dict], Awaitable[list[dict]]],
    extra: dict | None = None,
    hint: str = "",
) -> dict:
    """記録 → 送信 → 読み直し → 記録を行い、戻り値に足す項目を返す。

    check(応答, found) は読み直して食い違いの一覧を返し、読み直した実体を found["actual"] に入れる。
    確かめられないときは例外を投げる。extra は check が埋める追加の項目(記録と戻り値の両方に入る)。
    hint は confirmed でないときの warning に足す、確かめ方の案内。
    """
    extra = {} if extra is None else extra
    attempt.before_send()
    response, send_error, rejected = await send_once(send)
    found: dict = {"actual": None}
    discrepancies: list[dict] = []
    reread_error = None
    if rejected:
        status = "send_failed"
    else:
        try:
            discrepancies = await check(response, found)
            status = "mismatch" if discrepancies else "confirmed"
        except Exception as e:
            status = "unconfirmed"
            reread_error = (
                str(e)
                if isinstance(e, Unverifiable)
                else f"書き込み後の読み直しに失敗した: {describe_error(e)}"
            )
    outcome = {
        "status": status,
        "discrepancies": safe_rows(discrepancies),
        "send_error": send_error,
        "reread_error": reread_error,
        **extra,
    }
    log_error = attempt.record({**outcome, "actual": found["actual"]})
    result = {
        "applied": status == "confirmed",
        "confirmed": status == "confirmed",
        "attempt_id": attempt.attempt_id,
        **safe(outcome),
    }
    if status != "confirmed":
        result["warning"] = safe(f"{WARNINGS[status]}{reread_error or ''}{hint}{RETRY_NOTE}")
    if log_error:
        result["log_error"] = log_error
    return result
