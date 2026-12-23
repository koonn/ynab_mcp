"""書き込みが反映されたと確かめられないときに「適用済み」と返さないことのテスト。値はすべて架空。

偽の YNAB は各 Tool のテストのものを使い、送信と読み直しの応答だけをここで壊す。
"""

import asyncio
import copy
import json
from dataclasses import dataclass
from types import SimpleNamespace

import httpx
import pytest
import test_create_tools
import test_edit_tools
import test_write_tools

from ynab_mcp import create_plans
from ynab_mcp.client import YnabClient
from ynab_mcp.config import load_settings
from ynab_mcp.create_tools import (
    apply_create_scheduled_transaction,
    apply_create_transaction,
    preview_create_scheduled_transaction,
    preview_create_transaction,
)
from ynab_mcp.edit_tools import (
    apply_delete_transaction,
    apply_rename_payee,
    apply_update_scheduled_transaction,
    apply_update_transaction,
    preview_delete_transaction,
    preview_rename_payee,
    preview_update_scheduled_transaction,
    preview_update_transaction,
)
from ynab_mcp.server import mcp  # noqa: F401  (循環importを避ける)
from ynab_mcp.write_tools import apply_budget_changes, preview_assignments, preview_targets
from ynab_mcp.writes import PendingStore, append_log


@dataclass
class Flow:
    fake: type
    preview: object
    apply: object
    read: str  # 読み直しのパス(末尾一致)
    key: str  # 読み直しの応答の data のキー
    create: bool = False


def _create_args(**over):
    return (
        dict(
            account="a1", direction="expense", amount=1200, payee_name="テスト商店", budget_id="b1"
        )
        | over
    )


FLOWS = {
    "transaction_delete": Flow(
        test_edit_tools.FakeYnab,
        lambda c: preview_delete_transaction(c, "t1", budget_id="b1"),
        apply_delete_transaction,
        "/transactions/t1",
        "transaction",
    ),
    "transaction_update": Flow(
        test_edit_tools.FakeYnab,
        lambda c: preview_update_transaction(c, "t1", memo="新しいメモ", budget_id="b1"),
        apply_update_transaction,
        "/transactions/t1",
        "transaction",
    ),
    "scheduled_update": Flow(
        test_edit_tools.FakeYnab,
        lambda c: preview_update_scheduled_transaction(c, "s1", memo="新しいメモ", budget_id="b1"),
        apply_update_scheduled_transaction,
        "/scheduled_transactions/s1",
        "scheduled_transaction",
    ),
    "payee_rename": Flow(
        test_edit_tools.FakeYnab,
        lambda c: preview_rename_payee(c, "p2", "新書店", budget_id="b1"),
        apply_rename_payee,
        "/payees",
        "payees",
    ),
    "transaction_create": Flow(
        test_create_tools.FakeYnab,
        lambda c: preview_create_transaction(c, **_create_args(date="2026-12-01")),
        apply_create_transaction,
        "/transactions/t1",
        "transaction",
        create=True,
    ),
    "scheduled_create": Flow(
        test_create_tools.FakeYnab,
        lambda c: preview_create_scheduled_transaction(
            c, **_create_args(date="2026-12-25", frequency="monthly")
        ),
        apply_create_scheduled_transaction,
        "/scheduled_transactions/s1",
        "scheduled_transaction",
        create=True,
    ),
    "assignments": Flow(
        test_write_tools.FakeYnab,
        lambda c: preview_assignments(
            c,
            month="2026-12",
            changes=[
                {"category_id": "food", "delta": -5000},
                {"category_id": "fun", "delta": 5000},
            ],
            budget_id="b1",
        ),
        apply_budget_changes,
        "/months/2026-12-01",
        "month",
    ),
    "targets": Flow(
        test_write_tools.FakeYnab,
        lambda c: preview_targets(
            c,
            changes=[
                {"category_id": "food", "goal_target": 1000},
                {"category_id": "fun", "goal_target": 2000},
            ],
            budget_id="b1",
        ),
        apply_budget_changes,
        "/categories",
        "category_groups",
    ),
}
ALL = list(FLOWS)
BY_ID = [f for f in ALL if f.endswith(("delete", "update", "create"))]
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


class Crash(BaseException):
    pass


class Harness:
    """1つの流れ。send / reread に壊し方を入れてから apply() する。"""

    def __init__(self, name, log_path):
        self.flow = FLOWS[name]
        self.ynab = self.flow.fake()
        self.log_path = log_path
        # 送信の壊し方: timeout / not_json / no_data / crash / ignored / 整数(HTTP ステータス)
        self.send = None
        self.send_applies = True  # 壊れた応答でも、YNAB 側には反映されたか
        self.fail_from = 1  # 何回目の送信から壊すか
        self.reread = None  # 読み直しの壊し方: timeout / not_json / null / other_id / no_id
        self.sent: list[str] = []
        client = YnabClient(load_settings(), transport=httpx.MockTransport(self._handler))
        lifespan = SimpleNamespace(client=client, pending=PendingStore())
        self.ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=lifespan))

    def _handler(self, request):
        if request.method in WRITE_METHODS:
            return self._write(request)
        response = self.ynab.handler(request)
        if not (self.sent and self.reread and request.url.path.endswith(self.flow.read)):
            return response
        if self.reread == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if self.reread == "not_json":
            return httpx.Response(200, text="<html>maintenance</html>")
        value = None
        if self.reread != "null":
            value = json.loads(response.content)["data"][self.flow.key]
            _break_ids(value, self.reread)
        return httpx.Response(200, json={"data": {self.flow.key: value}})

    def _write(self, request):
        self.sent.append(f"{request.method} {request.url.path}")
        if self.send is None or len(self.sent) < self.fail_from:
            return self.ynab.handler(request)
        if isinstance(self.send, int):
            return httpx.Response(self.send, json={"error": {"detail": "boom"}})
        if self.send == "ignored":  # いつもどおりの成功を返すが、何も変わらない
            before = copy.deepcopy(_state(self.ynab))
            response = self.ynab.handler(request)
            vars(self.ynab).update(before)
            return response
        if self.send_applies:
            self.ynab.handler(request)
        if self.send == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if self.send == "not_json":
            return httpx.Response(200, text="not json")
        if self.send == "no_data":
            return httpx.Response(200, json={"data": None})
        raise Crash

    def token(self):
        return asyncio.run(self.flow.preview(self.ctx))["confirmation_token"]

    def apply(self):
        return asyncio.run(self.flow.apply(self.ctx, self.token()))

    def log(self):
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text("utf-8").splitlines()]


def _state(ynab):
    """偽の YNAB の中身(控えを取って戻す分)。"""
    names = ("categories", "rta", "transactions", "scheduled", "payees")
    return {name: getattr(ynab, name) for name in names if hasattr(ynab, name)}


def _break_ids(value, how):
    """読み直した中身の id を、別の値にするか消す。一覧・入れ子はすべての要素に行う。"""
    if isinstance(value, list):
        for item in value:
            _break_ids(item, how)
        return
    if "id" in value:
        if how == "no_id":
            del value["id"]
        else:
            value["id"] = "other"
    elif "month" in value:  # 月の詳細
        if how == "no_id":
            del value["month"]
        else:
            value["month"] = "2026-11-01"
    for nested in value.values():
        if isinstance(nested, list):
            _break_ids(nested, how)


@pytest.fixture
def log_path(monkeypatch, tmp_path):
    path = tmp_path / "changes.jsonl"
    monkeypatch.setenv("YNAB_API_TOKEN", "test-token")
    monkeypatch.setenv("YNAB_ALLOW_WRITE", "1")
    monkeypatch.setenv("YNAB_MCP_WRITE_LOG", str(path))
    monkeypatch.delenv("YNAB_DEFAULT_BUDGET_ID", raising=False)
    monkeypatch.setattr(create_plans, "today", lambda: test_edit_tools.TODAY)
    return path


def assert_not_applied(result, status):
    assert (result["applied"], result["confirmed"], result["status"]) == (False, False, status)
    assert "送り直さ" in result["warning"]
    json.dumps(result, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("name", ALL)
def test_confirmed_write_leaves_two_lines_with_one_attempt_id(name, log_path):
    h = Harness(name, log_path)
    result = h.apply()

    assert (result["applied"], result["status"]) == (True, "confirmed")
    assert "warning" not in result
    log = h.log()
    assert {r["attempt_id"] for r in log} == {result["attempt_id"]}
    sends = len(h.sent)
    assert log[0]["stage"] == "before_send" and log[-1]["stage"] == "result"
    assert sum(r["stage"] == "before_send" for r in log) == sends
    assert sum(r["stage"] == "result" for r in log) == sends
    assert all(r["status"] == "unconfirmed" for r in log if r["stage"] == "before_send")


@pytest.mark.parametrize("name", ALL)
def test_reread_that_differs_is_not_applied(name, log_path):
    h = Harness(name, log_path)
    if h.flow.create:
        h.ynab.mutate = {"amount": -1}
    else:
        h.send = "ignored"
    result = h.apply()

    assert_not_applied(result, "mismatch")
    assert h.log()[-1]["status"] == "mismatch"


@pytest.mark.parametrize("name", ALL)
def test_crash_right_after_send_leaves_a_record(name, log_path):
    h = Harness(name, log_path)
    h.send = "crash"
    with pytest.raises(Crash):
        h.apply()

    assert len(h.sent) == 1
    (record,) = h.log()
    assert (record["stage"], record["status"]) == ("before_send", "unconfirmed")


@pytest.mark.parametrize("name", ALL)
def test_nothing_is_sent_when_the_first_record_cannot_be_written(name, log_path, monkeypatch):
    h = Harness(name, log_path)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr("ynab_mcp.writes.append_log", fail)
    with pytest.raises(OSError):
        h.apply()
    assert h.sent == []


@pytest.mark.parametrize("name", ALL)
def test_result_line_failure_still_returns_a_result(name, log_path, monkeypatch):
    h = Harness(name, log_path)

    def fail_result_line(path, record):
        if record.get("stage") != "before_send":
            "\ud800".encode()
        append_log(path, record)

    monkeypatch.setattr("ynab_mcp.writes.append_log", fail_result_line)
    result = h.apply()

    assert result["status"] == "confirmed"
    assert result["log_error"]


@pytest.mark.parametrize("applies", [True, False])
@pytest.mark.parametrize("send", ["timeout", "not_json", "no_data", 500])
@pytest.mark.parametrize("name", ALL)
def test_unknown_send_outcome_returns_a_result_and_is_not_resent(name, log_path, send, applies):
    h = Harness(name, log_path)
    h.send, h.send_applies = send, applies
    applies = applies and send != 500
    result = h.apply()

    assert len(h.sent) == 1
    # POST は data が null でも呼び出しは成り立つので、読み直せない理由の側に出る
    assert result["send_error"] or (h.flow.create and result["reread_error"])
    if h.flow.create:  # id が分からないので読み直せない
        assert_not_applied(result, "unconfirmed")
    elif name in ("assignments", "targets"):  # 2件目は送っていない
        assert_not_applied(result, "mismatch" if not applies else "not_sent")
        assert [c["status"] for c in result["changes"]] == [
            "confirmed" if applies else "mismatch",
            "not_sent",
        ]
    elif applies:
        assert (result["applied"], result["status"]) == (True, "confirmed")
    else:
        assert_not_applied(result, "mismatch")
    assert h.log()[-1]["stage"] == "result"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 429])
@pytest.mark.parametrize("name", ALL)
def test_rejection_is_send_failed(name, log_path, status):
    h = Harness(name, log_path)
    h.send = status
    result = h.apply()

    assert_not_applied(result, "send_failed")
    assert len(h.sent) == 1
    assert result["send_error"]
    assert "send_failed" in [r["status"] for r in h.log()]


@pytest.mark.parametrize("reread", ["timeout", "not_json", "null", "other_id", "no_id"])
@pytest.mark.parametrize("name", ALL)
def test_reread_that_proves_nothing_is_unconfirmed(name, log_path, reread):
    h = Harness(name, log_path)
    h.reread = reread
    result = h.apply()

    assert_not_applied(result, "unconfirmed")
    assert len(h.sent) == (2 if name in ("assignments", "targets") else 1)
    assert h.log()[-1]["status"] == "unconfirmed"


@pytest.mark.parametrize("deleted", [None, "true", 1])
def test_delete_reread_without_a_boolean_deleted_is_unconfirmed(log_path, deleted):
    h = Harness("transaction_delete", log_path)
    original = h.ynab.handler

    def odd(request):
        if request.method == "GET" and h.sent:
            data = {"transaction": {"id": "t1", "deleted": deleted}}
            return httpx.Response(200, json={"data": data})
        return original(request)

    h.ynab.handler = odd
    assert_not_applied(h.apply(), "unconfirmed")


@pytest.mark.parametrize(
    "send,second", [("timeout", "mismatch"), (500, "mismatch"), (400, "send_failed")]
)
@pytest.mark.parametrize("name", ["assignments", "targets"])
def test_partial_failure_says_which_is_done_and_which_is_not_sent(name, log_path, send, second):
    h = Harness(name, log_path)
    changes = 3
    if name == "assignments":
        h.flow = Flow(**{**vars(h.flow), "preview": _three_assignments})
    else:
        h.flow = Flow(**{**vars(h.flow), "preview": _three_targets})
    h.send, h.send_applies, h.fail_from = send, False, 2
    result = h.apply()

    assert result["applied"] is False
    assert len(h.sent) == 2
    statuses = [c["status"] for c in result["changes"]]
    assert statuses == ["confirmed", second, "not_sent"]
    assert [c["applied"] for c in result["changes"]] == [True, False, False]
    for label in ("食費", "娯楽", "家賃"):
        assert label in result["warning"]
    results = {r["category_id"]: r["status"] for r in h.log() if r["stage"] == "result"}
    assert results == dict(zip(["food", "fun", "rent"], statuses, strict=True))
    assert len(results) == changes


def _three_assignments(c):
    changes = [{"category_id": i, "delta": 1000} for i in ("food", "fun", "rent")]
    return preview_assignments(c, month="2026-12", changes=changes, budget_id="b1")


def _three_targets(c):
    changes = [{"category_id": i, "goal_target": 1000} for i in ("food", "fun", "rent")]
    return preview_targets(c, changes=changes, budget_id="b1")


def test_record_failure_between_items_stops_sending_without_raising(log_path, monkeypatch):
    h = Harness("assignments", log_path)

    def fail_second(path, record):
        if record.get("category_id") == "fun":
            raise OSError("disk full")
        append_log(path, record)

    monkeypatch.setattr("ynab_mcp.writes.append_log", fail_second)
    result = h.apply()

    assert len(h.sent) == 1
    assert_not_applied(result, "not_sent")
    assert [c["status"] for c in result["changes"]] == ["confirmed", "not_sent"]
    assert result["log_error"]


@pytest.mark.parametrize(
    "request_,goal",
    [
        ({"goal_target": 1000, "goal_frequency": "weekly"}, ("NEED", 1_000_000, 2)),
        ({"goal_target": 1000, "goal_frequency": "monthly"}, ("NEED", 1_000_000, 1)),
        ({"clear_target": True}, (None, None, None)),
    ],
)
def test_target_frequency_and_clear_are_checked(log_path, request_, goal):
    """YNAB は goal_frequency を goal_cadence(1=月, 2=週, 13=年)で返す。"""
    h = Harness("targets", log_path)
    cid = "rent"
    h.flow = Flow(
        **{
            **vars(h.flow),
            "preview": lambda c: preview_targets(
                c, changes=[{"category_id": cid, **request_}], budget_id="b1"
            ),
        }
    )
    original = h.ynab.handler

    def ynab_like(request):
        response = original(request)
        if request.method == "PATCH":
            keys = ("goal_type", "goal_target", "goal_cadence")
            h.ynab.categories[cid].update(dict(zip(keys, goal, strict=True)))
        return response

    h.ynab.handler = ynab_like
    assert h.apply()["status"] == "confirmed"


def test_scheduled_date_equal_to_date_first_must_move_date_next(log_path):
    """変更前から date_first と一致する日付は、date_first の一致では確かめられない。"""
    h = Harness("scheduled_update", log_path)
    h.ynab.scheduled["s1"].update(date_first="2026-12-20", date_next="2026-12-25")
    h.flow = Flow(
        **{
            **vars(h.flow),
            "preview": lambda c: preview_update_scheduled_transaction(
                c, "s1", date="2026-12-20", budget_id="b1"
            ),
        }
    )
    h.send = "ignored"
    assert_not_applied(h.apply(), "mismatch")
