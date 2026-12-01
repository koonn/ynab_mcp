"""writes.py(計画づくり・照合・トークン保管庫)の純粋なテスト。"""

import pytest

from ynab_mcp.writes import (
    ChangeRequestError,
    PendingPlan,
    PendingStore,
    find_drift,
    plan_assignments,
    target_body,
)


def month_detail(**budgeted):
    return {
        "to_be_budgeted": 10_000,
        "categories": [
            {"id": cid, "name": cid, "budgeted": amount, "deleted": False}
            for cid, amount in budgeted.items()
        ]
        + [{"id": "gone", "name": "gone", "budgeted": 0, "deleted": True}],
    }


class TestPlanAssignments:
    def test_currency_amounts_become_milliunits(self):
        plan = plan_assignments(month_detail(a=1000), [{"category_id": "a", "budgeted": 2.5}])
        assert plan["items"][0]["after"] == 2500
        assert plan["ready_to_assign_after"] == 8500

    def test_delta_is_relative_to_current(self):
        plan = plan_assignments(
            month_detail(a=1000), [{"category_id": "a", "delta_milliunits": -300}]
        )
        assert plan["items"][0]["after"] == 700
        assert plan["ready_to_assign_after"] == 10_300

    @pytest.mark.parametrize(
        "request_",
        [
            {"category_id": "a"},
            {"category_id": "a", "budgeted": 1, "delta": 1},
            {"category_id": "a", "budgeted_milliunits": 1.5},
        ],
    )
    def test_requires_exactly_one_amount(self, request_):
        with pytest.raises(ChangeRequestError):
            plan_assignments(month_detail(a=1000), [request_])

    @pytest.mark.parametrize("cid", ["missing", "gone"])
    def test_unknown_or_deleted_category_is_rejected(self, cid):
        with pytest.raises(ChangeRequestError, match="見つかりません"):
            plan_assignments(month_detail(a=1000), [{"category_id": cid, "budgeted": 1}])

    def test_duplicate_category_is_rejected(self):
        with pytest.raises(ChangeRequestError, match="2回"):
            plan_assignments(
                month_detail(a=1000),
                [{"category_id": "a", "budgeted": 1}, {"category_id": "a", "delta": 1}],
            )

    def test_empty_request_is_rejected(self):
        with pytest.raises(ChangeRequestError):
            plan_assignments(month_detail(a=1000), [])


class TestTargetBody:
    def test_passes_only_given_fields(self):
        body = target_body(
            {"category_id": "a", "goal_target": 1000, "goal_needs_whole_amount": False}
        )
        assert body == {"goal_target": 1_000_000, "goal_needs_whole_amount": False}

    @pytest.mark.parametrize(
        "request_, message",
        [
            ({"category_id": "a"}, "変更する目標項目"),
            ({"category_id": "a", "goal_target": -1}, "0以上"),
            ({"category_id": "a", "goal_frequency": "monthly"}, "goal_target も必要"),
            ({"category_id": "a", "goal_target": 1, "goal_frequency": "yearly"}, "必要"),
            (
                {
                    "category_id": "a",
                    "goal_target": 1,
                    "goal_frequency": "weekly",
                    "goal_target_date": "2027-01-01",
                },
                "指定できません",
            ),
            ({"category_id": "a", "clear_target": True, "goal_target": 1}, "同時に"),
        ],
    )
    def test_rejects_invalid_combinations(self, request_, message):
        with pytest.raises(ChangeRequestError, match=message):
            target_body(request_)


def test_find_drift_lists_changed_items_only():
    expected = {"ready_to_assign": 1, "budgeted:a": 2}
    assert find_drift(expected, {"ready_to_assign": 1, "budgeted:a": 2}) == []
    assert find_drift(expected, {"ready_to_assign": 5, "budgeted:a": 2}) == [
        {"item": "ready_to_assign", "at_preview": 1, "now": 5}
    ]


class TestPendingStore:
    def test_token_expires(self):
        now = [0.0]
        store = PendingStore(ttl_seconds=600, clock=lambda: now[0])
        token = store.issue(PendingPlan("assignments", "b1", "2026-12-01", {}))
        now[0] = 601
        with pytest.raises(ChangeRequestError, match="無効"):
            store.take(token)

    def test_token_is_taken_once(self):
        store = PendingStore()
        token = store.issue(PendingPlan("targets", "b1", None, {}))
        assert store.take(token).kind == "targets"
        with pytest.raises(ChangeRequestError):
            store.take(token)
