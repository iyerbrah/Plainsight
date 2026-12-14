"""Cleaning: every detector on a small table where the right answer is known, and the view builder's checks."""
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import duckdb
import pandas as pd
import pytest
import yaml

from cleaning import CSV_READ_KWARGS, Fix, build_view_sql, clean_header, detect, validate_expr

MESSY = Path("bench/messy")


def issues_by(df, table="t"):
    """{(kind, column): Issue}, asserting no kind appears twice for one column."""
    found = {}
    for issue in detect(df, table):
        key = (issue.kind, issue.column)
        assert key not in found, key
        found[key] = issue
    return found


def cleaned(df, table="t", kinds=None, dedupe=False, drop_empty_rows=False, drop=()):
    """Store df as raw_<table>, build the view with every proposed fix (or those of the given kinds), read it back."""
    issues = detect(df, table)
    fixes = [i.fix for i in issues if i.fix and (kinds is None or i.kind in kinds)]
    names = [c for c in clean_header(df.columns) if c not in drop]
    con = duckdb.connect()
    con.register(f"raw_{table}", df.set_axis(clean_header(df.columns), axis=1))
    con.execute(build_view_sql(table, names, fixes, dedupe, drop_empty_rows))
    return con.execute(f'SELECT * FROM "{table}"').df()


# ---------- headers ----------

def test_clean_header_blank_duplicate_and_messy_names():
    assert clean_header(["Order ID", "", "price", "Price ", "customerCity", "2019 sales", None, "São Paulo"]) == [
        "order_id", "column_2", "price", "price_2", "customer_city", "c_2019_sales", "column_7", "sao_paulo"]


def test_clean_header_undoes_pandas_renaming_and_is_idempotent():
    names = clean_header(["price", "price.1", "Unnamed: 2", "v1.1"])
    assert names == ["price", "price_2", "column_3", "v1_1"]
    assert clean_header(names) == names


def test_messy_headers_reported_and_fixes_use_clean_names():
    df = pd.DataFrame({"Unit Price": ["R$ 1,00", "R$ 2,50"] * 5, "Unit Price.1": ["a", "b"] * 5})
    found = issues_by(df)
    assert found[("messy_headers", None)].fix is None
    assert found[("number_as_text", "unit_price")].fix.column == "unit_price"


# ---------- numbers stored as text ----------

def test_brazilian_currency_with_thousands_and_decimal_comma():
    df = pd.DataFrame({"price": ["R$ 1.234,50", "R$ 12,00", "R$ 7,5", "R$ 100.000,00", "-R$ 3,25"]})
    issue = issues_by(df)[("number_as_text", "price")]
    assert issue.fix.output_type == "DECIMAL(18,2)"
    assert issue.rows_affected == 5 and issue.fix.failed_after == 0
    assert "decimal commas" in issue.detail and "currency symbols" in issue.detail
    assert cleaned(df)["price"].tolist() == pytest.approx([1234.50, 12.00, 7.50, 100000.00, -3.25])


def test_us_currency_with_thousands_separator():
    df = pd.DataFrame({"amount": ["$1,234.56", "$12.00", "$ 999.99", "USD 2,000.10"]})
    issue = issues_by(df)[("number_as_text", "amount")]
    assert "thousands separators" in issue.detail and "decimal commas" not in issue.detail
    assert cleaned(df)["amount"].tolist() == pytest.approx([1234.56, 12.00, 999.99, 2000.10])


def test_percentages_keep_the_written_number():
    df = pd.DataFrame({"share": ["12,5%", "3%", "100%", "0,25 %"]})
    issue = issues_by(df)[("number_as_text", "share")]
    assert "percent signs" in issue.detail
    assert cleaned(df)["share"].tolist() == pytest.approx([12.50, 3.00, 100.00, 0.25])


def test_dots_that_can_only_be_thousands_are_read_as_thousands():
    df = pd.DataFrame({"weight_g": ["1.250", "500", "12.345", "300", "2.000"]})
    issue = issues_by(df)[("number_as_text", "weight_g")]
    assert issue.fix.output_type == "BIGINT"
    assert cleaned(df)["weight_g"].tolist() == [1250, 500, 12345, 300, 2000]
    assert issue.rows_affected == 3  # "500" and "300" read the same with a plain cast


def test_numbers_with_stray_text_count_failures_and_report_mixed_types():
    values = [f"{i}.5" for i in range(18)] + ["free", "unknown"]
    df = pd.DataFrame({"freight": values})
    found = issues_by(df)
    assert found[("number_as_text", "freight")].fix.failed_after == 2
    mixed = found[("mixed_types", "freight")]
    assert mixed.rows_affected == 2 and set(mixed.samples) == {"free", "unknown"}


def test_codes_that_look_like_numbers_are_left_alone():
    df = pd.DataFrame({"zip_code_prefix": ["01310", "22790", "04571", "13456"], "phone": ["11987654321"] * 4})
    assert not [i for i in detect(df, "t") if i.kind == "number_as_text"]


def test_real_numeric_columns_get_no_text_issues():
    df = pd.DataFrame({"price": [1.5, 2.0, None, 4.25], "qty": [1, 2, 3, 4]})
    assert detect(df, "t") == []


# ---------- dates ----------

def test_single_date_format_becomes_date():
    df = pd.DataFrame({"delivered": ["05/01/2018", "23/02/2018", "", "11/12/2017"]})
    issue = issues_by(df)[("date_as_text", "delivered")]
    assert issue.fix.output_type == "DATE" and issue.fix.failed_after == 0
    assert issue.rows_affected == 3
    out = cleaned(df, kinds={"date_as_text"})["delivered"].tolist()
    assert out[0] == pd.Timestamp(2018, 1, 5) and pd.isna(out[2]) and out[3] == pd.Timestamp(2017, 12, 11)


def test_month_first_is_chosen_when_it_parses_more_values():
    df = pd.DataFrame({"due": ["01/25/2018", "02/13/2018", "03/04/2018", "12/31/2017"]})
    issue = issues_by(df)[("date_as_text", "due")]
    assert "%m/%d/%Y" in issue.fix.sql_expr and "Day and month order is ambiguous" not in issue.detail
    assert cleaned(df)["due"].tolist()[2] == pd.Timestamp(2018, 3, 4)


def test_mixed_date_formats_and_failures():
    values = ["2017-10-02 10:56:33", "2018-07-24 20:41:37", "08/08/2018 08:38:49", "18/11/2017 19:28:06",
              "2018-02-13 21:18:39", "garbage", "2017-07-09 21:57:05", "2017-04-11 12:22:08", "13/05/2017 16:13:10",
              "2017-07-29 11:55:02"]
    df = pd.DataFrame({"bought_at": values})
    found = issues_by(df)
    issue = found[("mixed_date_formats", "bought_at")]
    assert issue.fix.output_type == "TIMESTAMP"
    assert issue.fix.failed_after == 1 and issue.rows_affected == 3
    assert found[("mixed_types", "bought_at")].samples == ["garbage"]
    out = cleaned(df, kinds={"mixed_date_formats"})["bought_at"].tolist()
    assert out[0] == datetime(2017, 10, 2, 10, 56, 33) and out[3] == datetime(2017, 11, 18, 19, 28, 6)
    assert pd.isna(out[5])


def test_month_names():
    df = pd.DataFrame({"created": ["05 Jan 2018", "17 Mar 2018", "30 Nov 2017"], "month": ["Jan 2018", "Feb 2018", "Mar 2018"]})
    out = cleaned(df)
    assert out["created"].tolist()[1] == pd.Timestamp(2018, 3, 17)
    assert out["month"].tolist()[2] == pd.Timestamp(2018, 3, 1)
    assert isinstance(out["created"].tolist()[0].date(), date)


# ---------- text clean-ups ----------

def test_null_markers():
    df = pd.DataFrame({"category": ["toys", "N/A", "NA", "-", "null", "none", "  ", "books", "toys", "games"]})
    issue = issues_by(df)[("null_markers", "category")]
    assert issue.rows_affected == 6
    out = cleaned(df)["category"].tolist()
    assert out.count(None) + sum(pd.isna(v) for v in out if v is not None) == 6
    assert [v for v in out if isinstance(v, str)] == ["toys", "books", "toys", "games"]


def test_whitespace_and_case_variants():
    df = pd.DataFrame({"state": ["SP", "sp ", " SP", "RJ", "rj", "RJ", "MG", "MG", "Sp", "RJ"]})
    found = issues_by(df)
    assert found[("whitespace", "state")].rows_affected == 2
    case = found[("case_variants", "state")]
    assert case.rows_affected == 3  # 'sp ', 'Sp' and 'rj'; ' SP' only needs trimming
    assert cleaned(df)["state"].tolist() == ["SP", "SP", "SP", "RJ", "RJ", "RJ", "MG", "MG", "SP", "RJ"]


def test_free_text_and_unique_values_get_no_case_issue():
    df = pd.DataFrame({"name": ["Alice", "alice smith", "Bob", "Carol"]})
    assert ("case_variants", "name") not in issues_by(df)


# ---------- rows and columns ----------

def test_duplicate_rows_and_dedupe():
    df = pd.DataFrame({"a": ["x", "y", "x", "z", "x"], "b": [1, 2, 1, 3, 1]})
    issue = issues_by(df)[("duplicate_rows", None)]
    assert issue.rows_affected == 2 and issue.action == "dedupe" and issue.fix is None
    assert len(cleaned(df, dedupe=True)) == 3


def test_duplicate_ids():
    ids = [f"order{i:03d}" for i in range(60)] + ["order001", "order002"]
    df = pd.DataFrame({"order_id": ids, "value": range(62)})
    issue = issues_by(df, "orders")[("duplicate_ids", "order_id")]
    assert ("duplicate_ids", "order_id") not in issues_by(df, "order_payments")  # first column, but 3% repeats
    later = pd.DataFrame({"value": range(62), "order_id": ids})
    assert ("duplicate_ids", "order_id") not in issues_by(later, "payments")  # someone else's id: repeats by design
    assert issue.rows_affected == 2 and set(issue.samples) == {"order001", "order002"}


def test_first_column_id_with_rare_repeats():
    ids = [f"t{i:04d}" for i in range(200)] + ["t0007"]
    issue = issues_by(pd.DataFrame({"txn_id": ids, "amount": range(201)}), "sales")[("duplicate_ids", "txn_id")]
    assert issue.rows_affected == 1


def test_plain_text_columns_get_routine_type_fixes():
    df = pd.DataFrame({"qty": ["1", "2", "30"], "at": ["2018-01-02 10:00:00", "2018-01-03 11:30:00", "2018-02-01 00:00:00"]})
    found = issues_by(df)
    qty, at = found[("number_as_text", "qty")], found[("date_as_text", "at")]
    assert qty.routine and at.routine and qty.rows_affected == 0
    assert (qty.fix.output_type, at.fix.output_type) == ("BIGINT", "TIMESTAMP")
    marked = issues_by(pd.DataFrame({"qty": ["1", "N/A", "3"]}))[("number_as_text", "qty")]
    assert not marked.routine  # it also empties the marker


def test_ids_that_repeat_by_design_are_not_flagged():
    df = pd.DataFrame({"order_id": [f"o{i // 3}" for i in range(60)], "item": [i % 3 for i in range(60)]})
    assert ("duplicate_ids", "order_id") not in issues_by(df)


def test_exact_duplicate_rows_are_not_also_duplicate_ids():
    ids = [f"r{i}" for i in range(50)]
    df = pd.DataFrame({"review_id": ids + ids[:3], "score": list(range(50)) + [0, 1, 2]})
    found = issues_by(df)
    assert found[("duplicate_rows", None)].rows_affected == 3
    assert ("duplicate_ids", "review_id") not in found


def test_empty_rows_and_columns():
    csv = "a,b,notes\n1,x,\n,,\n2,y,\n,,\n3,z,\n"
    from io import StringIO
    df = pd.read_csv(StringIO(csv), **CSV_READ_KWARGS)
    found = issues_by(df)
    assert found[("empty_rows", None)].rows_affected == 2
    assert found[("empty_column", "notes")].action == "drop_column"
    out = cleaned(df, drop_empty_rows=True, drop=("notes",))
    assert list(out.columns) == ["a", "b"] and len(out) == 3


def test_column_of_only_markers_is_empty():
    df = pd.DataFrame({"a": ["1", "2", "3"], "b": ["N/A", "-", "null"]})
    found = issues_by(df)
    assert found[("empty_column", "b")].rows_affected == 3
    assert ("null_markers", "b") not in found


def test_mixed_types_without_a_majority():
    df = pd.DataFrame({"score": ["5", "4", "five", "3", "good", "2", "bad", "1", "ok", "4"]})
    found = issues_by(df)
    assert found[("mixed_types", "score")].rows_affected == 4
    assert ("number_as_text", "score") not in found


def test_mixed_python_types_from_sqlite():
    df = pd.DataFrame({"v": [1, 2, "three", 4, 5, 6, 7, 8, 9, 10]}, dtype=object)
    found = issues_by(df)
    assert found[("number_as_text", "v")].fix.failed_after == 1
    assert found[("mixed_types", "v")].samples == ["three"]


# ---------- build_view_sql ----------

def test_view_sql_shape():
    sql = build_view_sql("sales", ["id", "price"], [Fix("price", 'TRY_CAST("price" AS DOUBLE)', "DOUBLE")], dedupe=False)
    assert sql == 'CREATE OR REPLACE VIEW "sales" AS SELECT "id", TRY_CAST("price" AS DOUBLE) AS "price" FROM "raw_sales"'
    assert 'SELECT DISTINCT * FROM "raw_sales"' in build_view_sql("sales", ["id"], [], dedupe=True)


@pytest.mark.parametrize("expr", [
    '(SELECT max("price") FROM raw_sales)',
    '"price" + (SELECT 1)',
    '"price" IN (SELECT "price" FROM raw_sales)',
    'EXISTS (SELECT 1)',
    '"id"',
    'coalesce("price", "id")',
    'raw_sales."price"',
    'TRY_CAST("price" AS DOUBLE); DROP TABLE raw_sales',
    'SELECT 1',
    'read_csv(\'/etc/passwd\')',
    'getenv(\'HOME\')',
    '',
    'TRY_CAST("price" AS',
])
def test_view_sql_rejects_bad_expressions(expr):
    with pytest.raises(ValueError):
        build_view_sql("sales", ["id", "price"], [Fix("price", expr, "DOUBLE")], dedupe=False)


def test_view_sql_rejects_unknown_columns_and_two_conversions():
    with pytest.raises(ValueError):
        build_view_sql("sales", ["id"], [Fix("price", '"price"', "VARCHAR")], dedupe=False)
    two = [Fix("price", 'TRY_CAST("price" AS DOUBLE)', "DOUBLE", kind="number_as_text"),
           Fix("price", 'TRY_CAST("price" AS BIGINT)', "BIGINT", kind="number_as_text")]
    with pytest.raises(ValueError):
        build_view_sql("sales", ["price"], two, dedupe=False)


def test_validate_accepts_detected_style_expressions():
    validate_expr("try_strptime(\"d\", '%d/%m/%Y')", "d")
    validate_expr("CASE lower(\"s\") WHEN 'sp' THEN 'SP' ELSE \"s\" END", "s")


def test_fixes_on_one_column_chain_in_order():
    df = pd.DataFrame({"state": [" sp", "SP", "N/A", "rj ", "RJ", "RJ", "SP"]})
    out = cleaned(df)["state"].tolist()
    assert out[0] == "SP" and out[3] == "RJ" and (out[2] is None or pd.isna(out[2]))


def test_detect_is_fast_on_a_large_table():
    import time
    n = 150_000
    df = pd.DataFrame({
        "order_id": [f"{i:032x}" for i in range(n)],
        "price": [f"R$ {i % 5000},{i % 100:02d}" for i in range(n)],
        "bought": [f"{1 + i % 28:02d}/{1 + i % 12:02d}/2018" for i in range(n)],
        "state": [["SP", "sp", "RJ", "MG "][i % 4] for i in range(n)],
    })
    start = time.perf_counter()
    found = issues_by(df)
    assert time.perf_counter() - start < 10
    assert found[("number_as_text", "price")].rows_affected == n


# ---------- the messy benchmark files ----------

def _manifest():
    path = MESSY / "manifest.yaml"
    if not path.exists():
        pytest.skip("bench/messy not generated")
    return yaml.safe_load(path.read_text())


def test_every_introduced_problem_is_detected():
    manifest = _manifest()
    missed = []
    for f in manifest["files"]:
        df = pd.read_csv(MESSY / f["file"], **CSV_READ_KWARGS)
        found = {(i.kind, i.column): i for i in detect(df, f["table"])}
        for p in f["problems"]:
            issue = found.get((p["kind"], p["column"]))
            if issue is None or ("rows" in p and issue.rows_affected != p["rows"]):
                missed.append((f["file"], p["column"], p["kind"], p.get("rows"), issue and issue.rows_affected))
    assert not missed


def test_fixes_recover_the_clean_data():
    """Approving the fixes for the listed problems (plus routine type fixes) gives back the clean source, value for value."""
    manifest = _manifest()
    if not Path(manifest["database"]).exists():
        pytest.skip("olist.duckdb not present")
    source = duckdb.connect(manifest["database"], read_only=True)
    for f in manifest["files"]:
        df = pd.read_csv(MESSY / f["file"], **CSV_READ_KWARGS)
        df = df.drop(index=f.get("inserted_rows", [])).reset_index(drop=True)
        listed = {(p["kind"], p["column"]) for p in f["problems"]}
        issues = detect(df, f["table"])
        fixes = [i.fix for i in issues if i.fix and (i.routine or (i.kind, i.column) in listed)]
        con = duckdb.connect()
        con.register(f"raw_{f['table']}", df.set_axis(clean_header(df.columns), axis=1))
        con.execute(build_view_sql(f["table"], list(f["columns"]), fixes, dedupe=False))
        got = con.execute(f'SELECT * FROM "{f["table"]}"').df().set_axis(list(f["columns"].values()), axis=1)
        want = source.execute(f["source_query"]).df()
        assert len(got) == len(want), f["file"]
        lossy = _lossy_rows(f)
        for col in want.columns:
            a, b = got[col].tolist(), want[col].tolist()
            gone = lossy.get(col, set())
            bad = [(r, x, y) for r, (x, y) in enumerate(zip(a, b, strict=True))
                   if not (_missing(x) if r in gone else _same(x, y))]
            assert not bad, (f["file"], col, bad[:3])


def _lossy_rows(f) -> dict[str, set[int]]:
    """Source column -> row numbers (after dropping inserted rows) whose value a lossy problem replaced."""
    inserted = sorted(f.get("inserted_rows", []))
    out = {}
    for p in f["problems"]:
        if p.get("lossy"):
            out[f["columns"][p["column"]]] = {r - sum(i < r for i in inserted) for r in p["row_index"]}
    return out


def _missing(x) -> bool:
    return x is None or (not isinstance(x, str) and pd.isna(x))


def _same(x, y) -> bool:
    if _missing(x) or _missing(y):
        return _missing(x) and _missing(y)
    if isinstance(y, (pd.Timestamp, datetime, date)):
        x, y = pd.Timestamp(x), pd.Timestamp(y)
        return x == y or (x == x.normalize() and x == y.normalize())  # a date-only column matches on the day
    if isinstance(x, (int, float, Decimal)) or isinstance(y, (int, float, Decimal)):
        return abs(float(x) - float(y)) < 1e-9
    return str(x) == str(y)


# ---------- plain words and before -> after examples ----------

def test_every_issue_has_a_plain_sentence_and_real_examples():
    df = pd.DataFrame({
        "when": ["03/01/2026", "2026-01-04", "15/02/2026", "N/A"] * 5,
        "city": ["DELHI", "Delhi", "Delhi", "delhi "] * 5,
        "price": ["₹1,200", "350", "₹90", "N/A"] * 5,
    })
    issues = detect(df, "t")
    assert all(i.plain and "\n" not in i.plain for i in issues)
    pairs = {(e["before"], e["after"]) for i in issues for e in i.examples}
    assert ("03/01/2026", "3 Jan 2026") in pairs
    assert ("DELHI", "Delhi") in pairs
    assert ("₹1,200", "1200") in pairs
    assert ("N/A", "empty") in pairs
    assert all(len(i.examples) <= 3 for i in issues)


# ---------- flags: kept, explained, never fixed ----------

def flags(df, table="t", today=date(2026, 12, 14)):
    return {(i.kind, i.column): i for i in detect(df, table, today=today) if i.flag_only}


def test_negative_units_sold_is_flagged():
    df = pd.DataFrame({"units_sold": [str(n) for n in [3, 4, -5, 2, 7, 1, 9, 2]], "balance_change": ["-3"] * 8})
    issue = flags(df)[("impossible_value", "units_sold")]
    assert issue.rows_affected == 1 and issue.fix is None and issue.action == "flag"
    assert issue.plain == "1 row has a negative units sold (lowest: −5). Kept, but flagged."
    assert ("impossible_value", "balance_change") not in flags(df)


def test_rating_outside_its_scale_is_flagged():
    ratings = [1, 2, 3, 4, 5] * 8 + [7, 0]
    issue = flags(pd.DataFrame({"rating": ratings}))[("impossible_value", "rating")]
    assert issue.rows_affected == 2 and "1–5" in issue.plain
    assert not flags(pd.DataFrame({"rating": [1, 2, 3, 4, 5] * 8}))


def test_percent_over_100_and_impossible_dates_are_flagged():
    df = pd.DataFrame({"discount_pct": ["10%", "25%", "140%"] + ["5%"] * 30,
                       "ordered_on": ["2026-01-05"] * 30 + ["2031-03-01", "1850-01-01", "2026-02-01"]})
    found = flags(df)
    assert found[("impossible_value", "discount_pct")].rows_affected == 1
    dates = found[("impossible_value", "ordered_on")]
    assert dates.rows_affected == 2 and "future" in dates.plain and "1900" in dates.plain
    assert not flags(pd.DataFrame({"due_date": ["2027-01-01"] + ["2026-01-01"] * 20}))


def test_near_duplicate_rows_are_flagged():
    rows = [[1000 + i, f"C{i % 40:03d}", f"2026-{1 + i % 11:02d}-{1 + i % 28:02d}", ["Delhi", "Pune", "Goa"][i % 3],
             str(1 + i % 9), f"{100 + 7 * i}"] for i in range(60)]
    copy = list(rows[10])
    copy[0], copy[3] = 2000, copy[3].upper() + " "
    df = pd.DataFrame(rows + [copy], columns=["order_id", "customer_id", "order_date", "city", "units", "price"])
    issue = flags(df, "orders")[("near_duplicate", "order_id")]
    assert issue.rows_affected == 1 and "Kept, but flagged" in issue.plain
    assert issue.examples[0]["before"].startswith("row 61:") and "row 11" in issue.examples[0]["after"]
    # An exact copy is a duplicate row (fixable), not a near-duplicate.
    exact = pd.DataFrame(rows + [rows[10]], columns=df.columns)
    assert not flags(exact, "orders") and any(i.kind == "duplicate_rows" for i in detect(exact, "orders"))


def test_rows_that_differ_in_one_value_are_flagged():
    rows = [[i, f"C{i:03d}", f"2026-01-{1 + i % 28:02d}", f"name {i}", str(i % 7), f"{50 + i}"] for i in range(50)]
    changed = list(rows[5])
    changed[0], changed[5] = 99, "999"
    df = pd.DataFrame(rows + [changed], columns=["id", "customer", "day", "name", "units", "price"])
    issue = flags(df)[("near_duplicate", "price")]
    assert issue.rows_affected == 1 and "every column but one" in issue.plain


def test_categories_that_repeat_are_not_near_duplicates():
    df = pd.DataFrame({"id": range(40), "state": ["SP", "RJ"] * 20, "kind": ["a", "b", "c", "d"] * 10,
                       "active": ["yes", "no"] * 20})
    assert not flags(df)
