"""書き込み Tool(確認つき2段階)のテスト。YNAB API は httpx.MockTransport で偽装する。"""

import asyncio
import json
import re
from types import SimpleNamespace

import httpx
import pytest

from ynab_mcp.client import YnabApiError, YnabClient
from ynab_mcp.config import load_settings
from ynab_mcp.server import mcp  # noqa: F401  (toolsより先にimportして循環を避ける)
from ynab_mcp.tools import list_scheduled_transactions
from ynab_mcp.write_tools import (
    apply_budget_changes,
    apply_delete_scheduled_transaction,
    preview_assignments,
    preview_delete_scheduled_transaction,
    preview_targets,
)
from ynab_mcp.writes import ChangeRequestError, PendingStore, append_log

MONTH = "2026-12-01"


class FakeYnab:
    """月のカテゴリと目標を持つ偽の YNAB。PATCH で状態が変わる。"""

    def __init__(self):
        self.rta = 50_000_000
        self.categories = {
            "food": self._category("food", "食費", 30_000_000),
            "fun": self._category("fun", "娯楽", 10_000_000),
            "rent": self._category("rent", "家賃", 80_000_000, goal_type="NEED"),
        }
        self.patches: list[tuple[str, dict]] = []
        self.deletes: list[str] = []
        self.scheduled = {
            "s1": self._scheduled("s1", "解約済みサブスク", -980_000),
            "s2": self._scheduled("s2", "家賃", -80_000_000),
        }
        self.ignore_delete = False
        # "timeout" / "unreadable" なら DELETE の応答が返らない・読めない(削除は ignore_delete 次第)
        self.delete_failure: str | None = None
        # 削除の後の1件取得の壊れ方。None なら今の状態を返す
        self.reread_failure: str | int | dict | None = None
        self.gone_is_404 = False
        self.single_reads = 0
        self.fail_patch_for: str | None = None

    @staticmethod
    def _category(cid, name, budgeted, goal_type=None):
        return {
            "id": cid,
            "name": name,
            "category_group_id": "g1",
            "category_group_name": "暮らし",
            "budgeted": budgeted,
            "activity": 0,
            "balance": budgeted,
            "hidden": False,
            "deleted": False,
            "goal_type": goal_type,
            "goal_target": 80_000_000 if goal_type else None,
            "goal_target_date": None,
            "goal_needs_whole_amount": None,
            "goal_cadence": 1 if goal_type else None,
            "goal_cadence_frequency": 1 if goal_type else None,
            "goal_day": None,
        }

    @staticmethod
    def _scheduled(sid, payee, amount):
        return {
            "id": sid,
            "date_first": "2026-01-15",
            "date_next": "2026-12-15",
            "frequency": "monthly",
            "amount": amount,
            "memo": "メモ",
            "flag_color": None,
            "account_id": "acc1",
            "account_name": "クレカ",
            "payee_id": f"p-{sid}",
            "payee_name": payee,
            "category_id": "fun",
            "category_name": "娯楽",
            "transfer_account_id": None,
            "deleted": False,
            "subtransactions": [],
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        if request.method == "GET" and path == "/budgets/b1/scheduled_transactions":
            # 実 YNAB は削除済みも返しうる。deleted: true のものも混ぜて返す
            items = [dict(t) for t in self.scheduled.values()]
            return httpx.Response(200, json={"data": {"scheduled_transactions": items}})
        prefix = "/budgets/b1/scheduled_transactions/"
        if request.method == "GET" and path.startswith(prefix):
            self.single_reads += 1
            item = self.scheduled.get(path.removeprefix(prefix))
            if self.reread_failure == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            if self.reread_failure == "network":
                raise httpx.ConnectError("unreachable", request=request)
            if self.reread_failure == "unreadable":
                return httpx.Response(200, text="<html>maintenance</html>")
            if isinstance(self.reread_failure, dict):  # 200 の中身をそのまま差し替える
                return httpx.Response(200, json={"data": self.reread_failure})
            if self.reread_failure == "empty":
                return httpx.Response(200, json={"data": {"scheduled_transaction": {}}})
            if isinstance(self.reread_failure, int):
                return httpx.Response(self.reread_failure, json={"error": {"detail": "x"}})
            if item is None or (item["deleted"] and self.gone_is_404):
                return httpx.Response(404, json={"error": {"detail": "not found"}})
            return httpx.Response(200, json={"data": {"scheduled_transaction": dict(item)}})
        if request.method == "DELETE":
            sid = path.rsplit("/", 1)[-1]
            if not path.startswith("/budgets/b1/scheduled_transactions/") or (
                sid not in self.scheduled
            ):
                return httpx.Response(404, json={"error": {"detail": "not found"}})
            self.deletes.append(sid)
            if not self.ignore_delete:
                self.scheduled[sid]["deleted"] = True
            if self.delete_failure == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            if self.delete_failure == "unreadable":
                return httpx.Response(200, text="not json")
            return httpx.Response(
                200, json={"data": {"scheduled_transaction": dict(self.scheduled[sid])}}
            )
        if request.method == "GET" and path == f"/budgets/b1/months/{MONTH}":
            month = {
                "month": MONTH,
                "to_be_budgeted": self.rta,
                "categories": [dict(c) for c in self.categories.values()],
            }
            return httpx.Response(200, json={"data": {"month": month}})
        if request.method == "GET" and path == "/budgets/b1/categories":
            group = {
                "id": "g1",
                "name": "暮らし",
                "categories": [dict(c) for c in self.categories.values()],
            }
            return httpx.Response(200, json={"data": {"category_groups": [group]}})
        if request.method == "PATCH":
            body = json.loads(request.content)["category"]
            self.patches.append((path, body))
            cid = path.rsplit("/", 1)[-1]
            if cid == self.fail_patch_for:
                error = {"id": "400", "name": "bad_request", "detail": "invalid budgeted"}
                return httpx.Response(400, json={"error": error})
            category = self.categories[cid]
            if re.fullmatch(rf"/budgets/b1/months/{MONTH}/categories/\w+", path):
                self.rta -= body["budgeted"] - category["budgeted"]
                category["budgeted"] = body["budgeted"]
            elif re.fullmatch(r"/budgets/b1/categories/\w+", path):
                category.update(body)
            else:
                return httpx.Response(404, json={"error": {"detail": "not found"}})
            return httpx.Response(
                200, json={"data": {"category": dict(category), "server_knowledge": 1}}
            )
        return httpx.Response(404, json={"error": {"detail": "not found"}})


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("YNAB_API_TOKEN", "test-token")
    monkeypatch.setenv("YNAB_ALLOW_WRITE", "1")
    monkeypatch.setenv("YNAB_MCP_WRITE_LOG", str(tmp_path / "log" / "changes.jsonl"))
    monkeypatch.delenv("YNAB_DEFAULT_BUDGET_ID", raising=False)
    return tmp_path / "log" / "changes.jsonl"


@pytest.fixture
def ynab():
    return FakeYnab()


@pytest.fixture
def ctx(env, ynab):
    client = YnabClient(load_settings(), transport=httpx.MockTransport(ynab.handler))
    lifespan_context = SimpleNamespace(client=client, pending=PendingStore())
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=lifespan_context))


def run(coro):
    return asyncio.run(coro)


def preview_move(ctx):
    """食費から娯楽へ5,000円移すプレビュー。"""
    changes = [{"category_id": "food", "delta": -5000}, {"category_id": "fun", "delta": 5000}]
    return run(preview_assignments(ctx, month="2026-12", changes=changes, budget_id="b1"))


def read_log(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class TestPreviewAssignments:
    def test_shows_before_after_and_ready_to_assign_without_writing(self, ctx, ynab):
        result = preview_move(ctx)
        assert ynab.patches == []
        assert result["month"] == MONTH
        food, fun = result["changes"]
        assert (food["category_name"], food["before"], food["after"]) == ("食費", 30000, 25000)
        assert food["after_milliunits"] == 25_000_000
        assert food["difference"] == -5000
        assert (fun["before"], fun["after"]) == (10000, 15000)
        # 移すだけなら Ready to Assign は変わらない
        assert result["ready_to_assign"]["before"] == result["ready_to_assign"]["after"] == 50000
        assert result["confirmation_token"]
        assert result["warnings"] == []

    def test_warns_when_assignment_goes_negative(self, ctx):
        changes = [{"category_id": "fun", "delta": -12000}]
        result = run(preview_assignments(ctx, month=MONTH, changes=changes, budget_id="b1"))
        assert result["warnings"] == ["娯楽 の割り当てがマイナスになる(-2000.0)。"]

    def test_absolute_amount_changes_ready_to_assign(self, ctx):
        changes = [{"category_id": "food", "budgeted_milliunits": 42_000_000}]
        result = run(preview_assignments(ctx, month=MONTH, changes=changes, budget_id="b1"))
        assert result["ready_to_assign"]["after_milliunits"] == 38_000_000
        assert result["ready_to_assign"]["difference"] == -12000

    def test_reads_fresh_values_not_the_cache(self, ctx, ynab):
        client = ctx.request_context.lifespan_context.client
        run(client.get_month("b1", MONTH))  # キャッシュに古い値を入れる
        ynab.categories["food"]["budgeted"] = 31_000_000
        result = preview_move(ctx)
        assert result["changes"][0]["before"] == 31000


class TestApplyAssignments:
    def test_applies_rereads_and_logs(self, ctx, ynab, env):
        token = preview_move(ctx)["confirmation_token"]
        result = run(apply_budget_changes(ctx, confirmation_token=token))

        assert [body for _, body in ynab.patches] == [
            {"budgeted": 25_000_000},
            {"budgeted": 15_000_000},
        ]
        assert result["applied"] is True
        assert [(c["before"], c["now"], c["matches_request"]) for c in result["changes"]] == [
            (30000, 25000, True),
            (10000, 15000, True),
        ]
        assert result["ready_to_assign"]["now_milliunits"] == 50_000_000

        log = [r for r in read_log(env) if r["stage"] == "result"]
        assert [(r["category_id"], r["before_milliunits"], r["after_milliunits"]) for r in log] == [
            ("food", 30_000_000, 25_000_000),
            ("fun", 10_000_000, 15_000_000),
        ]
        assert all(r["month"] == MONTH and r["kind"] == "assignment" for r in log)
        assert all(r["applied_at"] for r in log)

    def test_refuses_when_value_changed_after_preview(self, ctx, ynab, env):
        token = preview_move(ctx)["confirmation_token"]
        ynab.categories["fun"]["budgeted"] = 12_000_000  # 別の場所で書き換えられた

        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_budget_changes(ctx, confirmation_token=token))
        assert ynab.patches == []
        assert not env.exists() or read_log(env) == []

    def test_refuses_when_ready_to_assign_changed_after_preview(self, ctx, ynab):
        token = preview_move(ctx)["confirmation_token"]
        ynab.rta += 1_000_000  # 収入が入った

        with pytest.raises(YnabApiError, match="ready_to_assign"):
            run(apply_budget_changes(ctx, confirmation_token=token))
        assert ynab.patches == []

    def test_token_is_single_use_even_after_refusal(self, ctx, ynab):
        token = preview_move(ctx)["confirmation_token"]
        ynab.rta += 1
        with pytest.raises(YnabApiError):
            run(apply_budget_changes(ctx, confirmation_token=token))
        ynab.rta -= 1
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_budget_changes(ctx, confirmation_token=token))

    def test_token_cannot_be_reused_after_success(self, ctx):
        token = preview_move(ctx)["confirmation_token"]
        run(apply_budget_changes(ctx, confirmation_token=token))
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_budget_changes(ctx, confirmation_token=token))

    def test_unknown_token_is_rejected(self, ctx, ynab):
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_budget_changes(ctx, confirmation_token="made-up"))
        assert ynab.patches == []

    def test_partial_failure_reports_and_logs_only_what_was_applied(self, ctx, ynab, env):
        token = preview_move(ctx)["confirmation_token"]
        ynab.fail_patch_for = "fun"
        result = run(apply_budget_changes(ctx, confirmation_token=token))

        assert (result["applied"], result["status"]) == (False, "send_failed")
        assert [c["status"] for c in result["changes"]] == ["confirmed", "send_failed"]
        assert "invalid budgeted" in result["send_error"] and "食費" in result["warning"]
        assert [
            (r["category_id"], r["status"]) for r in read_log(env) if r["stage"] == "result"
        ] == [
            ("food", "confirmed"),
            ("fun", "send_failed"),
        ]


class TestTargets:
    def test_preview_then_apply_sets_goal_target(self, ctx, ynab, env):
        changes = [{"category_id": "rent", "goal_target": 85000}]
        preview = run(preview_targets(ctx, changes=changes, budget_id="b1"))
        assert ynab.patches == []
        change = preview["changes"][0]
        assert change["before"]["goal_target"] == 80000
        assert change["before"]["goal_target_milliunits"] == 80_000_000
        assert change["requested"] == {"goal_target_milliunits": 85_000_000, "goal_target": 85000}

        result = run(apply_budget_changes(ctx, confirmation_token=preview["confirmation_token"]))
        assert ynab.patches == [("/budgets/b1/categories/rent", {"goal_target": 85_000_000})]
        assert result["changes"][0]["now"]["goal_target"] == 85000
        before, record = read_log(env)
        assert before["stage"] == "before_send"
        assert record["kind"] == "target"
        assert record["before"]["goal_target"] == 80_000_000
        assert record["after"] == {"goal_target": 85_000_000}

    def test_refuses_when_goal_changed_after_preview(self, ctx, ynab):
        changes = [{"category_id": "rent", "goal_target": 85000}]
        token = run(preview_targets(ctx, changes=changes, budget_id="b1"))["confirmation_token"]
        ynab.categories["rent"]["goal_target"] = 90_000_000
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_budget_changes(ctx, confirmation_token=token))
        assert ynab.patches == []

    def test_clear_target_sends_null(self, ctx, ynab):
        changes = [{"category_id": "rent", "clear_target": True}]
        token = run(preview_targets(ctx, changes=changes, budget_id="b1"))["confirmation_token"]
        run(apply_budget_changes(ctx, confirmation_token=token))
        assert ynab.patches == [("/budgets/b1/categories/rent", {"goal_target": None})]


class TestWriteDisabled:
    @pytest.mark.parametrize("value", [None, "0", "true"])
    def test_write_tools_error_and_send_nothing(self, ctx, ynab, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("YNAB_ALLOW_WRITE")
        else:
            monkeypatch.setenv("YNAB_ALLOW_WRITE", value)
        with pytest.raises(YnabApiError, match="YNAB_ALLOW_WRITE=1"):
            preview_move(ctx)
        with pytest.raises(YnabApiError, match="YNAB_ALLOW_WRITE=1"):
            run(preview_targets(ctx, changes=[{"category_id": "rent"}], budget_id="b1"))
        with pytest.raises(YnabApiError, match="YNAB_ALLOW_WRITE=1"):
            run(apply_budget_changes(ctx, confirmation_token="x"))

    def test_client_refuses_patch_even_if_called_directly(self, env, ynab, monkeypatch):
        monkeypatch.delenv("YNAB_ALLOW_WRITE")
        client = YnabClient(load_settings(), transport=httpx.MockTransport(ynab.handler))
        with pytest.raises(YnabApiError, match="YNAB_ALLOW_WRITE=1"):
            run(client.update_month_category("b1", MONTH, "food", 1))
        assert ynab.patches == []

    def test_disabling_after_preview_blocks_apply(self, ctx, ynab, monkeypatch):
        token = preview_move(ctx)["confirmation_token"]
        monkeypatch.setenv("YNAB_ALLOW_WRITE", "0")
        with pytest.raises(YnabApiError, match="YNAB_ALLOW_WRITE=1"):
            run(apply_budget_changes(ctx, confirmation_token=token))
        assert ynab.patches == []


# --- 予定取引の削除 -----------------------------------------------------------------


def preview_delete(ctx, sid="s1"):
    return run(
        preview_delete_scheduled_transaction(ctx, scheduled_transaction_id=sid, budget_id="b1")
    )


def apply_delete(ctx):
    token = preview_delete(ctx)["confirmation_token"]
    return run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))


def assert_unconfirmed(result, reason):
    assert result["applied"] is False and result["confirmed_gone"] is False
    assert (result["status"], result["unconfirmed_reason"]) == ("unconfirmed", reason)
    assert "再送しない" in result["warning"] and "YNAB の画面" in result["warning"]
    assert "deleted" not in result and result["target"]["id"] == "s1"


class TestListScheduledTransactions:
    def test_returns_fields_and_skips_deleted(self, ctx, ynab):
        ynab.scheduled["s2"]["deleted"] = True
        result = run(list_scheduled_transactions(ctx, budget_id="b1"))
        assert [t["id"] for t in result] == ["s1"]
        t = result[0]
        assert t["date_next"] == "2026-12-15"
        assert t["frequency"] == "monthly"
        assert t["payee_name"] == "解約済みサブスク"
        assert t["amount_milliunits"] == -980_000
        assert t["amount"] == -980.0
        assert (t["account_name"], t["category_name"], t["memo"]) == ("クレカ", "娯楽", "メモ")


class TestPreviewDeleteScheduled:
    def test_shows_all_fields_without_deleting(self, ctx, ynab):
        result = preview_delete(ctx)
        assert ynab.deletes == []
        assert result["confirmation_token"]
        assert result["irreversible"] is True
        shown = result["scheduled_transaction"]
        assert shown["id"] == "s1"
        assert shown["payee_name"] == "解約済みサブスク"
        assert shown["amount_milliunits"] == -980_000
        assert shown["account_id"] == "acc1"
        assert "同意" in result["note"] and "元に戻せない" in result["note"]

    def test_unknown_id_is_an_error(self, ctx, ynab):
        with pytest.raises(ChangeRequestError, match="見つかりません"):
            preview_delete(ctx, "nope")

    def test_already_deleted_is_not_found(self, ctx, ynab):
        ynab.scheduled["s1"]["deleted"] = True
        with pytest.raises(ChangeRequestError, match="見つかりません"):
            preview_delete(ctx)

    def test_requires_write_enabled(self, ctx, ynab, monkeypatch):
        monkeypatch.setenv("YNAB_ALLOW_WRITE", "0")
        with pytest.raises(YnabApiError, match="書き込みは無効"):
            preview_delete(ctx)


class TestApplyDeleteScheduled:
    def test_deletes_rereads_and_logs_full_record(self, ctx, ynab, env):
        token = preview_delete(ctx)["confirmation_token"]
        result = run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))

        assert ynab.deletes == ["s1"]
        assert result["applied"] is True
        assert result["confirmed_gone"] is True
        assert result["deleted"]["payee_name"] == "解約済みサブスク"
        assert "warning" not in result
        assert "s2" in ynab.scheduled and not ynab.scheduled["s2"]["deleted"]

        record, outcome = read_log(env)
        assert record["kind"] == outcome["kind"] == "scheduled_transaction_delete"
        assert record["budget_id"] == "b1"
        assert record["applied_at"]
        assert (record["stage"], record["status"]) == ("before_send", "unconfirmed")
        assert (outcome["stage"], outcome["status"]) == ("result", "confirmed")
        logged = record["scheduled_transaction"]
        assert logged["id"] == "s1"
        for key in (
            "date_first",
            "date_next",
            "frequency",
            "amount",
            "memo",
            "account_id",
            "payee_id",
            "payee_name",
            "category_id",
            "category_name",
            "flag_color",
            "transfer_account_id",
            "subtransactions",
        ):
            assert key in logged
        assert logged["amount"] == -980_000

    def test_logs_subtransactions(self, ctx, ynab, env):
        ynab.scheduled["s1"]["subtransactions"] = [
            {
                "id": "x1",
                "amount": -500_000,
                "memo": None,
                "payee_id": None,
                "payee_name": None,
                "category_id": "food",
                "category_name": "食費",
                "transfer_account_id": None,
                "deleted": False,
            },
        ]
        token = preview_delete(ctx)["confirmation_token"]
        run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        subs = read_log(env)[0]["scheduled_transaction"]["subtransactions"]
        assert [(s["id"], s["amount"], s["category_id"]) for s in subs] == [
            ("x1", -500_000, "food")
        ]

    def test_refuses_when_changed_after_preview(self, ctx, ynab, env):
        token = preview_delete(ctx)["confirmation_token"]
        ynab.scheduled["s1"]["amount"] = -1_000_000  # 1項目だけ変わった

        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        assert ynab.deletes == []
        assert not env.exists() or read_log(env) == []

    def test_refuses_when_memo_changed_after_preview(self, ctx, ynab):
        token = preview_delete(ctx)["confirmation_token"]
        ynab.scheduled["s1"]["memo"] = "更新"
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        assert ynab.deletes == []

    def test_refuses_when_target_gone_after_preview(self, ctx, ynab):
        token = preview_delete(ctx)["confirmation_token"]
        ynab.scheduled["s1"]["deleted"] = True  # 別の場所で先に消された
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        assert ynab.deletes == []

    def test_reads_fresh_not_cache(self, ctx, ynab):
        client = ctx.request_context.lifespan_context.client
        token = preview_delete(ctx)["confirmation_token"]
        run(client.list_scheduled_transactions("b1"))  # キャッシュに今の値を入れる
        ynab.scheduled["s1"]["date_next"] = "2027-01-15"
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        assert ynab.deletes == []

    def test_delete_reports_success_but_item_remains(self, ctx, ynab, env):
        """応答は deleted: true なのに、読み直すと残っている。"""
        ynab.ignore_delete = True
        original = ynab.handler

        def lying(request):
            response = original(request)
            if request.method != "DELETE":
                return response
            body = json.loads(response.content)
            body["data"]["scheduled_transaction"]["deleted"] = True
            return httpx.Response(200, json=body)

        client = YnabClient(load_settings(), transport=httpx.MockTransport(lying))
        ctx.request_context.lifespan_context.client = client
        result = apply_delete(ctx)

        assert_unconfirmed(result, "still_present")
        assert result["response_deleted"] is True
        assert "残っている" in result["warning"]
        assert ynab.deletes == ["s1"]
        before, after = read_log(env)
        assert before["stage"] == "before_send"
        assert (after["status"], after["unconfirmed_reason"]) == ("unconfirmed", "still_present")
        assert after["response_deleted"] is True

    @pytest.mark.parametrize("failure", ["timeout", "network", "unreadable", "empty", 429, 503])
    def test_reread_failure_is_unconfirmed(self, ctx, ynab, env, failure):
        ynab.reread_failure = failure
        result = apply_delete(ctx)

        assert_unconfirmed(result, "reread_failed")
        assert result["reread_error"]
        assert ynab.deletes == ["s1"]
        after = read_log(env)[-1]
        assert (after["status"], after["unconfirmed_reason"]) == ("unconfirmed", "reread_failed")
        assert after["reread_error"] == result["reread_error"]

    @pytest.mark.parametrize(
        "scheduled",
        [
            None,
            [],
            "s1",
            {"id": "s2", "deleted": True},
            {"deleted": True},
            {"id": "s1"},
            {"id": "s1", "deleted": None},
            {"id": "s1", "deleted": "true"},
            {"id": "s1", "deleted": 1},
        ],
    )
    def test_reread_body_that_does_not_prove_deletion(self, ctx, ynab, env, scheduled):
        ynab.reread_failure = {"scheduled_transaction": scheduled}
        result = apply_delete(ctx)

        assert_unconfirmed(result, "reread_failed")
        assert ynab.deletes == ["s1"]
        assert read_log(env)[-1]["unconfirmed_reason"] == "reread_failed"

    def test_attempt_id_pairs_the_lines_of_each_attempt(self, ctx, ynab, env, monkeypatch):
        ynab.ignore_delete = True
        first = apply_delete(ctx)

        def fail_result_line(path, record):
            if record["stage"] == "result":
                raise OSError("disk full")
            append_log(path, record)

        monkeypatch.setattr("ynab_mcp.writes.append_log", fail_result_line)
        second = apply_delete(ctx)

        assert second["log_error"]
        assert first["attempt_id"] != second["attempt_id"]
        assert [(r["stage"], r["attempt_id"]) for r in read_log(env)] == [
            ("before_send", first["attempt_id"]),
            ("result", first["attempt_id"]),
            ("before_send", second["attempt_id"]),
        ]

    @pytest.mark.parametrize("where", ["delete_response", "reread_error"])
    def test_unencodable_text_from_ynab_still_returns_a_result(self, ctx, ynab, env, where):
        """対になっていないサロゲートを含む応答でも、結果を返し、記録も残す。"""
        ynab.ignore_delete = True
        original = ynab.handler

        def surrogate(request):
            is_reread = request.method == "GET" and request.url.path.endswith("/s1")
            if where == "delete_response" and request.method == "DELETE":
                original(request)
                body = rb'{"data": {"scheduled_transaction": {"deleted": "\ud800"}}}'
                return httpx.Response(200, content=body)
            if where == "reread_error" and is_reread:
                return httpx.Response(400, content=rb'{"error": {"detail": "\ud800"}}')
            return original(request)

        client = YnabClient(load_settings(), transport=httpx.MockTransport(surrogate))
        ctx.request_context.lifespan_context.client = client
        result = apply_delete(ctx)

        assert result["status"] == "unconfirmed"
        if where == "delete_response":
            assert result["response_deleted"] is None and result["response_note"]
        else:
            assert "\\ud800" in result["reread_error"]
        json.dumps(result, ensure_ascii=False).encode("utf-8")
        assert ynab.deletes == ["s1"]
        assert "log_error" not in result
        assert read_log(env)[-1]["stage"] == "result"

    @pytest.mark.parametrize(
        "response_body",
        [
            b'{"deleted": ' + b"[" * 5000 + b"]" * 5000 + b"}",
            b'{"deleted": "true"}',
            b'{"deleted": 1}',
            b"{}",
            b"null",
            b"[]",
        ],
        ids=["deep", "string", "number", "missing", "null", "list"],
    )
    def test_delete_response_that_is_not_boolean(self, ctx, ynab, env, response_body):
        ynab.ignore_delete = True
        original = ynab.handler

        def odd(request):
            response = original(request)
            if request.method != "DELETE":
                return response
            body = b'{"data": {"scheduled_transaction": ' + response_body + b"}}"
            return httpx.Response(200, content=body)

        client = YnabClient(load_settings(), transport=httpx.MockTransport(odd))
        ctx.request_context.lifespan_context.client = client
        result = apply_delete(ctx)

        assert_unconfirmed(result, "still_present")
        assert result["response_deleted"] is None
        assert result["response_note"] and result["send_error"] is None
        json.dumps(result)
        assert ynab.deletes == ["s1"]
        after = read_log(env)[-1]
        assert (after["stage"], after["response_deleted"]) == ("result", None)
        assert after["response_note"] == result["response_note"]

    def test_result_line_encoding_failure_returns_log_error(self, ctx, ynab, monkeypatch):
        def fail_result_line(path, record):
            if record["stage"] == "result":
                "\ud800".encode()

        monkeypatch.setattr("ynab_mcp.writes.append_log", fail_result_line)
        result = apply_delete(ctx)

        assert result["status"] == "confirmed"
        assert "UnicodeEncodeError" in result["log_error"]
        assert ynab.deletes == ["s1"]

    @pytest.mark.parametrize("gone_is_404", [True, False])
    def test_confirmed_by_404_or_deleted_flag(self, ctx, ynab, env, gone_is_404):
        ynab.gone_is_404 = gone_is_404
        result = apply_delete(ctx)

        assert (result["applied"], result["status"]) == (True, "confirmed")
        assert result["response_deleted"] is True
        assert result["deleted"]["id"] == "s1"
        assert "warning" not in result
        assert ynab.single_reads == 1
        after = read_log(env)[-1]
        assert (after["status"], after["unconfirmed_reason"]) == ("confirmed", None)

    @pytest.mark.parametrize("failure", ["timeout", "unreadable"])
    @pytest.mark.parametrize("removed", [True, False])
    def test_unknown_delete_outcome_is_recorded_and_not_resent(
        self, ctx, ynab, env, failure, removed
    ):
        ynab.delete_failure = failure
        ynab.ignore_delete = not removed
        result = apply_delete(ctx)

        assert ynab.deletes == ["s1"]
        assert result["send_error"]
        assert result["response_deleted"] is None
        assert result["status"] == ("confirmed" if removed else "unconfirmed")
        before, after = read_log(env)
        assert before["stage"] == "before_send"
        assert after["send_error"] == result["send_error"]

    def test_crash_after_delete_leaves_an_unconfirmed_record(self, ctx, ynab, env):
        """読み直しの前に落ちる(Exception ではない中断)。"""

        class Crash(BaseException):
            pass

        client = ctx.request_context.lifespan_context.client

        async def crash(*args):
            raise Crash

        client.get_scheduled_transaction = crash
        with pytest.raises(Crash):
            apply_delete(ctx)

        assert ynab.deletes == ["s1"]
        (record,) = read_log(env)
        assert (record["stage"], record["status"]) == ("before_send", "unconfirmed")
        assert record["scheduled_transaction"]["id"] == "s1"

    def test_nothing_is_sent_when_the_record_cannot_be_written(self, ctx, ynab, monkeypatch):
        def fail(*args):
            raise OSError("disk full")

        monkeypatch.setattr("ynab_mcp.writes.append_log", fail)
        with pytest.raises(OSError):
            apply_delete(ctx)
        assert ynab.deletes == []

    def test_token_is_single_use(self, ctx, ynab):
        token = preview_delete(ctx)["confirmation_token"]
        run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        assert ynab.deletes == ["s1"]

    def test_token_expires(self, ctx, ynab):
        now = [0.0]
        ctx.request_context.lifespan_context.pending = PendingStore(clock=lambda: now[0])
        token = preview_delete(ctx)["confirmation_token"]
        now[0] = 601.0
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        assert ynab.deletes == []

    def test_unknown_token(self, ctx, ynab):
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_delete_scheduled_transaction(ctx, confirmation_token="bogus"))

    def test_assignment_token_cannot_delete(self, ctx, ynab):
        token = preview_move(ctx)["confirmation_token"]
        with pytest.raises(ChangeRequestError, match="種類"):
            run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        assert ynab.deletes == []
        # 断られてもトークンは消費されず、正しい適用 Tool では使える
        assert run(apply_budget_changes(ctx, confirmation_token=token))["applied"] is True

    def test_delete_token_cannot_apply_budget_changes(self, ctx, ynab):
        token = preview_delete(ctx)["confirmation_token"]
        with pytest.raises(ChangeRequestError, match="種類"):
            run(apply_budget_changes(ctx, confirmation_token=token))
        assert ynab.deletes == [] and ynab.patches == []
        assert run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))["applied"]

    def test_requires_write_enabled(self, ctx, ynab, monkeypatch):
        token = preview_delete(ctx)["confirmation_token"]
        monkeypatch.setenv("YNAB_ALLOW_WRITE", "0")
        with pytest.raises(YnabApiError, match="書き込みは無効"):
            run(apply_delete_scheduled_transaction(ctx, confirmation_token=token))
        assert ynab.deletes == []

    def test_client_refuses_delete_when_write_disabled(self, ynab, env, monkeypatch):
        monkeypatch.setenv("YNAB_ALLOW_WRITE", "0")
        client = YnabClient(load_settings(), transport=httpx.MockTransport(ynab.handler))
        with pytest.raises(YnabApiError, match="書き込みは無効"):
            run(client.delete_scheduled_transaction("b1", "s1"))
        assert ynab.deletes == []
