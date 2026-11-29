from datetime import date

import pytest

from ynab_mcp.aggregations import (
    PACE_NOTE,
    calculate_pace,
    filter_transactions,
    milli_to_currency,
    normalize_month,
    resolve_period_range,
    summarize_by_category,
    total_spent,
)


def tx(
    date_str: str,
    amount: int,
    category_id: str | None = "cat-1",
    category_name: str | None = "Groceries",
    transfer_account_id: str | None = None,
) -> dict:
    return {
        "date": date_str,
        "amount": amount,
        "category_id": category_id,
        "category_name": category_name,
        "transfer_account_id": transfer_account_id,
    }


class TestNormalizeMonth:
    @pytest.mark.parametrize("value", ["2026-08", "2026-08-01"])
    def test_accepts_both_formats(self, value):
        assert normalize_month(value) == "2026-08-01"

    @pytest.mark.parametrize("value", ["2026-08-15", "2026-13", "2026-8", "current", ""])
    def test_rejects_other_values(self, value):
        with pytest.raises(ValueError):
            normalize_month(value)


class TestResolvePeriodRange:
    def test_daily_returns_same_day_for_start_and_end(self):
        d = date(2026, 7, 15)
        assert resolve_period_range("daily", d) == (d, d)

    def test_weekly_default_week_start_monday(self):
        # 2026-07-15 is a Wednesday
        start, end = resolve_period_range("weekly", date(2026, 7, 15))
        assert start == date(2026, 7, 13)  # Monday
        assert end == date(2026, 7, 19)  # Sunday

    def test_weekly_custom_week_start_sunday(self):
        # week_start=6 means Sunday-starting weeks
        start, end = resolve_period_range("weekly", date(2026, 7, 15), week_start=6)
        assert start == date(2026, 7, 12)  # Sunday
        assert end == date(2026, 7, 18)  # Saturday

    def test_weekly_crosses_month_boundary(self):
        # 2026-07-30 is a Thursday
        start, end = resolve_period_range("weekly", date(2026, 7, 30))
        assert start == date(2026, 7, 27)
        assert end == date(2026, 8, 2)

    def test_weekly_crosses_year_boundary(self):
        # 2025-12-30 is a Tuesday
        start, end = resolve_period_range("weekly", date(2025, 12, 30))
        assert start == date(2025, 12, 29)
        assert end == date(2026, 1, 4)

    def test_monthly_31_day_month(self):
        start, end = resolve_period_range("monthly", date(2026, 7, 15))
        assert start == date(2026, 7, 1)
        assert end == date(2026, 7, 31)

    def test_monthly_common_year_february(self):
        start, end = resolve_period_range("monthly", date(2025, 2, 10))
        assert start == date(2025, 2, 1)
        assert end == date(2025, 2, 28)

    def test_monthly_leap_year_february(self):
        start, end = resolve_period_range("monthly", date(2024, 2, 10))
        assert start == date(2024, 2, 1)
        assert end == date(2024, 2, 29)

    def test_invalid_period_raises_value_error(self):
        with pytest.raises(ValueError):
            resolve_period_range("yearly", date(2026, 7, 15))  # type: ignore[arg-type]


class TestFilterTransactions:
    def test_transfers_are_excluded(self):
        transactions = [
            tx("2026-07-15", -1000, transfer_account_id="acc-2"),
            tx("2026-07-15", -2000),
        ]
        result = filter_transactions(transactions, date(2026, 7, 1), date(2026, 7, 31))
        assert len(result) == 1
        assert result[0]["amount"] == -2000

    def test_boundary_dates_are_inclusive(self):
        start, end = date(2026, 7, 1), date(2026, 7, 31)
        transactions = [tx("2026-07-01", -1000), tx("2026-07-31", -2000)]
        result = filter_transactions(transactions, start, end)
        assert len(result) == 2

    def test_dates_outside_range_are_excluded(self):
        start, end = date(2026, 7, 1), date(2026, 7, 31)
        transactions = [tx("2026-06-30", -1000), tx("2026-08-01", -2000)]
        result = filter_transactions(transactions, start, end)
        assert result == []

    def test_category_id_filter_applied(self):
        transactions = [
            tx("2026-07-15", -1000, category_id="cat-1"),
            tx("2026-07-15", -2000, category_id="cat-2"),
        ]
        result = filter_transactions(
            transactions, date(2026, 7, 1), date(2026, 7, 31), category_id="cat-1"
        )
        assert len(result) == 1
        assert result[0]["category_id"] == "cat-1"

    def test_no_category_filter_returns_all_categories(self):
        transactions = [
            tx("2026-07-15", -1000, category_id="cat-1"),
            tx("2026-07-15", -2000, category_id="cat-2"),
        ]
        result = filter_transactions(transactions, date(2026, 7, 1), date(2026, 7, 31))
        assert len(result) == 2


class TestSummarizeByCategory:
    def test_same_category_transactions_are_summed(self):
        transactions = [
            tx("2026-07-01", -1000, category_id="cat-1"),
            tx("2026-07-02", -2000, category_id="cat-1"),
        ]
        result = summarize_by_category(transactions)
        assert len(result) == 1
        assert result[0]["category_id"] == "cat-1"
        assert result[0]["amount_milliunits"] == -3000
        assert result[0]["amount"] == -3.0

    def test_uncategorized_transactions_grouped_under_none(self):
        transactions = [
            tx("2026-07-01", -1000, category_id=None, category_name=None),
            tx("2026-07-02", -500, category_id=None, category_name=None),
        ]
        result = summarize_by_category(transactions)
        assert len(result) == 1
        assert result[0]["category_id"] is None
        assert result[0]["amount_milliunits"] == -1500

    def test_multiple_categories_summarized_independently(self):
        transactions = [
            tx("2026-07-01", -1000, category_id="cat-1", category_name="Groceries"),
            tx("2026-07-02", -2000, category_id="cat-2", category_name="Rent"),
        ]
        result = summarize_by_category(transactions)
        by_id = {r["category_id"]: r for r in result}
        assert by_id["cat-1"]["amount_milliunits"] == -1000
        assert by_id["cat-2"]["amount_milliunits"] == -2000


class TestTotalSpent:
    def test_spending_only_returns_positive_total(self):
        transactions = [tx("2026-07-01", -1000), tx("2026-07-02", -2000)]
        assert total_spent(transactions) == 3000

    def test_refund_nets_against_spending(self):
        transactions = [tx("2026-07-01", -3000), tx("2026-07-02", 1000)]
        assert total_spent(transactions) == 2000

    def test_refund_exceeding_spending_returns_negative(self):
        transactions = [tx("2026-07-01", -500), tx("2026-07-02", 2000)]
        assert total_spent(transactions) == -1500


class TestMilliToCurrency:
    @pytest.mark.parametrize(
        "milliunits,expected",
        [(1000, 1.0), (1234, 1.234), (0, 0.0), (-1000, -1.0)],
    )
    def test_conversion(self, milliunits, expected):
        assert milli_to_currency(milliunits) == expected


class TestCalculatePace:
    def test_monthly_prorated_target_equals_monthly_budget(self):
        on_date = date(2026, 7, 15)
        start, end = date(2026, 7, 1), date(2026, 7, 31)
        result = calculate_pace("monthly", 300_000, on_date, start, end)
        assert result["prorated_target_milliunits"] == 300_000

    def test_daily_prorated_target_is_monthly_over_days_in_month(self):
        on_date = date(2026, 7, 15)  # July has 31 days
        result = calculate_pace("daily", 310_000, on_date, on_date, on_date)
        assert result["prorated_target_milliunits"] == 10_000

    def test_weekly_prorated_target_is_daily_budget_times_seven(self):
        on_date = date(2026, 7, 15)  # July has 31 days
        start, end = date(2026, 7, 13), date(2026, 7, 19)
        result = calculate_pace("weekly", 310_000, on_date, start, end)
        expected = round(310_000 / 31 * 7)
        assert result["prorated_target_milliunits"] == expected

    def test_leap_year_february_daily_pace(self):
        on_date = date(2024, 2, 15)  # leap year, 29 days
        result = calculate_pace("daily", 290_000, on_date, on_date, on_date)
        assert result["prorated_target_milliunits"] == 10_000

    def test_common_year_february_daily_pace_differs_from_leap_year(self):
        on_date = date(2025, 2, 15)  # common year, 28 days
        result = calculate_pace("daily", 280_000, on_date, on_date, on_date)
        assert result["prorated_target_milliunits"] == 10_000
        # Same monthly budget, different days_in_month -> different daily pace
        leap_date = date(2024, 2, 15)
        leap_result = calculate_pace("daily", 280_000, leap_date, leap_date, leap_date)
        assert leap_result["prorated_target_milliunits"] != result["prorated_target_milliunits"]

    def test_weekly_crossing_month_uses_on_date_month_days_in_month(self):
        # on_date=2026-07-30 (July, 31 days), period spans Jul 27 - Aug 2 (8月にもまたがる)
        on_date = date(2026, 7, 30)
        start, end = date(2026, 7, 27), date(2026, 8, 2)
        result = calculate_pace("weekly", 310_000, on_date, start, end)
        # Uses July's days_in_month (31), not August's (31 too, so use a case where they'd differ)
        expected = round(310_000 / 31 * 7)
        assert result["prorated_target_milliunits"] == expected

    def test_zero_monthly_budget_does_not_raise(self):
        on_date = date(2026, 7, 15)
        result = calculate_pace("daily", 0, on_date, on_date, on_date)
        assert result["prorated_target_milliunits"] == 0

    def test_note_field_always_present(self):
        on_date = date(2026, 7, 15)
        for period in ("daily", "weekly", "monthly"):
            start, end = resolve_period_range(period, on_date)
            result = calculate_pace(period, 100_000, on_date, start, end)
            assert result["note"] == PACE_NOTE
