import asyncio
from types import SimpleNamespace

from ynab_mcp.server import mcp  # noqa: F401  (toolsより先にimportして循環を避ける)
from ynab_mcp.tools import get_categories, list_accounts, list_transactions


def category(cid: str, group_id: str = "g1", amount: int = 1000, **flags) -> dict:
    return {
        "id": cid,
        "name": cid,
        "category_group_id": group_id,
        "budgeted": amount,
        "activity": -amount,
        "balance": 0,
        **flags,
    }


class FakeClient:
    def __init__(self):
        self.requested_month = None

    async def get_categories(self, budget_id):
        return [
            {"id": "g1", "name": "Bills", "categories": [category("current")]},
            {"id": "g2", "name": "Fun", "categories": [category("gone", hidden=True)]},
        ]

    async def get_month(self, budget_id, month):
        self.requested_month = month
        return {
            "month": month,
            "to_be_budgeted": 5000,
            "categories": [
                category("fun", "g2"),
                category("rent"),
                category("hidden-used", hidden=True),
                category("hidden-empty", amount=0, hidden=True),
                category("deleted", deleted=True),
                category("orphan", "g9", category_group_name="Old"),
            ],
        }

    async def list_accounts(self, budget_id):
        base = {
            "type": "creditCard",
            "on_budget": True,
            "closed": False,
            "balance": -3000,
            "cleared_balance": -2000,
            "uncleared_balance": -1000,
            "deleted": False,
        }
        return [
            {**base, "id": "a1", "name": "Card"},
            {**base, "id": "a2", "name": "Closed", "closed": True},
            {**base, "id": "a3", "name": "Removed", "deleted": True},
        ]

    async def list_transactions(self, budget_id, since_date=None, transaction_type=None):
        return [{"id": "t1", "date": "2026-08-01", "amount": -1000, "account_name": "Card"}]


def call(tool, client=None, **kwargs):
    lifespan_context = SimpleNamespace(client=client or FakeClient())
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=lifespan_context))
    return asyncio.run(tool(ctx, budget_id="b1", **kwargs))


class TestGetCategories:
    def test_without_month_keeps_the_list_shape(self):
        result = call(get_categories)
        assert [g["name"] for g in result] == ["Bills"]
        assert result[0]["categories"] == [
            {
                "id": "current",
                "name": "current",
                "budgeted_milliunits": 1000,
                "budgeted": 1.0,
                "activity_milliunits": -1000,
                "activity": -1.0,
                "balance_milliunits": 0,
                "balance": 0.0,
            }
        ]

    def test_month_is_normalized_and_returns_ready_to_assign(self):
        client = FakeClient()
        result = call(get_categories, client, month="2026-08")
        assert client.requested_month == "2026-08-01"
        assert result["month"] == "2026-08-01"
        assert result["to_be_budgeted_milliunits"] == 5000
        assert result["to_be_budgeted"] == 5.0

    def test_month_regroups_flat_categories_in_group_order(self):
        groups = call(get_categories, month="2026-08")["category_groups"]
        assert [(g["name"], [c["id"] for c in g["categories"]]) for g in groups] == [
            ("Bills", ["rent", "hidden-used"]),
            ("Fun", ["fun"]),
            ("Old", ["orphan"]),
        ]
        assert [c["hidden"] for c in groups[0]["categories"]] == [False, True]


class TestListAccounts:
    def test_excludes_deleted_and_returns_both_units(self):
        result = call(list_accounts)
        assert [a["id"] for a in result] == ["a1", "a2"]
        assert result[0]["type"] == "creditCard"
        assert result[0]["balance_milliunits"] == -3000
        assert result[0]["balance"] == -3.0
        assert result[0]["cleared_balance"] == -2.0
        assert result[0]["uncleared_balance"] == -1.0


class TestListTransactions:
    def test_includes_account_name(self):
        assert call(list_transactions)[0]["account_name"] == "Card"
