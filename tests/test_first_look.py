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
    assert len(insights) == 3 == len(out["insights"])  # the card whose number didn't match is set aside, not shown
    sp, months, total = out["insights"]
    assert sp["chart"]["type"] == "bar" and sp["chart"]["auto"] is True and sp["claims"][0]["status"] == "checked"
    assert months["chart"]["type"] == "line" and months["chart"]["auto"] is False
    assert months["claims"][0]["status"] == "checked" and months["followup"].startswith("Why")
    assert total["chart"]["type"] == "kpi"
    assert len(out["set_aside"]) == 1  # 12,852 is RJ's count, not SP's
    assert any(e["type"] == "progress" and e["text"].startswith("Set aside 1 finding") for e in events)
    assert [e["type"] for e in events][0] == "start" and events[-1]["type"] == "done"


@pytest.fixture
def client(monkeypatch, tmp_path):
    store = Store(tmp_path / "web.db")
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "limiter", Limiter(store, per_hour=10, daily_usd=2))
    return TestClient(main.app)


def upload_like(monkeypatch):
    """The example's tables standing in for an upload, so the scripted queries run."""
    import dataclasses

    up = dataclasses.replace(sources.example_source(), id="up1", example=False, notes="Some notes.")
    real = main.get_source
    monkeypatch.setattr(main, "get_source", lambda sid: up if sid == "up1" else real(sid))
    return up


def test_first_look_endpoint_streams_then_serves_the_cache(client, monkeypatch, scripted):
    upload_like(monkeypatch)
    fake = script(scripted)
    monkeypatch.setattr(models, "make_client", lambda model=None: fake)
    assert client.get("/api/sources/up1/first-look").status_code == 404
    response = client.post("/api/sources/up1/first-look")
    events = [json.loads(line) for line in response.text.splitlines() if line.strip()]
    kinds = [e["type"] for e in events]
    assert kinds[0] == "progress" and "start" in kinds and kinds.count("insight") == 3 and kinds[-1] == "done"
    cached = client.get("/api/sources/up1/first-look").json()
    assert len(cached["insights"]) == 3 and cached["insights"][0]["title"] == "São Paulo dominates"
    again = [json.loads(line) for line in client.post("/api/sources/up1/first-look").text.splitlines()]
    assert [e["type"] for e in again].count("insight") == 3 and again[0]["cached"] is True
    assert not fake.replies  # the second call used no model
    assert main.store.spent_today() > 0  # it counts against the same spend cap
    assert client.post("/api/sources/nope/first-look").status_code == 404


def test_a_second_caller_waits_for_the_running_first_look(client, monkeypatch):
    import threading

    upload_like(monkeypatch)
    running = threading.Event()
    main.FIRST_LOOKS_RUNNING["up1"] = running
    try:
        def finish():
            main.store.save_first_look("up1", [{"title": "Stored", "text": "x", "chart": None, "query_id": "q1",
                                                "claims": [], "followup": ""}])
            running.set()
        threading.Timer(0.2, finish).start()
        events = [json.loads(line) for line in client.post("/api/sources/up1/first-look").text.splitlines()]
    finally:
        main.FIRST_LOOKS_RUNNING.pop("up1", None)
    assert [e["type"] for e in events] == ["progress", "start", "insight", "done"]
    assert events[2]["title"] == "Stored" and main.store.spent_today() == 0  # no second paid run


def test_the_example_first_look_comes_from_the_committed_file(client, monkeypatch, tmp_path):
    monkeypatch.setattr(firstlook, "EXAMPLE_FILE", str(tmp_path / "none.json"))
    assert client.post("/api/sources/olist/first-look").status_code == 404  # never a paid run on the example
    path = tmp_path / "example.json"
    path.write_text(json.dumps({"insights": [{"title": "Precomputed"}]}))
    monkeypatch.setattr(firstlook, "EXAMPLE_FILE", str(path))
    assert client.get("/api/sources/olist/first-look").json()["insights"][0]["title"] == "Precomputed"
    events = [json.loads(line) for line in client.post("/api/sources/olist/first-look").text.splitlines()]
    assert [e["type"] for e in events] == ["start", "insight", "done"]
