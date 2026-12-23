"""取引・予定取引の作成 Tool(確認つき2段階)のテスト。値はすべて架空。"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from ynab_mcp import create_plans
from ynab_mcp.client import YnabApiError, YnabClient
from ynab_mcp.config import load_settings
from ynab_mcp.create_tools import (
    apply_create_scheduled_transaction,
    apply_create_transaction,
    preview_create_scheduled_transaction,
    preview_create_transaction,
)
from ynab_mcp.server import mcp  # noqa: F401  (循環importを避ける)
from ynab_mcp.write_tools import apply_budget_changes
from ynab_mcp.writes import ChangeRequestError, PendingStore

TODAY = date(2026, 12, 4)


class FakeYnab:
    """口座・カテゴリを持ち、POST で取引・予定取引を作る偽の YNAB。"""

    def __init__(self):
        self.accounts = [
            {"id": "a1", "name": "テスト銀行", "closed": False, "deleted": False},
            {"id": "a2", "name": "テストカード", "closed": False, "deleted": False},
            {"id": "a3", "name": "ダブり", "closed": False, "deleted": False},
            {"id": "a4", "name": "ダブり", "closed": False, "deleted": False},
            {"id": "a5", "name": "旧口座", "closed": True, "deleted": False},
        ]
        self.groups = [
            {
                "id": "g1",
                "name": "暮らし",
                "categories": [
                    self._cat("c1", "食料品", "暮らし"),
                    self._cat("c2", "趣味", "暮らし"),
                ],
            },
            {"id": "g2", "name": "固定費", "categories": [self._cat("c3", "趣味", "固定費")]},
        ]
        self.transactions: dict[str, dict] = {}
        self.scheduled: dict[str, dict] = {}
        self.posts: list[tuple[str, dict]] = []
        self.mutate: dict = {}  # 作成後に実体へ上書きする項目(食い違いの再現)
        self.post_status = 200
        self.fail_get = False
        self.omit_id = False

    @staticmethod
    def _cat(cid, name, group):
        return {
            "id": cid,
            "name": name,
            "category_group_name": group,
            "hidden": False,
            "deleted": False,
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        if request.method == "GET" and path == "/budgets/b1/accounts":
            return httpx.Response(200, json={"data": {"accounts": self.accounts}})
        if request.method == "GET" and path == "/budgets/b1/categories":
            return httpx.Response(200, json={"data": {"category_groups": self.groups}})
        if request.method == "POST":
            return self._post(path, json.loads(request.content))
        if request.method == "GET" and not self.fail_get:
            for prefix, store, key in (
                ("/budgets/b1/transactions/", self.transactions, "transaction"),
                ("/budgets/b1/scheduled_transactions/", self.scheduled, "scheduled_transaction"),
            ):
                if path.startswith(prefix) and path[len(prefix) :] in store:
                    return httpx.Response(200, json={"data": {key: store[path[len(prefix) :]]}})
        return httpx.Response(404, json={"error": {"detail": "not found"}})

    def _post(self, path, body):
        self.posts.append((path, body))
        if self.post_status != 200:
            return httpx.Response(self.post_status, json={"error": {"detail": "boom"}})
        if path == "/budgets/b1/transactions":
            data, store, key, prefix = body["transaction"], self.transactions, "transaction", "t"
        elif path == "/budgets/b1/scheduled_transactions":
            data = body["scheduled_transaction"]
            store, key, prefix = self.scheduled, "scheduled_transaction", "s"
        else:
            return httpx.Response(404, json={"error": {"detail": "not found"}})
        new_id = f"{prefix}{len(store) + 1}"
        # 本物と同じく、送らなかった欄も null で返す
        empty = {"category_id": None, "memo": None, "flag_color": None}
        entity = {"id": new_id, "deleted": False, "transfer_account_id": None, **empty, **data}
        if key == "scheduled_transaction":
            entity.update(date_first=data["date"], date_next=data["date"])
        entity.update(self.mutate)
        store[new_id] = entity
        out = {key: {"id": None if self.omit_id else new_id}}
        if key == "transaction":
            out["transaction_ids"] = [] if self.omit_id else [new_id]
        return httpx.Response(200, json={"data": out})


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("YNAB_API_TOKEN", "test-token")
    monkeypatch.setenv("YNAB_ALLOW_WRITE", "1")
    monkeypatch.setenv("YNAB_MCP_WRITE_LOG", str(tmp_path / "log" / "changes.jsonl"))
    monkeypatch.delenv("YNAB_DEFAULT_BUDGET_ID", raising=False)
    monkeypatch.setattr(create_plans, "today", lambda: TODAY)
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


def read_log(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def tx_args(**over):
    args = dict(
        account="テスト銀行",
        date="2026-12-01",
        direction="expense",
        amount=1200,
        payee_name="テスト商店",
        category="食料品",
        budget_id="b1",
    )
    return {**args, **over}


def sched_args(**over):
    args = dict(
        account="テスト銀行",
        date="2026-12-25",
        frequency="monthly",
        direction="expense",
        amount=980,
        payee_name="テスト配信",
        category="食料品",
        memo="テスト用",
        flag_color="blue",
        budget_id="b1",
    )
    return {**args, **over}


def preview_tx(ctx, **over):
    return run(preview_create_transaction(ctx, **tx_args(**over)))


def preview_sched(ctx, **over):
    return run(preview_create_scheduled_transaction(ctx, **sched_args(**over)))


class TestPreviewTransaction:
    def test_resolves_names_and_writes_nothing(self, ctx, ynab):
        result = preview_tx(ctx, memo="メモ")
        view = result["to_create"]
        assert view["account_name"] == "テスト銀行"
        assert (view["category_name"], view["category_group_name"]) == ("食料品", "暮らし")
        assert view["payee_name"] == "テスト商店"
        assert view["date"] == "2026-12-01"
        assert view["amount"] == -1200 and view["amount_milliunits"] == -1_200_000
        assert view["direction"] == "expense"
        assert (view["cleared"], view["approved"]) == ("uncleared", True)
        assert result["confirmation_token"] and result["expires_in_seconds"] == 600
        assert ynab.posts == []

    def test_expense_negative_income_positive(self, ctx):
        assert preview_tx(ctx)["to_create"]["amount_milliunits"] == -1_200_000
        income = preview_tx(ctx, direction="income")["to_create"]
        assert income["amount_milliunits"] == 1_200_000

    @pytest.mark.parametrize("amount", [-500, 0, float("nan"), float("inf"), True, "100"])
    def test_rejects_non_positive_or_invalid_amount(self, ctx, amount):
        with pytest.raises(ChangeRequestError, match="amount"):
            preview_tx(ctx, amount=amount)

    def test_direction_is_required_value(self, ctx):
        with pytest.raises(ChangeRequestError, match="direction"):
            preview_tx(ctx, direction="spend")

    def test_ids_work_too(self, ctx):
        view = preview_tx(ctx, account="a2", category="c3")["to_create"]
        assert (view["account_name"], view["category_group_name"]) == ("テストカード", "固定費")

    def test_ambiguous_account_name_lists_candidates(self, ctx):
        with pytest.raises(ChangeRequestError, match="複数に当たります") as e:
            preview_tx(ctx, account="ダブり")
        assert "a3" in str(e.value) and "a4" in str(e.value)

    def test_ambiguous_category_name_lists_candidates_and_group_slash_resolves(self, ctx):
        with pytest.raises(ChangeRequestError, match="複数に当たります") as e:
            preview_tx(ctx, category="趣味")
        assert "c2" in str(e.value) and "c3" in str(e.value)
        view = preview_tx(ctx, category="固定費/趣味")["to_create"]
        assert view["category_id"] == "c3"

    def test_unknown_account_and_closed_account(self, ctx):
        with pytest.raises(ChangeRequestError, match="見つかりません"):
            preview_tx(ctx, account="存在しない")
        with pytest.raises(ChangeRequestError, match="閉じられて"):
            preview_tx(ctx, account="旧口座")

    def test_unknown_category(self, ctx):
        with pytest.raises(ChangeRequestError, match="カテゴリが見つかりません"):
            preview_tx(ctx, category="存在しない")

    def test_no_category_warns(self, ctx):
        result = preview_tx(ctx, category=None)
        assert result["to_create"]["category_id"] is None
        assert any("未分類" in w for w in result["warnings"])

    def test_future_date_points_to_scheduled(self, ctx):
        with pytest.raises(ChangeRequestError, match="予定取引"):
            preview_tx(ctx, date="2026-12-05")

    def test_today_is_allowed(self, ctx):
        assert preview_tx(ctx, date="2026-12-04")["to_create"]["date"] == "2026-12-04"

    @pytest.mark.parametrize("value", ["2026/12/01", "2026-13-01", "12-01", "", None])
    def test_bad_date_format(self, ctx, value):
        with pytest.raises(ChangeRequestError, match="date"):
            preview_tx(ctx, date=value)

    def test_transfer_and_split_are_out_of_scope(self, ctx):
        with pytest.raises(ChangeRequestError, match="振替"):
            preview_tx(ctx, transfer_account="テストカード")
        with pytest.raises(ChangeRequestError, match="分割"):
            preview_tx(ctx, subtransactions=[{"amount": 1}])
        with pytest.raises(ChangeRequestError, match="振替"):
            preview_tx(ctx, payee_name="Transfer : テストカード")

    def test_bad_cleared_and_flag(self, ctx):
        with pytest.raises(ChangeRequestError, match="cleared"):
            preview_tx(ctx, cleared="reconciled")
        with pytest.raises(ChangeRequestError, match="flag_color"):
            preview_tx(ctx, flag_color="pink")

    def test_requires_write_enabled(self, ctx, monkeypatch):
        monkeypatch.setenv("YNAB_ALLOW_WRITE", "0")
        with pytest.raises(YnabApiError, match="書き込みは無効"):
            preview_tx(ctx)


class TestPreviewScheduled:
    def test_shows_resolved_content_without_writing(self, ctx, ynab):
        result = preview_sched(ctx)
        view = result["to_create"]
        assert view["frequency"] == "monthly" and view["date"] == "2026-12-25"
        assert view["amount_milliunits"] == -980_000
        assert (view["memo"], view["flag_color"]) == ("テスト用", "blue")
        assert ynab.posts == []

    def test_date_must_be_after_today(self, ctx):
        with pytest.raises(ChangeRequestError, match="普通の取引"):
            preview_sched(ctx, date="2026-12-04")
        with pytest.raises(ChangeRequestError, match="普通の取引"):
            preview_sched(ctx, date="2026-01-01")

    def test_date_limit_is_five_years(self, ctx):
        assert preview_sched(ctx, date="2031-12-04")["to_create"]["date"] == "2031-12-04"
        with pytest.raises(ChangeRequestError, match="5年先"):
            preview_sched(ctx, date="2031-12-05")

    @pytest.mark.parametrize("frequency", create_plans.SCHEDULED_FREQUENCIES)
    def test_every_api_frequency_accepted(self, ctx, frequency):
        assert preview_sched(ctx, frequency=frequency)["to_create"]["frequency"] == frequency

    @pytest.mark.parametrize("frequency", ["weekly ", "Monthly", "yearlyy", "", None])
    def test_unknown_frequency_rejected(self, ctx, frequency):
        with pytest.raises(ChangeRequestError, match="frequency"):
            preview_sched(ctx, frequency=frequency)

    def test_transfer_and_split_are_out_of_scope(self, ctx):
        with pytest.raises(ChangeRequestError, match="振替"):
            preview_sched(ctx, transfer_account="テストカード")
        with pytest.raises(ChangeRequestError, match="分割"):
            preview_sched(ctx, subtransactions=[{"amount": 1}])

    def test_leap_day_plus_five_years(self):
        assert create_plans.add_years(date(2028, 2, 29), 5) == date(2033, 2, 28)


class TestApplyTransaction:
    def test_creates_rereads_confirms_and_logs(self, ctx, ynab, env):
        token = preview_tx(ctx, memo="メモ", flag_color="red")["confirmation_token"]
        result = run(apply_create_transaction(ctx, confirmation_token=token))

        ((path, body),) = ynab.posts
        assert path == "/budgets/b1/transactions"
        assert body["transaction"] == {
            "account_id": "a1",
            "date": "2026-12-01",
            "amount": -1_200_000,
            "payee_name": "テスト商店",
            "cleared": "uncleared",
            "approved": True,
            "category_id": "c1",
            "memo": "メモ",
            "flag_color": "red",
        }
        assert "import_id" not in body["transaction"]
        assert result["applied"] is True and result["confirmed"] is True
        assert result["status"] == "confirmed" and result["discrepancies"] == []
        assert result["created_id"] == "t1" and "warning" not in result

        before, record = read_log(env)
        assert before["stage"] == "before_send"
        assert record["kind"] == "transaction_create"
        assert record["status"] == "confirmed" and record["created_id"] == "t1"
        assert record["requested"]["amount"] == -1_200_000
        assert record["actual"]["id"] == "t1" and record["applied_at"]

    def test_mismatch_after_reread_is_reported_and_logged(self, ctx, ynab, env):
        token = preview_tx(ctx)["confirmation_token"]
        ynab.mutate = {"amount": 1_200_000, "category_id": None}
        result = run(apply_create_transaction(ctx, confirmation_token=token))

        assert result["applied"] is False and result["confirmed"] is False
        assert result["status"] == "mismatch"
        fields = {d["field"]: d for d in result["discrepancies"]}
        assert fields["amount"] == {
            "field": "amount",
            "requested": -1_200_000,
            "actual": 1_200_000,
        }
        assert "category_id" in fields
        assert "自動で再送しない" in result["warning"]
        before, record = read_log(env)
        assert before["stage"] == "before_send"
        assert record["status"] == "mismatch"
        assert {d["field"] for d in record["discrepancies"]} == {"amount", "category_id"}
        assert len(ynab.posts) == 1  # 自動で再送していない

    def test_reread_failure_is_unconfirmed_not_plain_success(self, ctx, ynab, env):
        token = preview_tx(ctx)["confirmation_token"]
        ynab.fail_get = True
        result = run(apply_create_transaction(ctx, confirmation_token=token))
        assert result["confirmed"] is False and result["status"] == "unconfirmed"
        assert result["created_id"] == "t1"
        assert "読み直しに失敗" in result["warning"]
        before, record = read_log(env)
        assert before["stage"] == "before_send"
        assert record["status"] == "unconfirmed" and record["reread_error"]
        assert len(ynab.posts) == 1

    def test_response_without_id_is_unconfirmed(self, ctx, ynab, env):
        token = preview_tx(ctx)["confirmation_token"]
        ynab.omit_id = True
        result = run(apply_create_transaction(ctx, confirmation_token=token))
        assert result["confirmed"] is False and result["status"] == "unconfirmed"
        assert result["created_id"] is None
        assert read_log(env)[-1]["status"] == "unconfirmed"

    @pytest.mark.parametrize("code,status", [(400, "send_failed"), (500, "unconfirmed")])
    def test_send_failure_is_returned_logged_and_not_retried(self, ctx, ynab, env, code, status):
        token = preview_tx(ctx)["confirmation_token"]
        ynab.post_status = code
        result = run(apply_create_transaction(ctx, confirmation_token=token))
        assert (result["applied"], result["status"]) == (False, status)
        assert len(ynab.posts) == 1
        assert read_log(env)[-1]["status"] == status
        # トークンは消費済み: そのまま再送はできない
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_create_transaction(ctx, confirmation_token=token))
        assert len(ynab.posts) == 1

    def test_token_is_single_use(self, ctx, ynab):
        token = preview_tx(ctx)["confirmation_token"]
        run(apply_create_transaction(ctx, confirmation_token=token))
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_create_transaction(ctx, confirmation_token=token))
        assert len(ynab.posts) == 1

    def test_token_expires(self, ctx, ynab):
        now = [0.0]
        ctx.request_context.lifespan_context.pending = PendingStore(clock=lambda: now[0])
        token = preview_tx(ctx)["confirmation_token"]
        now[0] = 601.0
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_create_transaction(ctx, confirmation_token=token))
        assert ynab.posts == []

    def test_each_token_creates_what_its_preview_showed(self, ctx, ynab):
        first = preview_tx(ctx, amount=100, payee_name="一つ目")["confirmation_token"]
        second = preview_tx(ctx, amount=200, payee_name="二つ目")["confirmation_token"]
        run(apply_create_transaction(ctx, confirmation_token=second))
        ((_, body),) = ynab.posts
        assert body["transaction"]["payee_name"] == "二つ目"
        assert body["transaction"]["amount"] == -200_000
        run(apply_create_transaction(ctx, confirmation_token=first))
        assert ynab.posts[1][1]["transaction"]["payee_name"] == "一つ目"

    def test_kind_scoped_tokens(self, ctx, ynab):
        tx_token = preview_tx(ctx)["confirmation_token"]
        sched_token = preview_sched(ctx)["confirmation_token"]
        with pytest.raises(ChangeRequestError, match="種類"):
            run(apply_create_scheduled_transaction(ctx, confirmation_token=tx_token))
        with pytest.raises(ChangeRequestError, match="種類"):
            run(apply_create_transaction(ctx, confirmation_token=sched_token))
        with pytest.raises(ChangeRequestError, match="種類"):
            run(apply_budget_changes(ctx, confirmation_token=tx_token))
        assert ynab.posts == []
        # 断られてもトークンは消費されない
        assert run(apply_create_transaction(ctx, confirmation_token=tx_token))["confirmed"]

    def test_refuses_when_account_closed_after_preview(self, ctx, ynab):
        token = preview_tx(ctx)["confirmation_token"]
        ynab.accounts[0]["closed"] = True
        with pytest.raises(YnabApiError, match="書き込まずに中止"):
            run(apply_create_transaction(ctx, confirmation_token=token))
        assert ynab.posts == []

    def test_refuses_when_category_deleted_after_preview(self, ctx, ynab):
        token = preview_tx(ctx)["confirmation_token"]
        ynab.groups[0]["categories"][0]["deleted"] = True
        with pytest.raises(YnabApiError, match="書き込まずに中止"):
            run(apply_create_transaction(ctx, confirmation_token=token))
        assert ynab.posts == []

    def test_requires_write_enabled(self, ctx, ynab, monkeypatch):
        token = preview_tx(ctx)["confirmation_token"]
        monkeypatch.setenv("YNAB_ALLOW_WRITE", "0")
        with pytest.raises(YnabApiError, match="書き込みは無効"):
            run(apply_create_transaction(ctx, confirmation_token=token))
        assert ynab.posts == []

    def test_client_refuses_post_when_write_disabled(self, ynab, env, monkeypatch):
        monkeypatch.setenv("YNAB_ALLOW_WRITE", "0")
        client = YnabClient(load_settings(), transport=httpx.MockTransport(ynab.handler))
        with pytest.raises(YnabApiError, match="書き込みは無効"):
            run(client.create_transaction("b1", {"account_id": "a1"}))
        with pytest.raises(YnabApiError, match="書き込みは無効"):
            run(client.create_scheduled_transaction("b1", {"account_id": "a1"}))
        assert ynab.posts == []

    def test_log_failure_is_reported_not_hidden(self, ctx, ynab, env, monkeypatch):
        token = preview_tx(ctx)["confirmation_token"]

        def boom(path, record):
            if record["stage"] == "result":
                raise OSError("disk full")

        monkeypatch.setattr("ynab_mcp.writes.append_log", boom)
        result = run(apply_create_transaction(ctx, confirmation_token=token))
        assert result["confirmed"] is True and "disk full" in result["log_error"]


class TestApplyScheduled:
    def test_creates_rereads_confirms_and_logs(self, ctx, ynab, env):
        token = preview_sched(ctx)["confirmation_token"]
        result = run(apply_create_scheduled_transaction(ctx, confirmation_token=token))

        ((path, body),) = ynab.posts
        assert path == "/budgets/b1/scheduled_transactions"
        assert body["scheduled_transaction"] == {
            "account_id": "a1",
            "date": "2026-12-25",
            "amount": -980_000,
            "payee_name": "テスト配信",
            "frequency": "monthly",
            "category_id": "c1",
            "memo": "テスト用",
            "flag_color": "blue",
        }
        assert result["confirmed"] is True and result["created_id"] == "s1"
        before, record = read_log(env)
        assert before["stage"] == "before_send"
        assert record["kind"] == "scheduled_transaction_create"
        assert record["status"] == "confirmed" and record["requested"]["frequency"] == "monthly"

    def test_mismatch_on_frequency_and_date(self, ctx, ynab, env):
        token = preview_sched(ctx)["confirmation_token"]
        ynab.mutate = {"frequency": "yearly", "date_first": "2027-01-01"}
        result = run(apply_create_scheduled_transaction(ctx, confirmation_token=token))
        assert result["confirmed"] is False and result["status"] == "mismatch"
        assert {d["field"] for d in result["discrepancies"]} == {"frequency", "date"}
        assert read_log(env)[-1]["status"] == "mismatch"

    def test_income_is_sent_positive(self, ctx, ynab):
        token = preview_sched(ctx, direction="income")["confirmation_token"]
        run(apply_create_scheduled_transaction(ctx, confirmation_token=token))
        assert ynab.posts[0][1]["scheduled_transaction"]["amount"] == 980_000

    def test_token_single_use_and_expiry(self, ctx, ynab):
        now = [0.0]
        ctx.request_context.lifespan_context.pending = PendingStore(clock=lambda: now[0])
        token = preview_sched(ctx)["confirmation_token"]
        run(apply_create_scheduled_transaction(ctx, confirmation_token=token))
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_create_scheduled_transaction(ctx, confirmation_token=token))
        expired = preview_sched(ctx)["confirmation_token"]
        now[0] = 601.0
        with pytest.raises(ChangeRequestError, match="確認トークンが無効"):
            run(apply_create_scheduled_transaction(ctx, confirmation_token=expired))
        assert len(ynab.posts) == 1
