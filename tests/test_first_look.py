"""First look after upload: one scripted agent run, 3-5 grounded insight cards, cached per source."""
import json

import pytest
from fastapi.testclient import TestClient

import firstlook
import models
import sources
from limits import Limiter
from store import Store
from web import main

STATES = "SELECT customer_state, count(*) AS customers FROM customers GROUP BY 1 ORDER BY 2 DESC LIMIT 5"
MONTHS = ("SELECT date_trunc('month', order_purchase_timestamp) AS month, count(*) AS orders FROM orders "
          "WHERE order_purchase_timestamp < '2018-09-01' GROUP BY 1 ORDER BY 1")
TOTAL = "SELECT count(*) AS orders FROM orders"
INSIGHTS = [("final_insights", {"insights": [
    {"title": "São Paulo dominates", "text": "SP has 41,746 customers.", "query_id": "q1",
     "claims": [{"text": "SP has 41,746 customers.", "query_id": "q1", "column": "customers", "row": "SP"}],
     "followup": "How do SP orders compare on delivery time?"},
    {"title": "Orders grew through 2017", "text": "Orders peaked in November 2017 at 7,544.", "query_id": "q2",
     "chart": {"type": "line", "x": "month", "y": ["orders"]}, "followup": "Why did November 2017 jump?"},
    {"title": "About 99k orders", "text": "There are 99,441 orders.", "query_id": "q3",
     "claims": [{"text": "There are 99,441 orders.", "query_id": "q3"}]},
    {"title": "Wrong cell", "text": "SP has 12,852 customers.", "query_id": "q1",
     "claims": [{"text": "SP has 12,852 customers.", "query_id": "q1"}]},
]})]


def script(scripted):
    return scripted([("run_sql", {"sql": STATES, "purpose": "customers by state"})],
                    [("run_sql", {"sql": MONTHS, "purpose": "orders per month"})],
                    [("run_sql", {"sql": TOTAL, "purpose": "total orders"})], INSIGHTS)


def test_first_look_returns_grounded_insights_with_charts(scripted):
    events = []
    out = firstlook.run_first_look(sources.example_source(), emit=events.append, client=script(scripted),
                                   profile={"tables": {"orders": {"rows": 1, "columns": []}}})
    insights = [e for e in events if e["type"] == "insight"]
    assert len(insights) == 4 == len(out["insights"])
    sp, months, total, wrong = out["insights"]
    assert sp["chart"]["type"] == "bar" and sp["chart"]["auto"] is True and sp["claims"][0]["status"] == "checked"
    assert months["chart"]["type"] == "line" and months["chart"]["auto"] is False
    assert months["claims"][0]["status"] == "checked" and months["followup"].startswith("Why")
    assert total["chart"]["type"] == "kpi"
    assert wrong["claims"][0]["status"] == "unmatched"  # 12,852 is RJ's count, not SP's
    assert [e["type"] for e in events][0] == "start" and events[-1]["type"] == "done"


@pytest.fixture
def client(monkeypatch, tmp_path):
    store = Store(tmp_path / "web.db")
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "limiter", Limiter(store, per_hour=10, daily_usd=2))
    return TestClient(main.app)


def test_first_look_endpoint_streams_then_serves_the_cache(client, monkeypatch, scripted):
    fake = script(scripted)
    monkeypatch.setattr(models, "make_client", lambda model=None: fake)
    assert client.get("/api/sources/olist/first-look").status_code == 404
    response = client.post("/api/sources/olist/first-look")
    events = [json.loads(line) for line in response.text.splitlines() if line.strip()]
    kinds = [e["type"] for e in events]
    assert kinds[0] == "progress" and "start" in kinds and kinds.count("insight") == 4 and kinds[-1] == "done"
    cached = client.get("/api/sources/olist/first-look").json()
    assert len(cached["insights"]) == 4 and cached["insights"][0]["title"] == "São Paulo dominates"
    again = [json.loads(line) for line in client.post("/api/sources/olist/first-look").text.splitlines()]
    assert [e["type"] for e in again].count("insight") == 4 and again[0]["cached"] is True
    assert not fake.replies  # the second call used no model
    assert main.store.spent_today() > 0  # it counts against the same spend cap
    assert client.post("/api/sources/nope/first-look").status_code == 404
