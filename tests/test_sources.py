"""Uploads: every file type becomes a read-only source, cleaning fixes rebuild the views, old uploads go."""
import sqlite3
import time

import duckdb
import pandas as pd
import pytest
from fastapi.testclient import TestClient

import engine
import sources
from limits import Limiter
from store import Store

MESSY = (
    b"Order ID,Price ,Ordered on,State\n"
    b"1,\"R$ 1.234,50\",2018-01-05,SP\n"
    b"2,\"R$ 10,00\",2018-01-06,sp \n"
    b"3,N/A,2018-01-07,RJ\n"
    b"3,N/A,2018-01-07,RJ\n"
    b"4,\"R$ 99,90\",2018-01-08,SP\n"
)


@pytest.fixture
def store(tmp_state):
    return Store()


def test_csv_upload_detects_problems_and_keeps_raw_data(store):
    src = sources.ingest(store, [("Sales 2018.csv", MESSY)])
    assert src.table_names() == ["sales_2018"]
    table = src.tables[0]
    assert table["columns"] == ["order_id", "price", "ordered_on", "state"] and table["rows"] == 5
    kinds = {(i["column"], i["kind"]) for i in src.issues}
    assert (None, "messy_headers") in kinds
    assert any(col == "price" for col, _ in kinds)
    assert any(i.get("action") == "dedupe" for i in src.issues)
    con = src.connect()  # read-only: the agent can't change anything
    try:
        with pytest.raises(duckdb.Error):
            con.execute('DELETE FROM "raw_sales_2018"')
        assert con.execute('SELECT price FROM sales_2018 WHERE order_id = 1').fetchone()[0] == "R$ 1.234,50"
    finally:
        con.close()


def test_approved_fixes_rebuild_the_view(store):
    src = sources.ingest(store, [("sales.csv", MESSY)])
    price_fix = next(i for i in src.issues if i["column"] == "price" and i.get("fix") and i["fix"]["output_type"] != "VARCHAR")
    dedupe = next(i for i in src.issues if i.get("action") == "dedupe")
    approved = [price_fix["id"], dedupe["id"]]
    markers = [i["id"] for i in src.issues if i["column"] == "price" and i["kind"] == "null_markers"]
    src = sources.apply_fixes(store, src, approved + markers)
    assert src.approved == approved + markers and src.dedupe == ["sales"]
    con = src.connect()
    try:
        prices = sorted(v for (v,) in con.execute("SELECT price FROM sales").fetchall() if v is not None)
        assert [float(p) for p in prices] == [10.0, 99.9, 1234.5]
        assert con.execute("SELECT count(*) FROM sales").fetchone()[0] == 4  # the duplicate row is gone
        assert con.execute("SELECT count(*) FROM raw_sales").fetchone()[0] == 5  # the raw table is untouched
    finally:
        con.close()
    assert src.tables[0]["rows"] == 4


def test_unapproved_ids_and_example_are_refused(store):
    src = sources.ingest(store, [("sales.csv", MESSY)])
    assert sources.apply_fixes(store, src, ["nope", "sales:999"]).approved == []
    with pytest.raises(sources.UploadError):
        sources.apply_fixes(store, sources.example_source(), [])


def test_several_csvs_become_tables_you_can_join(store):
    customers = b"customer_id,state\n1,SP\n2,RJ\n"
    orders = b"order_id,customer_id,total\n10,1,5.5\n11,1,7\n12,2,3\n"
    src = sources.ingest(store, [("customers.csv", customers), ("orders.csv", orders)])
    assert sorted(src.table_names()) == ["customers", "orders"]
    df = engine.run("SELECT c.state, sum(o.total) AS total FROM orders o JOIN customers c USING (customer_id) "
                    "GROUP BY 1 ORDER BY 1", path=src.path)
    assert df.to_dict("records") == [{"state": "RJ", "total": 3.0}, {"state": "SP", "total": 12.5}]


def test_sqlite_parquet_and_duckdb_files(store, tmp_path):
    db = tmp_path / "shop.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE items (id INTEGER, name TEXT)")
    con.execute("INSERT INTO items VALUES (1, 'pen'), (2, 'ink')")
    con.commit()
    con.close()
    parquet = tmp_path / "numbers.parquet"
    duck = tmp_path / "other.duckdb"
    dcon = duckdb.connect(str(duck))
    dcon.execute("CREATE TABLE things AS SELECT 42 AS answer")
    dcon.execute(f"COPY (SELECT range + 1 AS x FROM range(3)) TO '{parquet}' (FORMAT parquet)")
    dcon.close()
    src = sources.ingest(store, [("shop.sqlite", db.read_bytes()), ("numbers.parquet", parquet.read_bytes()),
                                 ("other.duckdb", duck.read_bytes())])
    assert sorted(src.table_names()) == ["items", "numbers", "things"]
    assert engine.run("SELECT sum(x) AS s FROM numbers", path=src.path)["s"][0] == 6


@pytest.mark.parametrize("files, message", [
    ([], "at least one file"),
    ([("a.pdf", b"x")], "upload CSV"),
    ([("a.xls", b"x")], "Save it as .xlsx"),
    ([("a.xlsx", b"x")], "readable Excel"),
    ([("a.json", b"{oops")], "valid JSON"),
    ([("a.csv", b"")], "empty"),
    ([(f"f{i}.csv", b"a\n1\n") for i in range(16)], "at most 15"),
    ([("wide.csv", (",".join(f"c{i}" for i in range(51)) + "\n" + ",".join("1" * 51)).encode())], "51 columns"),
    ([("a.sqlite", b"not a database at all, just text")], "SQLite"),
])
def test_bad_uploads_are_explained(store, files, message):
    with pytest.raises(sources.UploadError, match=message):
        sources.ingest(store, files)


def test_too_big(store, monkeypatch):
    monkeypatch.setattr(sources, "MAX_UPLOAD_BYTES", 10)
    with pytest.raises(sources.UploadError, match="20 MB"):
        sources.ingest(store, [("a.csv", b"a,b\n1,2\n3,4\n")])


def test_old_uploads_are_deleted(store):
    src = sources.ingest(store, [("a.csv", b"a\n1\n")])
    assert src.path.exists()
    sources.cleanup(store, now=time.time() + sources.UPLOAD_TTL_S + 1)
    assert not src.path.exists() and sources.get(store, src.id) is None


def test_upload_page_flow(tmp_state, monkeypatch):
    from web import main

    store = Store()
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "limiter", Limiter(store, per_hour=10, daily_usd=2))
    client = TestClient(main.app)
    response = client.post("/api/sources", files=[("files", ("sales.csv", MESSY, "text/csv"))])
    assert response.status_code == 200
    source_id = response.json()["id"]
    page = client.get(f"/sources/{source_id}")
    assert page.status_code == 200 and "sales" in page.text
    assert client.get(f"/?source={source_id}").status_code == 200
    fix = client.post(f"/api/sources/{source_id}/fixes", json={"approved": []})
    assert fix.status_code == 200
    assert client.put(f"/api/sources/{source_id}/notes", json={"notes": "# Sales notes"}).status_code == 200
    assert sources.get(store, source_id).notes == "# Sales notes"
    bad = client.post("/api/sources", files=[("files", ("x.exe", b"MZ", "application/octet-stream"))])
    assert bad.status_code == 400
    assert client.get("/sources/nope").status_code == 404


def test_preview_shows_cleaned_and_uploaded_rows(tmp_state, monkeypatch):
    from web import main

    store = Store()
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "limiter", Limiter(store, per_hour=10, daily_usd=2))
    client = TestClient(main.app)
    source_id = client.post("/api/sources", files=[("files", ("sales.csv", MESSY, "text/csv"))]).json()["id"]
    assert "Preview" in client.get(f"/sources/{source_id}").text
    src = sources.get(store, source_id)
    fixes = [i["id"] for i in src.issues if i.get("fix") or i.get("action")]
    applied = client.post(f"/api/sources/{source_id}/fixes", json={"approved": fixes}).json()
    assert applied["tables"][0]["rows"] == 4  # the duplicate row is gone

    cleaned = client.get(f"/api/sources/{source_id}/preview", params={"table": "sales"}).json()
    assert cleaned["total"] == 4 and cleaned["raw"] is False
    price = cleaned["columns"].index("price")
    assert "1234.50" in [row[price] for row in cleaned["rows"]]  # "R$ 1.234,50" read as a number
    assert None in [row[price] for row in cleaned["rows"]]  # "N/A" became empty

    uploaded = client.get(f"/api/sources/{source_id}/preview", params={"table": "sales", "raw": 1}).json()
    assert uploaded["total"] == 5 and uploaded["raw"] is True
    assert "R$ 1.234,50" in [row[uploaded["columns"].index("price")] for row in uploaded["rows"]]

    assert client.get(f"/api/sources/{source_id}/preview", params={"table": "raw_sales"}).status_code == 404
    assert client.get("/api/sources/nope/preview", params={"table": "sales"}).status_code == 404
    assert client.get(f"/api/sources/{sources.EXAMPLE_ID}/preview", params={"table": "orders"}).status_code == 404


def test_fixes_wait_for_a_question_that_holds_the_file(tmp_state, monkeypatch):
    from web import main

    store = Store()
    monkeypatch.setattr(main, "store", store)
    client = TestClient(main.app)
    src = sources.ingest(store, [("sales.csv", MESSY)])

    def busy(*args, **kwargs):
        raise duckdb.IOException('Could not set lock on file "data.duckdb"')

    monkeypatch.setattr(sources, "apply_fixes", busy)
    response = client.post(f"/api/sources/{src.id}/fixes", json={"approved": []})
    assert response.status_code == 409 and "still running" in response.json()["error"]


def test_answers_on_cleaned_data_carry_caveats(store, scripted):
    import agent

    src = sources.ingest(store, [("sales.csv", MESSY)])
    markers = next(i["id"] for i in src.issues if i["column"] == "price" and i["kind"] == "null_markers")
    number = next(i["id"] for i in src.issues if i["column"] == "price" and i["kind"] == "number_as_text")
    src = sources.apply_fixes(store, src, [markers, number])
    client = scripted(
        [("run_sql", {"sql": "SELECT sum(price) AS total FROM sales", "purpose": "total"})],
        [("final_answer", {"summary": "1,344.40 in total.", "answer_query_id": "q1",
                           "claims": [{"text": "Sales total 1,344.40.", "query_id": "q1"}]})],
    )
    result = agent.run_agent("Total sales?", src, client=client)
    caveats = result["answer"]["caveats"]
    assert any("sales.price is empty in 2 of 5 rows" in c for c in caveats)
    assert any("state" not in c for c in caveats)
    assert result["answer"]["claims"][0]["status"] == "checked"


def test_sqlite_column_with_mixed_types_is_stored_as_text(store, tmp_path):
    db = tmp_path / "mixed.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE prices (id INTEGER, price)")
    con.executemany("INSERT INTO prices VALUES (?, ?)", [(1, 10.5), (2, "free"), (3, 7), (4, None)])
    con.commit()
    con.close()
    src = sources.ingest(store, [("mixed.sqlite", db.read_bytes())])
    raw = engine.run("SELECT price FROM raw_prices ORDER BY id", path=src.path)["price"].tolist()
    assert raw[:3] == ["10.5", "free", "7"] and pd.isna(raw[3])
    assert any(i["column"] == "price" and i["kind"] == "mixed_types" for i in src.issues)


# ---------- Excel and JSON ----------

def _xlsx(sheets: dict) -> bytes:
    import io

    import openpyxl
    book = openpyxl.Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for r in rows:
            sheet.append(r)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_excel_sheets_become_joinable_tables(store):
    import datetime

    import profiler
    data = _xlsx({
        "Orders": [["Shop export"], [], ["Order ID", "Customer ID", "Ordered", "Price"]]
        + [[100 + i, f"C{i % 5}", datetime.datetime(2026, 1, 1 + i), f"₹{1000 + i:,}"] for i in range(12)],
        "Customers": [["customer_id", "name"]] + [[f"C{i}", f"Person {i}"] for i in range(5)],
        "Empty": [],
    })
    src = sources.ingest(store, [("Shop.xlsx", data)])
    assert src.table_names() == ["shop_orders", "shop_customers"]
    orders = src.tables[0]
    assert orders["columns"] == ["order_id", "customer_id", "ordered", "price"] and orders["rows"] == 12
    assert orders["file"] == "Shop.xlsx · Orders" and src.name == "Shop.xlsx"
    src = sources.apply_fixes(store, src, [i["id"] for i in src.issues])
    con = src.connect()
    try:
        assert con.execute("SELECT min(ordered), sum(price) FROM shop_orders").fetchone() == (
            datetime.date(2026, 1, 1), sum(1000 + i for i in range(12)))
    finally:
        con.close()
    joins = profiler.profile(src)["joins"]
    assert {"left": "shop_orders.customer_id", "right": "shop_customers.customer_id", "overlap": 1.0} in joins


def test_single_sheet_excel_is_named_after_the_file(store):
    src = sources.ingest(store, [("sales.xlsx", _xlsx({"Sheet1": [["a", "b"], [1, "x"], [2, "y"]]}))])
    assert src.table_names() == ["sales"]


@pytest.mark.parametrize("payload, tables", [
    (b'[{"id": 1, "city": "Delhi", "price": {"amount": 10, "currency": "INR"}}, {"id": 2, "city": "Pune"}]',
     {"shop": ["id", "city", "price_amount", "price_currency"]}),
    (b'{"orders": [{"id": 1, "customer": "a"}], "customers": [{"customer": "a", "tags": ["x", "y"]}], "version": 3}',
     {"shop_orders": ["id", "customer"], "shop_customers": ["customer", "tags"]}),
    (b'{"id": 1, "city": "Delhi"}\n{"id": 2, "city": "Pune", "extra": true}\n',
     {"shop": ["id", "city", "extra"]}),
])
def test_json_shapes(store, payload, tables):
    src = sources.ingest(store, [("shop.json", payload)])
    assert {t["name"]: t["columns"] for t in src.tables} == tables


def test_json_values_stay_readable(store):
    src = sources.ingest(store, [("shop.jsonl", b'{"id": 1, "tags": ["a"], "ok": true}\n{"id": 2, "tags": [], "ok": false}\n')])
    con = src.connect()
    try:
        assert con.execute('SELECT tags, ok FROM shop ORDER BY id').fetchall() == [('["a"]', "true"), ("[]", "false")]
    finally:
        con.close()


def test_demo_workbook_uploads_and_flags_its_problems(store):
    from pathlib import Path
    path = Path("bench/messy/demo_shop.xlsx")
    src = sources.ingest(store, [(path.name, path.read_bytes())])
    assert src.table_names() == ["demo_shop_orders", "demo_shop_customers"]
    flags = {(i["table"], i["column"], i["kind"]) for i in src.issues if i.get("flag_only")}
    assert flags == {("demo_shop_orders", "units_sold", "impossible_value"),
                     ("demo_shop_orders", "order_id", "near_duplicate"),
                     ("demo_shop_customers", "rating", "impossible_value")}
    assert all(i["plain"] for i in src.issues)
    dates = next(i for i in src.issues if i["column"] == "order_date")
    assert dates["examples"] and all(e["before"] != e["after"] for e in dates["examples"])
    # Flags can't be "approved" away: they stay unfixed, so the agent's caveats keep mentioning them.
    src = sources.apply_fixes(store, src, [i["id"] for i in src.issues])
    assert not any(i.get("flag_only") and i["id"] in src.approved for i in src.issues)


def test_upload_page_offers_one_limit_and_the_new_formats(tmp_state, monkeypatch):
    from web import main

    monkeypatch.setattr(main, "store", Store())
    page = TestClient(main.app).get("/upload").text
    assert f'data-max-files="{sources.MAX_FILES}"' in page and ".xlsx" in page and ".json" in page
    assert 'href="/">Or use the example data' in page and "/static/intake.css" in page


def test_flags_reach_the_agent_as_caveats(store):
    """agent.cleaning_caveats lists unapproved issues with a fix or an action; flags carry action "flag" and
    can't be approved, so an answer that uses the column always mentions them."""
    from pathlib import Path

    import agent

    path = Path("bench/messy/demo_shop.xlsx")
    src = sources.ingest(store, [(path.name, path.read_bytes())])
    src = sources.apply_fixes(store, src, [i["id"] for i in src.issues])
    run = agent.Agent(src, "units by city", client=object())
    run.con = src.connect()
    try:
        run.run_sql("SELECT city, sum(units_sold) AS units FROM demo_shop_orders GROUP BY 1", "units by city")
        assert any("negative units sold" in c for c in run.cleaning_caveats("q1"))  # the flag's plain sentence
    finally:
        run.con.close()


def test_csv_title_lines_above_the_header_are_skipped(store):
    data = b'"Shop export, March 2026"\n\nOrder ID,City,Units\n1,Delhi,3\n2,Pune,4\n3,Goa,5\n'
    src = sources.ingest(store, [("shop.csv", data)])
    assert src.tables[0]["columns"] == ["order_id", "city", "units"] and src.tables[0]["rows"] == 3
    # A header with a blank name is still the header.
    src = sources.ingest(store, [("blank.csv", b"a,,c,d\n1,2,3,4\n5,6,7,8\n")])
    assert src.tables[0]["rows"] == 2 and src.tables[0]["columns"][0] == "a"


def test_excel_date_cells_and_day_numbers_become_dates(store):
    import datetime
    data = _xlsx({"Sheet1": [["order_date", "units"],
                             [datetime.datetime(2026, 1, 2), 3],
                             [46024, 4],  # an Excel day number in a cell not formatted as a date: 2 Jan 2026
                             ["2026-01-05", 5],
                             [datetime.datetime(2026, 3, 1, 14, 30), 6]]})
    src = sources.ingest(store, [("days.xlsx", data)])
    src = sources.apply_fixes(store, src, [i["id"] for i in src.issues])
    con = src.connect()
    try:
        got = [r[0] for r in con.execute("SELECT order_date FROM days").fetchall()]
    finally:
        con.close()
    assert [g.date() if isinstance(g, datetime.datetime) else g for g in got] == [
        datetime.date(2026, 1, 2), datetime.date(2026, 1, 2), datetime.date(2026, 1, 5), datetime.date(2026, 3, 1)]
    # Numbers in a column that isn't about dates stay numbers.
    src = sources.ingest(store, [("n.xlsx", _xlsx({"S": [["amount"], [46025], [30000], [41000]]}))])
    con = src.connect()
    try:
        assert con.execute("SELECT sum(amount) FROM n").fetchone()[0] == 46025 + 30000 + 41000
    finally:
        con.close()


def test_demo_workbook_end_to_end_over_http(tmp_state, monkeypatch):
    """Upload demo_shop.xlsx through the API, read the cleaning page, approve the fixes, preview the cleaned rows."""
    import json
    import re
    from pathlib import Path

    from web import main

    store = Store()
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "limiter", Limiter(store, per_hour=10, daily_usd=2))
    client = TestClient(main.app)
    path = Path("bench/messy/demo_shop.xlsx")
    response = client.post("/api/sources", files=[("files", (path.name, path.read_bytes(), "application/octet-stream"))])
    assert response.status_code == 200, response.text
    source_id = response.json()["id"]

    page = client.get(f"/sources/{source_id}").text
    assert "2 tables, 240 rows. 4 fixes to review, 3 applied on upload. 3 things flagged." in page
    # The cleaning list is drawn by source.js from the issues embedded in the page.
    embedded = re.search(r'<script id="issues-data" type="application/json">(.*?)</script>', page, re.S).group(1)
    shown = json.loads(embedded)
    plain = [i["plain"] for i in shown]
    assert "1 row has a negative units sold (lowest: −5). Kept, but flagged." in plain
    assert any("looks like a copy of an earlier row" in p for p in plain)
    assert any("outside its 1–5 range (7)" in p for p in plain)
    dates = next(i for i in shown if i["column"] == "order_date")
    assert dates["plain"].startswith("Reads ") and {"before": "21/11/2026", "after": "21 Nov 2026"} in dates["examples"]

    src = sources.get(store, source_id)
    approve = [i["id"] for i in src.issues if (i.get("fix") or i.get("action")) and not i.get("flag_only")]
    saved = client.post(f"/api/sources/{source_id}/fixes", json={"approved": [i["id"] for i in src.issues]})
    assert saved.status_code == 200 and sorted(saved.json()["approved"]) == sorted(approve)

    preview = client.get(f"/api/sources/{source_id}/preview", params={"table": "demo_shop_orders"}).json()
    rows = [dict(zip(preview["columns"], r, strict=True)) for r in preview["rows"]]
    assert preview["total"] == 180
    assert all(r["order_date"][:4] == "2026" and r["order_date"][4] == "-" for r in rows)  # every format read as a date
    assert {r["city"] for r in rows} <= {"Delhi", "Mumbai", "Bengaluru", "Chennai", "Pune", "Kolkata"}
    raw = client.get(f"/api/sources/{source_id}/preview", params={"table": "demo_shop_orders", "raw": "1"}).json()
    assert any(r[raw["columns"].index("city")] != r[raw["columns"].index("city")].strip().title() for r in raw["rows"])
