"""取引・予定取引の修正、取引の削除、支払先の名前変更 Tool のテスト。値はすべて架空。"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from ynab_mcp import create_plans
from ynab_mcp.client import YnabApiError, YnabClient
from ynab_mcp.config import load_settings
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
from ynab_mcp.tools import list_payees
from ynab_mcp.write_tools import apply_budget_changes, apply_delete_scheduled_transaction
from ynab_mcp.writes import ChangeRequestError, PendingStore

TODAY = date(2026, 12, 4)


class FakeYnab:
    """口座・カテゴリ・支払先・取引・予定取引を持ち、PUT/DELETE/PATCH を受ける偽の YNAB。"""

    def __init__(self):
        self.accounts = [
            {"id": "a1", "name": "テスト銀行", "closed": False, "deleted": False},
            {"id": "a2", "name": "テストカード", "closed": False, "deleted": False},
        ]
        self.groups = [
            {
                "id": "g1",
                "name": "暮らし",
                "categories": [
                    {"id": "c1", "name": "食料品", "category_group_name": "暮らし"},
                    {"id": "c2", "name": "趣味", "category_group_name": "暮らし"},
                    {"id": "c3", "name": "雑費", "category_group_name": "暮らし"},
                ],
            },
            {
                "id": "g2",
                "name": "固定費",
                "categories": [{"id": "c4", "name": "趣味", "category_group_name": "固定費"}],
            },
        ]
        self.payees = [
            {"id": "p1", "name": "テスト商店", "deleted": False, "hidden": False},
            {"id": "p2", "name": "テスト書店", "deleted": False, "hidden": False},
            {"id": "p3", "name": "ダブり", "deleted": False, "hidden": False},
            {"id": "p4", "name": "ダブり", "deleted": False, "hidden": False},
            {
                "id": "p5",
                "name": "Transfer : テストカード",
                "deleted": False,
                "transfer_account_id": "a2",
            },
        ]
        self.transactions = {
            "t1": self._tx("t1"),
            "t2": self._tx("t2", transfer_account_id="a2"),
            "t3": self._tx(
                "t3", subtransactions=[{"id": "x1", "amount": -500_000, "deleted": False}]
            ),
        }
        self.scheduled = {
            "s1": {
                "id": "s1",
                "deleted": False,
                "date_first": "2026-12-25",
                "date_next": "2026-12-25",
                "frequency": "monthly",
                "amount": -980_000,
                "memo": "定期",
                "flag_color": "blue",
                "account_id": "a1",
                "account_name": "テスト銀行",
                "payee_id": "p1",
                "payee_name": "テスト商店",
                "category_id": "c1",
                "category_name": "食料品",
                "transfer_account_id": None,
                "subtransactions": [],
            }
        }
        self.requests: list[tuple[str, str, dict | None]] = []
        self.status = 200  # 書き込み系の応答ステータス
        self.mutate: dict = {}  # 書き込み後に実体へ上書きする項目(食い違いの再現)
        self.keep_on_delete = False  # DELETE が成功を返すのに消さない
        self.fail_reads_after_write = False
        self.written = False

    @staticmethod
    def _tx(tid, **over):
        base = {
            "id": tid,
            "deleted": False,
            "date": "2026-12-01",
            "amount": -1_200_000,
            "memo": "元のメモ",
            "cleared": "cleared",
            "approved": True,
            "flag_color": "red",
            "account_id": "a1",
            "account_name": "テスト銀行",
            "payee_id": "p1",
            "payee_name": "テスト商店",
            "category_id": "c1",
            "category_name": "食料品",
            "transfer_account_id": None,
            "subtransactions": [],
        }
        return {**base, **over}

    def writes(self):
        return [r for r in self.requests if r[0] in ("PUT", "DELETE", "PATCH")]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, path, body))
        if request.method == "GET":
            return self._get(path)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"detail": "boom"}})
        self.written = True
        for prefix, store, key in (
            ("/budgets/b1/transactions/", self.transactions, "transaction"),
            ("/budgets/b1/scheduled_transactions/", self.scheduled, "scheduled_transaction"),
        ):
            if path.startswith(prefix):
                return self._write_entity(request.method, store, path[len(prefix) :], key, body)
        if path.startswith("/budgets/b1/payees/") and request.method == "PATCH":
            payee = next(p for p in self.payees if p["id"] == path.rsplit("/", 1)[1])
            payee.update(body["payee"])
            payee.update(self.mutate)
            return httpx.Response(200, json={"data": {"payee": payee}})
        return httpx.Response(404, json={"error": {"detail": "nf"}})

    def _get(self, path):
        if self.fail_reads_after_write and self.written:
            return httpx.Response(500, json={"error": {"detail": "down"}})
        lists = {
            "/budgets/b1/accounts": ("accounts", self.accounts),
            "/budgets/b1/categories": ("category_groups", self.groups),
            "/budgets/b1/payees": ("payees", self.payees),
        }
        if path in lists:
            key, value = lists[path]
            return httpx.Response(200, json={"data": {key: value}})
        for prefix, store, key in (
            ("/budgets/b1/transactions/", self.transactions, "transaction"),
            ("/budgets/b1/scheduled_transactions/", self.scheduled, "scheduled_transaction"),
        ):
            if path.startswith(prefix) and path[len(prefix) :] in store:
                return httpx.Response(200, json={"data": {key: store[path[len(prefix) :]]}})
        return httpx.Response(404, json={"error": {"detail": "nf"}})

    def _write_entity(self, method, store, entity_id, key, body):
        entity = store.get(entity_id)
        if entity is None:
            return httpx.Response(404, json={"error": {"detail": "nf"}})
        if method == "DELETE":
            if not self.keep_on_delete:
                entity["deleted"] = True
                del store[entity_id]
            return httpx.Response(200, json={"data": {key: {**entity, "deleted": True}}})
        sent = dict(body[key])
        payee_id = sent.pop("payee_id", None)
        if payee_id is not None:
            entity["payee_id"] = payee_id
            entity["payee_name"] = next(p["name"] for p in self.payees if p["id"] == payee_id)
        elif "payee_name" in sent:
            entity["payee_id"], entity["payee_name"] = "pNEW", sent.pop("payee_name")
        else:
            entity["payee_id"] = entity["payee_name"] = None
        if "date" in sent and key == "scheduled_transaction":
            entity["date_next"] = entity["date_first"] = sent.pop("date")
        entity.update(sent)
        entity.update(self.mutate)
        return httpx.Response(200, json={"data": {key: entity}})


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


def pu(ctx, tid="t1", **over):
    return run(preview_update_transaction(ctx, tid, budget_id="b1", **over))


def ps(ctx, sid="s1", **over):
    return run(preview_update_scheduled_transaction(ctx, sid, budget_id="b1", **over))


def changed(preview) -> dict:
    return {c["field"]: c for c in preview["changes"]}


class TestPreviewUpdateTransaction:
    def test_before_after_per_field_and_writes_nothing(self, ctx, ynab):
        r = pu(
            ctx,
            date="2026-12-02",
            direction="income",
            amount=300,
            account="テストカード",
            category="雑費",
            payee="テスト書店",
            memo="新メモ",
            flag_color="green",
            cleared="uncleared",
            approved=False,
        )
        c = changed(r)
        assert (c["date"]["before"], c["date"]["after"]) == ("2026-12-01", "2026-12-02")
        assert (c["amount"]["before"], c["amount"]["after"]) == (-1200, 300)
        assert c["amount"]["after_direction"] == "income"
        assert (c["account"]["before"], c["account"]["after"]) == ("テスト銀行", "テストカード")
        assert c["category"]["after"] == "暮らし / 雑費"
        assert (c["payee"]["before"], c["payee"]["after"]) == ("テスト商店", "テスト書店")
        assert (c["memo"]["before"], c["memo"]["after"]) == ("元のメモ", "新メモ")
        assert (c["flag_color"]["before"], c["flag_color"]["after"]) == ("red", "green")
        assert (c["cleared"]["after"], c["approved"]["after"]) == ("uncleared", False)
        assert r["after"]["account_name"] == "テストカード"
        assert r["confirmation_token"] and r["expires_in_seconds"] == 600
        assert ynab.writes() == []

    def test_unspecified_fields_not_in_changes(self, ctx):
        assert set(changed(pu(ctx, memo="x"))) == {"memo"}

    def test_same_values_are_not_changes(self, ctx):
        with pytest.raises(ChangeRequestError, match="変更はありません"):
            pu(ctx, memo="元のメモ", category="食料品")

    def test_nothing_specified(self, ctx):
        with pytest.raises(ChangeRequestError, match="1つも"):
            pu(ctx)

    def test_clear_flag_and_conflict(self, ctx):
        c = changed(pu(ctx, clear_flag=True))
        assert (c["flag_color"]["before"], c["flag_color"]["after"]) == ("red", None)
        with pytest.raises(ChangeRequestError, match="同時"):
            pu(ctx, flag_color="blue", clear_flag=True)

    def test_amount_needs_direction(self, ctx):
        with pytest.raises(ChangeRequestError, match="両方"):
            pu(ctx, amount=500)
        with pytest.raises(ChangeRequestError, match="正の額"):
            pu(ctx, amount=-500, direction="expense")

    def test_future_date_rejected(self, ctx):
        with pytest.raises(ChangeRequestError, match="以前"):
            pu(ctx, date="2026-12-05")

    def test_transfer_and_split_rejected(self, ctx):
        with pytest.raises(ChangeRequestError, match="振替"):
            pu(ctx, tid="t2", memo="x")
        with pytest.raises(ChangeRequestError, match="分割"):
            pu(ctx, tid="t3", memo="x")

    def test_missing_transaction(self, ctx):
        with pytest.raises(ChangeRequestError, match="見つかりません"):
            pu(ctx, tid="zzz", memo="x")

    def test_ambiguous_names_return_candidates(self, ctx):
        with pytest.raises(ChangeRequestError, match="複数.*p3.*p4"):
            pu(ctx, payee="ダブり")
        with pytest.raises(ChangeRequestError, match="複数に当たります.*固定費"):
            pu(ctx, category="趣味")
        assert changed(pu(ctx, category="固定費/趣味"))["category"]["after_id"] == "c4"

    def test_unknown_payee_name_is_new_with_warning(self, ctx):
        r = pu(ctx, payee="新しい店")
        assert changed(r)["payee"]["after_id"] is None
        assert "新しい支払先" in r["warnings"][0]

    def test_transfer_payee_rejected(self, ctx):
        with pytest.raises(ChangeRequestError, match="振替"):
            pu(ctx, payee="Transfer : テストカード")

    def test_unknown_account_lists_candidates(self, ctx):
        with pytest.raises(ChangeRequestError, match="候補.*テスト銀行"):
            pu(ctx, account="無い口座")

    def test_write_disabled(self, ctx, monkeypatch):
        monkeypatch.setenv("YNAB_ALLOW_WRITE", "0")
        with pytest.raises(YnabApiError, match="YNAB_ALLOW_WRITE"):
            pu(ctx, memo="x")


class TestApplyUpdateTransaction:
    def test_applies_only_requested_and_keeps_others(self, ctx, ynab, env):
        token = pu(ctx, memo="新メモ", category="雑費")["confirmation_token"]
        result = run(apply_update_transaction(ctx, token))
        assert result["confirmed"] and result["status"] == "confirmed"
        assert result["discrepancies"] == []
        t = ynab.transactions["t1"]
        assert (t["memo"], t["category_id"]) == ("新メモ", "c3")
        # 変えない項目が保たれている
        assert (t["date"], t["amount"], t["account_id"], t["payee_id"]) == (
            "2026-12-01",
            -1_200_000,
            "a1",
            "p1",
        )
        assert (t["flag_color"], t["cleared"], t["approved"]) == ("red", "cleared", True)
        # 送ったのは全項目の PUT 1回だけ
        puts = [r for r in ynab.writes() if r[0] == "PUT"]
        assert len(puts) == 1
        sent = puts[0][2]["transaction"]
        assert sent["payee_id"] == "p1" and sent["date"] == "2026-12-01"
        assert sent["amount"] == -1_200_000

    def test_clear_flag_applied(self, ctx, ynab):
        token = pu(ctx, clear_flag=True)["confirmation_token"]
        assert run(apply_update_transaction(ctx, token))["confirmed"]
        assert ynab.transactions["t1"]["flag_color"] is None

    def test_new_payee_name_applied(self, ctx, ynab):
        token = pu(ctx, payee="新しい店")["confirmation_token"]
        assert run(apply_update_transaction(ctx, token))["confirmed"]
        assert ynab.transactions["t1"]["payee_name"] == "新しい店"

    def test_token_single_use(self, ctx):
        token = pu(ctx, memo="x")["confirmation_token"]
        run(apply_update_transaction(ctx, token))
        with pytest.raises(ChangeRequestError, match="無効"):
            run(apply_update_transaction(ctx, token))

    def test_token_expires(self, ctx, ynab):
        now = [0.0]
        store = ctx.request_context.lifespan_context.pending
        store.clock = lambda: now[0]
        token = pu(ctx, memo="x")["confirmation_token"]
        now[0] = 601
        with pytest.raises(ChangeRequestError, match="無効"):
            run(apply_update_transaction(ctx, token))
        assert ynab.writes() == []

    def test_token_kind_mixups_do_not_consume(self, ctx, ynab):
        token = pu(ctx, memo="x")["confirmation_token"]
        for wrong in (
            apply_update_scheduled_transaction,
            apply_delete_transaction,
            apply_rename_payee,
            apply_budget_changes,
            apply_delete_scheduled_transaction,
        ):
            with pytest.raises(ChangeRequestError, match="種類"):
                run(wrong(ctx, token))
        assert ynab.writes() == []
        assert run(apply_update_transaction(ctx, token))["confirmed"]
        # 逆向き: 他の preview のトークンで update は使えない
        rename = run(preview_rename_payee(ctx, "テスト書店", "改名", budget_id="b1"))
        with pytest.raises(ChangeRequestError, match="種類"):
            run(apply_update_transaction(ctx, rename["confirmation_token"]))

    def test_drift_stops_without_writing(self, ctx, ynab, env):
        token = pu(ctx, memo="新")["confirmation_token"]
        ynab.transactions["t1"]["amount"] = -9_999_000  # アプリ側で金額が変わった
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_update_transaction(ctx, token))
        assert ynab.writes() == []
        assert not env.exists() or read_log(env) == []

    def test_deleted_target_stops(self, ctx, ynab):
        token = pu(ctx, memo="新")["confirmation_token"]
        del ynab.transactions["t1"]
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_update_transaction(ctx, token))
        assert ynab.writes() == []

    def test_renamed_category_stops(self, ctx, ynab):
        token = pu(ctx, category="雑費")["confirmation_token"]
        ynab.groups[0]["categories"][2]["name"] = "改名後"
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_update_transaction(ctx, token))
        assert ynab.writes() == []

    def test_reread_mismatch_is_reported_and_logged(self, ctx, ynab, env):
        token = pu(ctx, memo="新メモ")["confirmation_token"]
        ynab.mutate = {"amount": -7_000}
        result = run(apply_update_transaction(ctx, token))
        assert result["confirmed"] is False and result["status"] == "mismatch"
        assert result["discrepancies"] == [
            {"field": "amount", "requested": -1_200_000, "actual": -7_000}
        ]
        assert "送り直さず" in result["warning"]
        log = read_log(env)[-1]
        assert log["kind"] == "transaction_update" and log["status"] == "mismatch"
        assert log["discrepancies"] and log["actual"]["amount"] == -7_000
        assert log["before"]["memo"] == "元のメモ"
        assert sum(1 for r in ynab.writes() if r[0] == "PUT") == 1  # 再送しない

    def test_unreadable_after_write_is_unconfirmed(self, ctx, ynab, env):
        token = pu(ctx, memo="新メモ")["confirmation_token"]
        ynab.fail_reads_after_write = True
        result = run(apply_update_transaction(ctx, token))
        assert result["status"] == "unconfirmed" and result["confirmed"] is False
        assert read_log(env)[-1]["status"] == "unconfirmed"
        assert read_log(env)[-1]["reread_error"]

    def test_send_failure_logged_not_retried(self, ctx, ynab, env):
        token = pu(ctx, memo="新メモ")["confirmation_token"]
        ynab.status = 400
        result = run(apply_update_transaction(ctx, token))
        assert (result["applied"], result["status"]) == (False, "send_failed")
        assert sum(1 for r in ynab.writes() if r[0] == "PUT") == 1
        assert read_log(env)[-1]["status"] == "send_failed"

    def test_log_unwritable_blocks_before_writing(self, ctx, ynab, env):
        token = pu(ctx, memo="x")["confirmation_token"]
        env.parent.mkdir(parents=True, exist_ok=True)
        env.mkdir()  # 記録先がディレクトリで追記できない
        with pytest.raises(OSError):
            run(apply_update_transaction(ctx, token))
        assert ynab.writes() == []


class TestScheduledUpdate:
    def test_preview_before_after_and_writes_nothing(self, ctx, ynab):
        r = ps(
            ctx,
            date="2027-01-25",
            frequency="yearly",
            direction="expense",
            amount=1500,
            memo="",
            clear_flag=True,
        )
        c = changed(r)
        assert (c["date"]["before"], c["date"]["after"]) == ("2026-12-25", "2027-01-25")
        assert (c["frequency"]["before"], c["frequency"]["after"]) == ("monthly", "yearly")
        assert c["amount"]["after"] == -1500
        assert (c["memo"]["before"], c["memo"]["after"]) == ("定期", None)
        assert c["flag_color"]["after"] is None
        assert ynab.writes() == []

    def test_date_rules_and_unsupported(self, ctx, ynab):
        with pytest.raises(ChangeRequestError, match="より後"):
            ps(ctx, date="2026-12-04")
        with pytest.raises(ChangeRequestError, match="5年先"):
            ps(ctx, date="2031-12-05")
        ynab.scheduled["s1"]["transfer_account_id"] = "a2"
        with pytest.raises(ChangeRequestError, match="振替"):
            ps(ctx, memo="x")
        ynab.scheduled["s1"]["transfer_account_id"] = None
        ynab.scheduled["s1"]["subtransactions"] = [{"id": "x", "amount": 1, "deleted": False}]
        with pytest.raises(ChangeRequestError, match="分割"):
            ps(ctx, memo="x")

    def test_apply_keeps_unspecified_and_confirms(self, ctx, ynab, env):
        token = ps(ctx, frequency="weekly", date="2027-01-01")["confirmation_token"]
        result = run(apply_update_scheduled_transaction(ctx, token))
        assert result["confirmed"], result
        s = ynab.scheduled["s1"]
        assert (s["frequency"], s["date_next"]) == ("weekly", "2027-01-01")
        assert (s["amount"], s["memo"], s["flag_color"], s["payee_id"], s["category_id"]) == (
            -980_000,
            "定期",
            "blue",
            "p1",
            "c1",
        )
        put = next(r for r in ynab.writes() if r[0] == "PUT")
        assert put[1].endswith("/scheduled_transactions/s1")
        assert put[2]["scheduled_transaction"]["account_id"] == "a1"
        assert read_log(env)[-1]["kind"] == "scheduled_transaction_update"

    def test_drift_and_mismatch(self, ctx, ynab, env):
        token = ps(ctx, memo="新")["confirmation_token"]
        ynab.scheduled["s1"]["frequency"] = "daily"
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_update_scheduled_transaction(ctx, token))
        assert ynab.writes() == []
        ynab.scheduled["s1"]["frequency"] = "monthly"
        token = ps(ctx, memo="新")["confirmation_token"]
        ynab.mutate = {"account_id": "a2"}
        result = run(apply_update_scheduled_transaction(ctx, token))
        assert result["status"] == "mismatch"
        assert result["discrepancies"][0]["field"] == "account_id"
        assert read_log(env)[-1]["status"] == "mismatch"


class TestDeleteTransaction:
    def test_preview_shows_all_fields_and_deletes_nothing(self, ctx, ynab):
        r = run(preview_delete_transaction(ctx, "t3", budget_id="b1"))
        t = r["transaction"]
        assert (t["date"], t["amount"], t["payee_name"], t["memo"]) == (
            "2026-12-01",
            -1200,
            "テスト商店",
            "元のメモ",
        )
        assert t["subtransactions"][0]["amount"] == -500
        assert r["irreversible"] and "分割" in r["warnings"][0]
        assert ynab.writes() == []

    def test_apply_confirms_gone_and_logs(self, ctx, ynab, env):
        token = run(preview_delete_transaction(ctx, "t1", budget_id="b1"))["confirmation_token"]
        result = run(apply_delete_transaction(ctx, token))
        assert result["confirmed"] and result["confirmed_gone"] and result["response_deleted"]
        assert "t1" not in ynab.transactions
        log = read_log(env)[-1]
        assert log["kind"] == "transaction_delete" and log["status"] == "confirmed"
        assert log["transaction"]["memo"] == "元のメモ"

    def test_not_gone_after_delete(self, ctx, ynab, env):
        token = run(preview_delete_transaction(ctx, "t1", budget_id="b1"))["confirmation_token"]
        ynab.keep_on_delete = True
        result = run(apply_delete_transaction(ctx, token))
        assert result["confirmed"] is False and result["status"] == "mismatch"
        assert result["confirmed_gone"] is False and "warning" in result
        assert read_log(env)[-1]["status"] == "mismatch"
        assert sum(1 for r in ynab.writes() if r[0] == "DELETE") == 1

    def test_unreadable_after_delete_is_unconfirmed(self, ctx, ynab, env):
        token = run(preview_delete_transaction(ctx, "t1", budget_id="b1"))["confirmation_token"]
        ynab.fail_reads_after_write = True
        result = run(apply_delete_transaction(ctx, token))
        assert result["status"] == "unconfirmed" and result["confirmed"] is False
        assert read_log(env)[-1]["status"] == "unconfirmed"

    def test_drift_stops_and_token_single_use(self, ctx, ynab):
        token = run(preview_delete_transaction(ctx, "t1", budget_id="b1"))["confirmation_token"]
        ynab.transactions["t1"]["memo"] = "変わった"
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_delete_transaction(ctx, token))
        assert ynab.writes() == []
        with pytest.raises(ChangeRequestError, match="無効"):
            run(apply_delete_transaction(ctx, token))

    def test_missing_target(self, ctx):
        with pytest.raises(ChangeRequestError, match="見つかりません"):
            run(preview_delete_transaction(ctx, "zzz", budget_id="b1"))


class TestPayees:
    def test_list_filters_by_name_and_marks_transfer(self, ctx):
        names = [p["name"] for p in run(list_payees(ctx, budget_id="b1", name="テスト"))]
        assert names == ["テスト商店", "テスト書店", "Transfer : テストカード"]
        transfer = run(list_payees(ctx, budget_id="b1", name="transfer"))[0]
        assert transfer["is_transfer"] is True

    def test_list_excludes_deleted(self, ctx, ynab):
        ynab.payees[0]["deleted"] = True
        assert "テスト商店" not in [p["name"] for p in run(list_payees(ctx, budget_id="b1"))]

    def test_rename_preview_and_apply(self, ctx, ynab, env):
        r = run(preview_rename_payee(ctx, "テスト書店", "新書店", budget_id="b1"))
        assert r["change"] == {"field": "name", "before": "テスト書店", "after": "新書店"}
        assert ynab.writes() == []
        result = run(apply_rename_payee(ctx, r["confirmation_token"]))
        assert result["confirmed"] and ynab.payees[1]["name"] == "新書店"
        assert ynab.payees[1]["hidden"] is False
        assert read_log(env)[-1] == {
            **read_log(env)[-1],
            "kind": "payee_rename",
            "before": "テスト書店",
            "status": "confirmed",
        }

    @pytest.mark.parametrize(
        "ref,new,msg",
        [
            ("ダブり", "x", "複数"),
            ("Transfer : テストカード", "x", "振替"),
            ("無い店", "x", "見つかりません"),
            ("テスト書店", "テスト商店", "既に使って"),
            ("テスト書店", "ＴＥＳＴ商店", None),
            ("テスト書店", "テスト書店", "同じ"),
            ("テスト書店", "Transfer : 偽", "予約"),
            ("テスト書店", "  ", "new_name"),
        ],
    )
    def test_rename_validation(self, ctx, ref, new, msg):
        if msg is None:
            run(preview_rename_payee(ctx, ref, new, budget_id="b1"))
            return
        with pytest.raises(ChangeRequestError, match=msg):
            run(preview_rename_payee(ctx, ref, new, budget_id="b1"))

    def test_rename_conflict_ignores_case(self, ctx, ynab):
        ynab.payees[0]["name"] = "Test Shop"
        with pytest.raises(ChangeRequestError, match="既に使って"):
            run(preview_rename_payee(ctx, "テスト書店", "test shop", budget_id="b1"))

    def test_rename_drift_when_name_taken_meanwhile(self, ctx, ynab):
        token = run(preview_rename_payee(ctx, "テスト書店", "新書店", budget_id="b1"))
        ynab.payees[0]["name"] = "新書店"
        with pytest.raises(YnabApiError, match="何も書き込まずに中止"):
            run(apply_rename_payee(ctx, token["confirmation_token"]))
        assert ynab.writes() == []

    def test_rename_mismatch_logged(self, ctx, ynab, env):
        token = run(preview_rename_payee(ctx, "テスト書店", "新書店", budget_id="b1"))
        ynab.mutate = {"name": "別名にされた"}
        result = run(apply_rename_payee(ctx, token["confirmation_token"]))
        assert result["status"] == "mismatch"
        assert result["discrepancies"][0] == {
            "field": "name",
            "requested": "新書店",
            "actual": "別名にされた",
        }
        assert read_log(env)[-1]["status"] == "mismatch"
        assert sum(1 for r in ynab.writes() if r[0] == "PATCH") == 1
