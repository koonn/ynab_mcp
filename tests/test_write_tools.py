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
from ynab_mcp.write_tools import apply_budget_changes, preview_assignments, preview_targets
from ynab_mcp.writes import ChangeRequestError, PendingStore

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

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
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

        log = read_log(env)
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
        with pytest.raises(YnabApiError, match=r"途中で失敗.*invalid budgeted.*食費"):
            run(apply_budget_changes(ctx, confirmation_token=token))
        assert [r["category_id"] for r in read_log(env)] == ["food"]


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
        [record] = read_log(env)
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
