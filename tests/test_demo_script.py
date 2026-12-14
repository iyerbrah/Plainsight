"""The live demo, end to end and offline: a scripted model stands in for the real one, everything else is real.

  (a) upload the messy demo workbook; the cleaning page flags the negative units sold (lowest: −5)
  (b) ask "Do late deliveries cause worse reviews?" on the example: SQL, a t-test in Python, a chart, an answer
      with a caveat
  (c) follow up "And by state?": the earlier question and answer reach the model
  (d) download the thread as a notebook and run it with nbclient
"""
import io
import json
import re
import zipfile
from pathlib import Path

import nbformat
import pytest
from fastapi.testclient import TestClient

import agent
import models
from limits import Limiter
from store import Store
from web import main

DEMO_WORKBOOK = Path("bench/messy/demo_shop.xlsx")
QUESTION = "Do late deliveries cause worse reviews?"
FOLLOW_UP = "And by state?"

LATE_SQL = """SELECT o.order_id, r.review_score,
       o.order_delivered_customer_date > o.order_estimated_delivery_date AS late
FROM orders o JOIN order_reviews r USING (order_id)
WHERE o.order_status = 'delivered' AND o.order_delivered_customer_date IS NOT NULL"""
BY_DELIVERY_SQL = """SELECT CASE WHEN o.order_delivered_customer_date > o.order_estimated_delivery_date
            THEN 'late' ELSE 'on time' END AS delivery, round(avg(r.review_score), 2) AS avg_review
FROM orders o JOIN order_reviews r USING (order_id)
WHERE o.order_status = 'delivered' AND o.order_delivered_customer_date IS NOT NULL
GROUP BY 1 ORDER BY 1"""
BY_STATE_SQL = """SELECT c.customer_state AS state, round(avg(r.review_score), 2) AS avg_review
FROM orders o JOIN order_reviews r USING (order_id) JOIN customers c USING (customer_id)
WHERE o.order_status = 'delivered' AND o.order_delivered_customer_date > o.order_estimated_delivery_date
GROUP BY 1 ORDER BY 2 LIMIT 10"""

FIRST_RUN = [
    [("run_sql", {"sql": LATE_SQL, "purpose": "each delivered order's review and whether it was late",
                  "title": "reviews and lateness"})],
    [("run_python", {"code": "result = ttest(q1, 'review_score', 'late')", "inputs": ["q1"],
                     "purpose": "compare review scores of late and on-time orders", "title": "t-test on reviews"})],
    [("run_sql", {"sql": BY_DELIVERY_SQL, "purpose": "average review, late vs on time", "title": "reviews by delivery"})],
    [("chart", {"query_id": "q2", "type": "bar", "x": "delivery", "y": ["avg_review"],
                "title": "Average review by delivery", "x_title": "Delivery", "y_title": "Average review (stars)"})],
    [("final_answer", {"title": "Late deliveries go with lower reviews",
                       "summary": "Late deliveries get lower reviews than on-time ones (Welch's t-test).",
                       "answer_query_id": "q2",
                       "claims": [{"text": "lower reviews", "query_id": "q2"}],
                       "assumptions": ["Late means delivered after the estimated date."],
                       "caveats": ["This shows a link, not a cause."]})],
]
SECOND_RUN = [
    [("run_sql", {"sql": BY_STATE_SQL, "purpose": "average review of late orders by state",
                  "title": "late reviews by state"})],
    [("final_answer", {"summary": "Late orders get the lowest reviews in a handful of states.",
                       "answer_query_id": "q1", "claims": [], "caveats": ["States with few orders swing more."]})],
]


@pytest.fixture
def client(monkeypatch, tmp_path):
    store = Store(tmp_path / "web.db")
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "limiter", Limiter(store, per_hour=10, daily_usd=2))
    return TestClient(main.app)


def needs_lane_1():
    """The analyst tools this demo uses. Skips, with the reason, until they're all in."""
    missing = [t for t in ("run_python", "chart", "final_answer") if t not in agent.TOOL_NAMES]
    if missing:
        pytest.skip(f"the agent doesn't have {', '.join(missing)} yet (Lane 1)")
    if not Path("stats.py").exists():
        pytest.skip("stats.py (Lane 1's t-test helper) isn't here yet")


def model_says(monkeypatch, scripted, *replies):
    fake = scripted(*replies)
    monkeypatch.setattr(models, "make_client", lambda model=None: fake)
    return fake


def events_of(response):
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def test_a_the_demo_workbook_is_flagged(client):
    if not DEMO_WORKBOOK.exists():
        pytest.skip("bench/messy/demo_shop.xlsx isn't here yet (Lane 2)")
    upload = client.post("/api/sources", files=[("files", (DEMO_WORKBOOK.name, DEMO_WORKBOOK.read_bytes(),
                                                           "application/octet-stream"))])
    assert upload.status_code == 200, upload.text
    page = client.get(upload.json()["url"])
    assert page.status_code == 200
    issues = json.loads(re.search(r'<script id="issues-data" type="application/json">(.*?)</script>', page.text,
                                  re.S).group(1))
    flag = next(i for i in issues if i["column"] == "units_sold" and i["kind"] == "impossible_value")
    assert flag["flag_only"] and "lowest: −5" in flag["plain"] and "Kept, but flagged" in flag["plain"]


def test_bcd_ask_follow_up_and_take_it_home(client, monkeypatch, scripted, tmp_path):
    needs_lane_1()
    from nbclient import NotebookClient

    # (b) the question: SQL, a t-test, a chart, an answer with a caveat
    model_says(monkeypatch, scripted, *FIRST_RUN)
    first = events_of(client.post("/api/runs", json={"question": QUESTION}))
    kinds = [e["type"] for e in first]
    assert "error" not in kinds, first
    python = next(e for e in first if e["type"] == "python")
    assert python["error"] is None and python["result"], python
    values = dict(python["result"]["rows"])
    assert values.get("test") == "Welch's t-test" and values["mean_a"] > values["mean_b"]  # on time > late
    chart = next(e for e in first if e["type"] == "chart")
    assert chart["query_id"] == "q2" and chart.get("chart_type", chart.get("type")) == "bar"
    answer = next(e for e in first if e["type"] == "answer")
    assert "This shows a link, not a cause." in answer["caveats"]
    run_id = first[0]["run_id"]
    assert main.store.get_run(run_id)["status"] == "answered"

    # (c) the follow-up: the model sees the earlier question and its answer
    fake = model_says(monkeypatch, scripted, *SECOND_RUN)
    second = events_of(client.post("/api/runs", json={"question": FOLLOW_UP, "parent_id": run_id}))
    assert [e for e in second if e["type"] == "answer"], second
    sent = json.dumps(fake.requests[0]["messages"], default=str)
    assert QUESTION in sent and "Late deliveries get lower reviews" in sent and FOLLOW_UP in sent
    follow_id = second[0]["run_id"]
    assert main.store.get_run(follow_id)["parent_id"] == run_id

    # (d) the whole thread as a notebook that runs
    response = client.get(f"/r/{follow_id}/notebook")
    assert response.status_code == 200
    folder = tmp_path / "notebook"
    with zipfile.ZipFile(io.BytesIO(response.content)) as z:
        z.extractall(folder)
        assert "stats.py" in z.namelist()
    nb = nbformat.read(folder / "analysis.ipynb", as_version=4)
    text = "\n".join(c.source for c in nb.cells)
    assert QUESTION in text and FOLLOW_UP in text and "ttest(q1, 'review_score', 'late')" in text
    NotebookClient(nb, kernel_name="python3", timeout=180, resources={"metadata": {"path": str(folder)}}).execute()
    outputs = [o for c in nb.cells if c.cell_type == "code" for o in c.get("outputs", [])]
    assert [o for o in outputs if o.output_type == "error"] == []
    assert sum("image/png" in o.get("data", {}) for o in outputs) >= 1
    assert client.get(f"/r/{follow_id}/report.pdf").content.startswith(b"%PDF")
