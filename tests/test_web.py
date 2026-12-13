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
    assert home.status_code == 200 and "What do you want to know?" in home.text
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
    assert [e["type"] for e in events] == ["start", "step", "query", "answer", "done", "left"]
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
