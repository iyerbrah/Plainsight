"""Take the analysis home: the notebook export re-runs every step, and the PDF report holds the findings."""
import io
import json
import zipfile
from types import SimpleNamespace

import duckdb
import nbformat
import pytest
from fastapi.testclient import TestClient

import engine
import export
from agent import rows_of
from limits import Limiter
from store import Store
from web import main


@pytest.fixture
def client(monkeypatch, tmp_path):
    store = Store(tmp_path / "web.db")
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "limiter", Limiter(store, per_hour=10, daily_usd=2))
    return TestClient(main.app)


def query_event(qid, sql, purpose, title=None, t_ms=0, path=None):
    """A query event as the agent stores it, with the real result from the data."""
    df = engine.run(sql, path=path)
    event = {"type": "query", "id": qid, "sql": sql, "purpose": purpose, "ms": 3, "t_ms": t_ms,
             "columns": [str(c) for c in df.columns], "rows": rows_of(df, 200)}
    return event | ({"title": title} if title else {})


def chart_event(spec):
    """A chart event as the agent emits it now: the kind in chart_type, the spec nested and flattened."""
    return spec | {"type": "chart", "chart_type": spec["type"], "chart": spec, "t_ms": 50}


def save(store, run_id, question, events, parent_id=None, status="answered", source_id="olist"):
    store.save_run({"id": run_id, "created": 1_765_000_000, "source_id": source_id, "parent_id": parent_id,
                    "question": question, "model": "fake", "status": status, "events": events})


# An old stored run: no titles, no python, charts without inline data.
OLD_SQL = ("SELECT date_trunc('month', order_purchase_timestamp)::DATE AS month, count(*) AS orders "
           "FROM orders WHERE order_purchase_timestamp >= '2018-01-01' GROUP BY 1 ORDER BY 1")
CATEGORY_SQL = """
WITH revenue AS (
  SELECT coalesce(t.product_category_name_english, p.product_category_name) AS category,
         sum(oi.price) AS revenue, count(DISTINCT oi.order_id) AS orders
  FROM order_items oi
  JOIN products p USING (product_id)
  LEFT JOIN product_category_name_translation t ON t.product_category_name = p.product_category_name
  GROUP BY 1
)
SELECT category, revenue, orders FROM revenue ORDER BY revenue DESC LIMIT 8
"""
STATE_SQL = ("SELECT c.customer_state AS state, o.order_status AS status, count(*) AS orders FROM orders o "
             "JOIN customers c ON c.customer_id = o.customer_id WHERE c.customer_state IN ('SP', 'RJ', 'MG') "
             "AND o.order_status IN ('delivered', 'canceled') GROUP BY ALL ORDER BY 1, 2")
PYTHON = """share = q1.assign(share=q1["revenue"] / q1["revenue"].sum())
print(f"{len(share)} categories")
result = share[["category", "share"]]"""


def build_thread(store):
    """Four runs in one thread: an old-style answer, a new-style answer, a clarify, an error."""
    old = query_event("q1", OLD_SQL, "orders per month in 2018", t_ms=10)
    save(store, "r_old", "How many orders per month in 2018?", [
        {"type": "start", "t_ms": 0}, old,
        {"type": "line", "query_id": "q1", "x": "month", "y": ["orders"], "series": None,  # as old runs stored it
         "title": "Orders per month", "t_ms": 20},
        {"type": "answer", "summary": "Orders peaked in March 2018.", "answer_query_id": "q1",
         "claims": [{"text": "7,211 orders", "query_id": "q1", "status": "checked"},
                    {"text": "a peak", "query_id": "q1", "status": "no numbers"}],
         "assumptions": [], "caveats": [], "t_ms": 30,
         "chart": {"query_id": "q1", "type": "line", "x": "month", "y": ["orders"], "series": None,
                   "title": "Orders per month"}},
        {"type": "done", "status": "answered"}])

    q1 = query_event("q1", CATEGORY_SQL, "revenue by category", "revenue by category", t_ms=10)
    q2 = query_event("q2", STATE_SQL, "orders by state and status", "orders by state", t_ms=20)
    q3 = query_event("q3", "SELECT count(*) AS orders FROM orders", "count orders", "order count", t_ms=30)
    py = {"type": "python", "id": "p1", "title": "category share", "purpose": "each category's share of revenue",
          "code": PYTHON, "inputs": ["q1"], "stdout": "8 categories\n", "ms": 4, "error": None, "t_ms": 40,
          "result": {"columns": ["category", "share"], "rows": [["x", 0.5]]}}
    charts = [
        {"type": "bar", "query_id": "q1", "x": "category", "y": ["revenue"], "series": None, "auto": False,
         "title": "Revenue by category", "x_title": "Category", "y_title": "Revenue (BRL)",
         "data": {"columns": q1["columns"], "rows": q1["rows"]}},
        {"type": "stacked_bar", "query_id": "q2", "x": "state", "y": ["orders"], "series": "status", "auto": True,
         "title": "Orders by state", "x_title": "State", "y_title": "Orders",
         "data": {"columns": q2["columns"], "rows": q2["rows"]}},
        {"type": "scatter", "query_id": "q1", "x": "orders", "y": ["revenue"], "series": None, "auto": True,
         "title": "Orders vs revenue", "x_title": "Orders", "y_title": "Revenue",
         "data": {"columns": q1["columns"], "rows": q1["rows"]}},
        {"type": "kpi", "query_id": "q3", "x": None, "y": ["orders"], "series": None, "auto": True,
         "title": "Orders", "data": {"columns": ["label", "value"], "rows": [["Orders", 99441]]}},
        {"type": "histogram", "query_id": "q1", "x": "revenue", "y": [], "series": None, "auto": True,
         "title": "Revenue spread", "x_title": "Revenue", "y_title": "Categories",
         "data": {"columns": ["bin", "count"], "rows": [["0-500k", 3], ["500k-1M", 4], ["1M+", 1]]}},
        {"type": "bar", "python_id": "p1", "x": "category", "y": ["share"], "series": None, "auto": False,
         "title": "Share of revenue", "data": py["result"]},
        {"type": "line", "query_id": "q9", "x": "a", "y": ["b"], "series": None, "auto": True,
         "title": "From inline data only", "data": {"columns": ["a", "b"], "rows": [[1, 2], [2, 3]]}},
    ]
    answer = {"type": "answer", "title": "Health & beauty leads revenue",
              "summary": "Health & beauty brings in the most revenue: 1,258,681 BRL.", "answer_query_id": "q1",
              "claims": [{"text": "1,258,681 BRL", "query_id": "q1", "status": "checked"},
                         {"text": "about a tenth", "query_id": "p1", "status": "unchecked"}],
              "assumptions": ["Revenue is the item price, without freight."],
              "caveats": ["Categories without an English name keep their Portuguese name."],
              "charts": charts, "chart": charts[0], "t_ms": 60}
    save(store, "r_new", "Which categories bring in the most revenue?",
         [{"type": "start", "t_ms": 0}, q1, q2, q3, py, *[chart_event(c) for c in charts], answer,
          {"type": "done", "status": "answered"}], parent_id="r_old")

    save(store, "r_clarify", "And by region?", [
        {"type": "start", "t_ms": 0},
        {"type": "clarify", "question": "Which regions do you mean?", "options": ["States", "Cities"]},
        {"type": "done", "status": "clarify"}], parent_id="r_new", status="clarify")

    failed = {"type": "query", "id": "q1", "sql": "SELECT nope FROM orders", "purpose": "a broken query",
              "error": "Binder Error: column nope not found", "ms": 1, "t_ms": 5}
    bad_py = {"type": "python", "id": "p1", "title": "broken step", "purpose": "fails", "code": "result = 1 / 0",
              "inputs": [], "stdout": "", "result": None, "ms": 1, "error": "ZeroDivisionError", "t_ms": 8}
    ok = query_event("q2", "SELECT order_status, count(*) AS n FROM \"orders\" GROUP BY 1 ORDER BY 2 DESC",
                     "orders by status", t_ms=10)
    save(store, "r_error", "States, please", [
        {"type": "start", "t_ms": 0}, failed, bad_py, ok,
        {"type": "error", "message": "The model could not be reached or failed. Please try again."},
        {"type": "done", "status": "error"}], parent_id="r_clarify", status="error")


def unzip(data: bytes, folder):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        z.extractall(folder)
        return z.namelist()


def test_notebook_export_runs_end_to_end(client, tmp_path):
    from nbclient import NotebookClient

    build_thread(main.store)
    response = client.get("/r/r_error/notebook")
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    assert len(response.content) < export.MAX_ZIP_BYTES
    names = unzip(response.content, tmp_path / "out")
    assert {"analysis.ipynb", "README.txt"} <= set(names)
    data_files = sorted(n for n in names if n.startswith("data/"))
    assert data_files == ["data/customers.parquet", "data/order_items.parquet", "data/orders.parquet",
                          "data/product_category_name_translation.parquet", "data/products.parquet"]
    # Only the columns the SQL uses are copied.
    cols = duckdb.sql(f"DESCRIBE SELECT * FROM read_parquet('{tmp_path / 'out/data/products.parquet'}')").fetchall()
    assert [c[0] for c in cols] == ["product_id", "product_category_name"]

    nb = nbformat.read(tmp_path / "out" / "analysis.ipynb", as_version=4)
    first = nb.cells[0].source
    assert "How many orders per month in 2018?" in first and "Not every question has an answer" in first
    assert "clarifying question" in first and "error" in first
    sources_ = "\n".join(c.source for c in nb.cells)
    assert "### Query 1 · revenue by category" in sources_ and "### Python 1 · category share" in sources_
    assert "This step failed in the original run" in sources_ and "SELECT nope FROM orders" in sources_
    assert "1,258,681 BRL (checked, Query 1 · revenue by category)" in sources_
    assert "Which regions do you mean?" in sources_

    NotebookClient(nb, kernel_name="python3", timeout=120,
                   resources={"metadata": {"path": str(tmp_path / "out")}}).execute()
    errors = [o for c in nb.cells if c.cell_type == "code" for o in c.get("outputs", []) if o.output_type == "error"]
    assert errors == []
    images = [o for c in nb.cells if c.cell_type == "code" for o in c.get("outputs", [])
              if "image/png" in o.get("data", {})]
    assert len(images) == 8  # one old line chart + seven new charts
    # The Python step ran on the re-run query and printed what it printed in the app.
    stdout = "".join(o.get("text", "") for c in nb.cells for o in c.get("outputs", []) if o.output_type == "stream")
    assert "8 categories" in stdout


def test_pdf_report(client):
    build_thread(main.store)
    response = client.get("/r/r_error/report.pdf")
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    assert response.content.startswith(b"%PDF")
    assert len(response.content) > 20_000  # charts are in it
    written: list[str] = []
    export.report_pdf(main.store, "r_error", text_out=written)
    text = "\n".join(written)
    for phrase in ["Which categories bring in the most revenue?", "How many orders per month in 2018?",
                   "1 of 2 numbers checked", "Revenue is the item price", "Which regions do you mean?",
                   "Appendix", "SELECT nope FROM orders"]:
        assert phrase in text, phrase


def test_old_runs_export(client, tmp_path):
    build_thread(main.store)
    pdf = client.get("/r/r_old/report.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    nb_zip = client.get("/r/r_old/notebook")
    assert nb_zip.status_code == 200
    names = unzip(nb_zip.content, tmp_path / "old")
    assert names.count("data/orders.parquet") == 1 and "data/products.parquet" not in names
    nb = json.loads((tmp_path / "old" / "analysis.ipynb").read_text())
    code = "\n".join("".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code")
    assert "q1 = con.sql(" in code and "draw_chart({'type': 'line'" in code


def test_unknown_runs_404(client):
    assert client.get("/r/nope/notebook").status_code == 404
    assert client.get("/r/nope/report.pdf").status_code == 404


def test_expired_upload_still_has_a_pdf(client):
    save(main.store, "r_gone", "What sold?", [
        {"type": "query", "id": "q1", "sql": "SELECT 1 AS x", "purpose": "one", "columns": ["x"], "rows": [[1]]},
        {"type": "answer", "summary": "One.", "claims": []}], source_id="expired-upload")
    assert client.get("/r/r_gone/notebook").status_code == 410
    assert client.get("/r/r_gone/report.pdf").status_code == 200


def test_odd_table_and_column_names_are_quoted(tmp_path, monkeypatch):
    db = tmp_path / "odd.duckdb"
    con = duckdb.connect(str(db))
    con.execute('CREATE TABLE "my ""odd"" table" ("unit price" DOUBLE, "Région" VARCHAR, extra INTEGER)')
    con.execute("""INSERT INTO "my ""odd"" table" VALUES (1.5, 'Nord', 1), (2.5, 'Sud', 2), (4, 'Nord', 3)""")
    con.close()
    sql = 'SELECT "Région", sum("unit price") AS revenue FROM "my ""odd"" table" GROUP BY 1 ORDER BY 1'
    store = Store(tmp_path / "s.db")
    q = query_event("q1", sql, "revenue by region", "revenue by region", path=db)
    save(store, "odd", 'Revenue by "région"?', [q, {"type": "answer", "summary": "Nord: 5.5.", "claims": []}],
         source_id="odd")
    src = SimpleNamespace(path=db, name="odd.csv", example=False)
    data = export.notebook_zip(store, "odd", lambda _id: src)
    unzip(data, tmp_path / "nb")
    files = list((tmp_path / "nb" / "data").iterdir())
    assert [f.name for f in files] == ["my_odd_table.parquet"]
    assert [c[0] for c in duckdb.sql(f"DESCRIBE SELECT * FROM read_parquet('{files[0]}')").fetchall()] == [
        "unit price", "Région"]
    scope = run_cells(tmp_path / "nb", monkeypatch)
    assert scope["q1"].to_dict("records") == [{"Région": "Nord", "revenue": 5.5}, {"Région": "Sud", "revenue": 2.5}]


def test_tables_used():
    available = {"orders": ["order_id", "customer_id", "status"], "Items": ["order_id", "price", "qty"],
                 "unused": ["a"]}
    assert export.tables_used(["SELECT count(*) FROM orders"], available) == {"orders": ["order_id"]}
    assert export.tables_used(["SELECT o.status, sum(i.price) FROM orders o JOIN items i USING (order_id) GROUP BY 1"],
                              available) == {"orders": ["order_id", "status"], "Items": ["order_id", "price"]}
    assert export.tables_used(["WITH orders AS (SELECT * FROM items) SELECT * FROM orders"], available) == {
        "Items": ["order_id", "price", "qty"]}


def run_cells(nb_folder, monkeypatch) -> dict:
    """Run a notebook's code cells in order, in this process, from the notebook's folder."""
    nb = nbformat.read(nb_folder / "analysis.ipynb", as_version=4)
    monkeypatch.chdir(nb_folder)
    scope: dict = {}
    for cell in nb.cells:
        if cell.cell_type == "code":
            exec(cell.source, scope)  # noqa: S102 (the notebook we just built)
    return scope


def test_upload_exports_its_cleaned_tables(tmp_state, tmp_path, monkeypatch):
    import sources

    store = Store()
    src = sources.ingest(store, [("My Sales.csv", b'order id,Amount\n1,"R$ 1.234,50"\n2,N/A\n3,10\n')])
    src = sources.apply_fixes(store, src, [i["id"] for i in src.issues if i.get("fix") or i.get("action")])
    sql = "SELECT sum(amount) AS total FROM my_sales"
    save(store, "u1", "Total sales?", [query_event("q1", sql, "total sales", path=src.path),
                                       {"type": "answer", "summary": "1,244.50 in total.", "claims": []}],
         source_id=src.id)
    unzip(export.notebook_zip(store, "u1", lambda i: sources.get(store, i)), tmp_path / "nb")
    assert sorted(p.name for p in (tmp_path / "nb" / "data").iterdir()) == ["my_sales.parquet"]
    assert "cleaned version of your upload" in (tmp_path / "nb" / "README.txt").read_text()
    scope = run_cells(tmp_path / "nb", monkeypatch)
    assert float(scope["q1"]["total"][0]) == 1244.5  # the cleaned number, not the raw text


def test_python_steps_get_the_stats_helpers(tmp_path, monkeypatch):
    """Like the app's sandbox, a step can call the stats.py helpers by bare name; stats.py ships in the zip."""
    from nbclient import NotebookClient

    root = tmp_path / "repo"
    root.mkdir()
    (root / "stats.py").write_text("def doubled(df, col):\n    return {'total': float(df[col].sum() * 2)}\n\n\n"
                                   "def _private():\n    pass\n")
    monkeypatch.setattr(export, "ROOT", root)
    store = Store(tmp_path / "s.db")
    q = query_event("q1", "SELECT order_status, count(*) AS n FROM orders GROUP BY 1", "orders by status")
    py = {"type": "python", "id": "p1", "title": "doubled", "purpose": "double it", "inputs": ["q1"],
          "code": "result = doubled(q1, 'n')\nprint(scipy.stats.norm.cdf(0))", "error": None, "t_ms": 5,
          "result": {"columns": ["name", "value"], "rows": [["total", 198882.0]]}}
    chart = {"type": "kpi", "python_id": "p1", "x": None, "y": ["value"], "title": "Doubled"}
    save(store, "s1", "Double the orders?", [q, py, chart_event(chart),
                                             {"type": "answer", "summary": "198,882.", "claims": [], "charts": [chart]}])
    names = unzip(export.notebook_zip(store, "s1", lambda _id: main.get_source("olist")), tmp_path / "nb")
    assert "stats.py" in names
    nb = nbformat.read(tmp_path / "nb" / "analysis.ipynb", as_version=4)
    assert "from stats import doubled\n" in nb.cells[2].source + "\n"
    NotebookClient(nb, kernel_name="python3", timeout=120, resources={"metadata": {"path": str(tmp_path / "nb")}}).execute()
    outputs = [o for c in nb.cells if c.cell_type == "code" for o in c.get("outputs", [])]
    assert [o for o in outputs if o.output_type == "error"] == []
    assert "0.5" in "".join(o.get("text", "") for o in outputs if o.output_type == "stream")
    p1 = next(c for c in nb.cells if c.cell_type == "code" and "p1 = as_frame(result)" in c.source)
    assert "198882" in json.dumps(p1.outputs)


def test_capped_results_stay_capped(tmp_path, monkeypatch):
    """A query the app cut at 1,000 rows is cut the same way, so a Python step on it gives the same numbers."""
    import agent

    assert export.MAX_ROWS == engine.MAX_ROWS
    store = Store(tmp_path / "s.db")
    sql = "SELECT order_id FROM orders ORDER BY order_id"
    q = query_event("q1", sql, "every order")
    q["diagnostics"] = agent.diagnostics(engine.run(sql), sql)
    small = query_event("q2", "SELECT count(*) AS n FROM orders", "count")
    small["diagnostics"] = {"row_count": 1, "truncated": False}
    save(store, "c1", "All orders?", [q, small, {"type": "answer", "summary": "Many.", "claims": []}])
    unzip(export.notebook_zip(store, "c1", lambda _id: main.get_source("olist")), tmp_path / "nb")
    scope = run_cells(tmp_path / "nb", monkeypatch)
    assert len(scope["q1"]) == 1000 and scope["q1"]["order_id"].iloc[0] == q["rows"][0][0]
    assert scope["q2"]["n"][0] == 99441


def test_exports_have_their_own_hourly_limit_and_leave_no_files(client, monkeypatch):
    from store import state_dir
    from web import export_routes

    monkeypatch.setattr(export_routes, "EXPORTS_PER_HOUR", 2)
    build_thread(main.store)
    assert client.get("/r/r_old/notebook").status_code == 200
    assert client.get("/r/r_old/report.pdf").status_code == 200
    third = client.get("/r/r_old/notebook")
    assert third.status_code == 429 and "exports an hour" in third.json()["error"]
    assert client.get("/r/nope/notebook").status_code == 404  # unknown runs don't use up the limit
    assert main.limiter.left("testclient") == 10  # asks are counted apart
    assert list(state_dir().glob("notebook-*.zip")) == [] and list(state_dir().glob("export-[!c]*")) == []


def test_exports_are_built_two_at_a_time(client):
    from web import export_routes

    build_thread(main.store)
    assert export_routes.BUILDING.acquire(blocking=False) and export_routes.BUILDING.acquire(blocking=False)
    try:
        for path in ("/r/r_old/notebook", "/r/r_old/report.pdf"):
            busy = client.get(path)
            assert busy.status_code == 503 and busy.json()["error"] == "Exports are busy, try again in a minute."
    finally:
        export_routes.BUILDING.release()
        export_routes.BUILDING.release()
    assert client.get("/r/r_old/notebook").status_code == 200  # and a busy answer didn't use up the limit


def test_example_tables_are_cached_and_every_example_row_is_kept(client, tmp_path, tmp_state):
    from store import state_dir

    assert export.MAX_TABLE_ROWS >= 112_650  # order_items, the example's biggest table: notebooks match the app
    build_thread(main.store)
    first = client.get("/r/r_new/notebook").content
    cached = {p: p.stat().st_ino for p in (state_dir() / "export-cache").glob("*.parquet")}
    assert len(cached) == 5
    second = client.get("/r/r_new/notebook").content
    assert {p: p.stat().st_ino for p in (state_dir() / "export-cache").glob("*.parquet")} == cached
    names = unzip(second, tmp_path / "nb")
    assert sorted(names) == sorted(zipfile.ZipFile(io.BytesIO(first)).namelist())
    rows = duckdb.sql(f"SELECT count(*) FROM read_parquet('{tmp_path / 'nb/data/order_items.parquet'}')").fetchall()
    assert rows == [(112_650,)]
    assert "were cut" not in (tmp_path / "nb" / "README.txt").read_text()


def test_big_tables_are_cut_with_a_note(client, tmp_path, monkeypatch):
    monkeypatch.setattr(export, "MAX_TABLE_ROWS", 5000)
    build_thread(main.store)
    names = unzip(client.get("/r/r_old/notebook").content, tmp_path / "nb")
    assert "data/orders.parquet" in names
    rows = duckdb.sql(f"SELECT count(*) FROM read_parquet('{tmp_path / 'nb/data/orders.parquet'}')").fetchall()[0][0]
    assert rows == 5000
    readme = (tmp_path / "nb" / "README.txt").read_text()
    first = nbformat.read(tmp_path / "nb" / "analysis.ipynb", as_version=4).cells[0].source
    for text in (" ".join(readme.split()), first):
        assert "orders (5,000 of 99,441 rows)" in text and "may differ from the app's" in text
        assert "Brazilian E-Commerce Public Dataset by Olist" in text


def test_uploads_say_to_load_the_uploaded_file_when_cut():
    note = export.cut_note([{"table": "sales", "rows": 50_000, "total_rows": 80_000, "cut": True}], example=False)
    assert "sales (50,000 of 80,000 rows)" in note and "load the file you uploaded" in note
    assert export.cut_note([{"table": "sales", "rows": 10, "total_rows": 10, "cut": False}], example=False) is None


def test_the_cache_drops_old_files_past_its_size(tmp_path):
    import os
    import time

    for i, age in enumerate([7200, 5400, 10]):
        f = tmp_path / f"{i}.parquet"
        f.write_bytes(b"x" * 100)
        os.utime(f, (time.time() - age, time.time() - age))
    export.prune_cache(tmp_path, max_bytes=150)
    assert sorted(p.name for p in tmp_path.glob("*.parquet")) == ["2.parquet"]  # the fresh one stays, even over
