"""The website: pages render, /api/runs streams the agent's steps, runs are stored, shared and exported."""
import json
import re

import pytest
from fastapi.testclient import TestClient

import models
from limits import Limiter
from store import Store
from web import main


@pytest.fixture
def client(monkeypatch, tmp_path):
    store = Store(tmp_path / "web.db")
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "limiter", Limiter(store, per_hour=10, daily_usd=2))
    return TestClient(main.app)


def model_says(monkeypatch, scripted, *replies, cost=None):
    fake = scripted(*replies, cost=cost)
    monkeypatch.setattr(models, "make_client", lambda model=None: fake)
    return fake


def events_of(response):
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


COUNT = [("run_sql", {"sql": "SELECT count(*) AS orders FROM orders", "purpose": "count orders"})]
FINAL = [("final_answer", {"summary": "There are 99,441 orders.", "answer_query_id": "q1",
                           "claims": [{"text": "99,441 orders", "query_id": "q1"}]})]


def test_pages_render(client):
    home = client.get("/")
    assert home.status_code == 200 and "Ask a question about your data." in home.text
    assert "10 questions left" in home.text and "Olist marketplace (example)" in home.text
    for path in ["/scorecard", "/ops", "/upload"]:
        assert client.get(path).status_code == 200, path


def test_pages_have_link_preview_tags(client):
    for path, title in [("/", "Plainsight: a data analyst agent you can audit"), ("/scorecard", "Scorecard · Plainsight")]:
        page = client.get(path).text
        tags = dict(re.findall(r'<meta (?:property|name)="((?:og|twitter):[a-z:_]+)" content="([^"]*)"', page))
        assert tags["og:title"] == title
        assert tags["og:url"] == f"https://plainsight.ramiyer.tech{path}"
        assert tags["og:image"] == "https://plainsight.ramiyer.tech/static/og.png"


def test_health_shows_the_model(client):
    health = client.get("/healthz").json()
    assert health["status"] == "ok" and health["model"] == "deepseek/deepseek-v4-flash"
    assert "pinned_model" in health and "benchmarked_model" in health
    assert client.head("/").status_code == 200
    assert client.get("/nope").status_code == 404
    assert client.get("/api/nope").json() == {"error": "Not found."}


def test_run_streams_events_and_is_stored(client, monkeypatch, scripted):
    model_says(monkeypatch, scripted, COUNT, FINAL, cost=0.001)
    response = client.post("/api/runs", json={"question": "How many orders?"})
    assert response.status_code == 200 and response.headers["x-accel-buffering"] == "no"
    events = events_of(response)
    assert [e["type"] for e in events if e["type"] not in ("progress", "chart")] == [
        "start", "step", "query", "answer", "done", "left"]
    run_id = events[0]["run_id"]
    stored = main.store.get_run(run_id)
    assert stored["status"] == "answered" and stored["grounded"] == 1 and stored["cost_usd"] == pytest.approx(0.002)
    assert events[-1]["left"] == 9

    page = client.get(f"/r/{run_id}")
    assert page.status_code == 200 and "How many orders?" in page.text
    csv = client.get(f"/r/{run_id}/q1.csv")
    assert csv.status_code == 200 and csv.text.splitlines() == ["orders", "99441"]
    ops = client.get("/ops").text
    assert "How many orders?" in ops


def test_same_question_on_the_example_is_replayed_without_the_model(client, monkeypatch, scripted):
    fake = model_says(monkeypatch, scripted, COUNT, FINAL)
    client.post("/api/runs", json={"question": "How many orders?"})
    again = events_of(client.post("/api/runs", json={"question": "  how many orders? "}))
    assert again[0]["cached"] is True and len(fake.requests) == 2


def test_follow_up_sends_the_earlier_turn(client, monkeypatch, scripted):
    fake = model_says(monkeypatch, scripted, COUNT, FINAL, [("final_answer", {"summary": "ok", "claims": []})])
    first = events_of(client.post("/api/runs", json={"question": "How many orders?"}))[0]["run_id"]
    second = events_of(client.post("/api/runs", json={"question": "And by state?", "parent_id": first}))
    assert second[-2]["status"] == "answered"
    sent = fake.requests[-1]["messages"]
    assert sent[1]["content"] == "How many orders?" and "SELECT count(*)" in sent[2]["content"]
    assert main.store.get_run(second[0]["run_id"])["parent_id"] == first
    page = client.get(f"/r/{second[0]['run_id']}").text
    assert "How many orders?" in page and "And by state?" in page  # the whole conversation


def test_user_text_cannot_break_out_of_the_page_script(client, monkeypatch, scripted):
    model_says(monkeypatch, scripted, [("final_answer", {"summary": "</script><script>alert(1)</script>", "claims": []})])
    run_id = events_of(client.post("/api/runs", json={"question": "</script><b>x"}))[0]["run_id"]
    page = client.get(f"/r/{run_id}").text
    assert "</script><script>alert(1)" not in page and "</script><b>x" not in page


def test_limits(client, monkeypatch, scripted):
    monkeypatch.setattr(main, "limiter", Limiter(main.store, per_hour=1, daily_usd=2))
    model_says(monkeypatch, scripted, [("final_answer", {"summary": "a", "claims": []})])
    headers = {"X-Real-IP": "1.2.3.4"}
    assert client.post("/api/runs", json={"question": "One?"}, headers=headers).status_code == 200
    blocked = client.post("/api/runs", json={"question": "Two?"}, headers=headers)
    assert blocked.status_code == 429 and "this hour" in blocked.json()["error"]


def test_daily_spend_cap(client, monkeypatch, scripted):
    monkeypatch.setattr(main, "limiter", Limiter(main.store, per_hour=10, daily_usd=0.001))
    model_says(monkeypatch, scripted, COUNT, FINAL, cost=0.001)
    client.post("/api/runs", json={"question": "One?"})
    blocked = client.post("/api/runs", json={"question": "Two?"})
    assert blocked.status_code == 429 and "budget" in blocked.json()["error"]


def test_model_down_is_an_error_event_and_not_cached(client, monkeypatch):
    def broken(model=None):
        raise RuntimeError("no key")
    monkeypatch.setattr(models, "make_client", broken)
    events = events_of(client.post("/api/runs", json={"question": "Anything?"}))
    assert any(e["type"] == "error" for e in events)


def test_question_length_and_unknown_source(client):
    assert client.post("/api/runs", json={"question": "   "}).status_code == 422
    assert client.post("/api/runs", json={"question": "x" * 301}).status_code == 422
    assert client.post("/api/runs", json={"question": "q", "source_id": "nope"}).status_code == 404
    assert client.get("/r/nope").status_code == 404


def test_numbers_read_naturally():
    assert main.format_value(8.1) == "8.1"
    assert main.format_value(12.0) == "12"
    assert main.format_value(1234567.891) == "1,234,567.89"
    assert main.format_value(99441) == "99,441"


def test_scorecard_shows_agent_results(client, tmp_path, monkeypatch):
    import json

    from web import main, scores

    folder = tmp_path / "agent"
    folder.mkdir()
    summary = {"accuracy": 0.9, "n": 10, "passed": 9, "cost_usd": 0.002, "p50_ms": 4000, "p95_ms": 9000,
               "malformed_rate": 0.0}
    for p, acc in ((1, 0.9), (2, 0.8)):
        (folder / f"regression__m__p{p}.json").write_text(json.dumps(
            {"set": "regression", "model": "some/model", "pass": p, "summary": summary | {"accuracy": acc}}))
    (folder / "screen__m.json").write_text(json.dumps({"set": "screen", "model": "some/model", "summary": summary | {
        "cleared": True, "cost_per_item": 0.0002, "by_set": {"regression": {"passed": 9, "n": 10}}}}))
    headline = {"items": 10, "passes": 2, "accuracy": 0.85, "low": 0.8, "high": 0.9, "right_every_pass": 0.7,
                "exam_accuracy": 0.77, "cost_per_item": 0.0002, "cost_per_correct": 0.00024, "p95_ms": 9000}
    (folder / "final__m.json").write_text(json.dumps(
        {"model": "some/model", "overall": headline, "sets": {"regression": headline}}))
    real = scores.load_agent_runs
    monkeypatch.setattr(main.scores, "load_agent_runs", lambda: real(str(folder)))
    main.scorecard_data.cache_clear()
    try:
        page = client.get("/scorecard").text
    finally:
        main.scorecard_data.cache_clear()
    assert "some/model" in page and "80%–90%" in page and "85%" in page
    assert "Choosing the model" in page and "9 of 10" in page
    assert "is not the model measured here" in page
    assert "Right in every pass" in page and "70%" in page and "77%" in page  # the headline figures
    assert "10 questions × 2 passes" in page


def test_home_is_the_workbench(client):
    page = client.get("/").text
    assert 'href="/how"' in page and "How it's built" in page and "Under the hood" in page
    assert "Demo: uploads are deleted after 24 hours." in page and "portfolio demo" not in page
    assert "Olist" in page  # the data credit stays
    assert 'id="rail"' in page and 'id="receipts"' in page and 'id="stream"' in page
    assert "order_items" in page and "/static/charts.js" in page
    assert page.count('class="chip" data-question') == 4  # three or four example questions, not five


def test_shared_run_continues_the_thread(client, monkeypatch, scripted):
    model_says(monkeypatch, scripted, COUNT, FINAL)
    run_id = events_of(client.post("/api/runs", json={"question": "How many orders?"}))[0]["run_id"]
    page = client.get(f"/r/{run_id}").text
    assert f'data-parent="{run_id}"' in page and 'id="stored-runs"' in page
    assert 'id="empty"' not in page  # a shared run opens on its answer, not the empty notebook


def test_chart_kit_serves_both_names(client):
    kit = client.get("/static/charts.js")
    assert kit.status_code == 200
    assert "window.PlainsightCharts" in kit.text and "window.PlainCharts" in kit.text  # replay.js uses the first
