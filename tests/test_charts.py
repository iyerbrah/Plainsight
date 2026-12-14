"""The chart kit: specs carry their data inline, and the auto-picker reads the result's shape."""
import numpy as np
import pandas as pd
import pytest

import charts


def test_human_axis_titles():
    assert charts.human("revenue_brl") == "Revenue (R$)"
    assert charts.human("avg_review_score") == "Average review score"
    assert charts.human("late_pct") == "Late (%)"
    assert charts.human("orders") == "Orders"


def test_ranking_is_a_sorted_bar():
    df = pd.DataFrame({"category": ["a", "b", "c"], "revenue_brl": [5.0, 9.0, 7.0]})
    spec = charts.auto(df, "q1")
    assert spec["type"] == "bar" and spec["auto"] is True and spec["query_id"] == "q1"
    assert [r[0] for r in spec["data"]["rows"]] == ["b", "c", "a"]
    assert spec["y_title"] == "Revenue (R$)" and spec["x_title"] == "Category"


def test_daily_table_is_a_line():
    days = pd.date_range("2017-11-01", periods=30)
    spec = charts.auto(pd.DataFrame({"day": days, "orders": range(30)}), "q2")
    assert spec["type"] == "line" and len(spec["data"]["rows"]) == 30
    assert spec["data"]["rows"][0][0] == "2017-11-01"


def test_months_as_text_and_years_as_numbers_are_time():
    assert charts.auto(pd.DataFrame({"month": ["2017-01", "2017-02", "2017-03"], "n": [1, 2, 3]}), "q1")["type"] == "line"
    assert charts.auto(pd.DataFrame({"yr": [2016, 2017, 2018], "revenue": [1.0, 2.0, 3.0]}), "q1")["type"] == "line"


def test_two_measures_scatter_one_measure_histogram_single_value_kpi():
    rng = np.random.default_rng(1)
    two = pd.DataFrame({"price": rng.random(50), "freight_value": rng.random(50)})
    assert charts.auto(two, "q1")["type"] == "scatter"
    one = charts.auto(pd.DataFrame({"delivery_days": rng.normal(10, 3, 200)}), "q1")
    assert one["type"] == "histogram" and sum(r[1] for r in one["data"]["rows"]) == 200
    kpi = charts.auto(pd.DataFrame({"orders": [99441]}), "q1")
    assert kpi["type"] == "kpi" and kpi["data"]["rows"] == [["Orders", 99441]]


def test_category_by_category_is_stacked_and_ordinal_x_keeps_order():
    df = pd.DataFrame({"state": ["SP", "SP", "RJ", "RJ", "MG", "MG"], "late": ["yes", "no"] * 3, "orders": range(6)})
    assert charts.auto(df, "q1")["type"] == "stacked_bar"
    scores = charts.auto(pd.DataFrame({"review_score": [1, 2, 3, 4, 5], "orders": [9, 3, 8, 19, 57]}), "q1")
    assert scores["type"] == "bar" and [r[0] for r in scores["data"]["rows"]] == [1, 2, 3, 4, 5]


def test_python_results_are_chartable_and_build_checks_columns():
    df = pd.DataFrame({"name": ["a", "b"], "value": [1.0, 2.0]})
    assert charts.auto(df, "p1")["python_id"] == "p1"
    with pytest.raises(ValueError):
        charts.build(df, "bar", "name", ["nope"])
    with pytest.raises(ValueError):
        charts.build(df, "pie", "name", ["value"])
    assert charts.auto(pd.DataFrame({"a": []}), "q1") is None


def test_a_bar_of_a_continuous_measure_becomes_a_histogram():
    df = pd.DataFrame({"price": np.linspace(1, 500, 300)})
    assert charts.build(df, "bar", "price", ["price"])["type"] == "histogram"
