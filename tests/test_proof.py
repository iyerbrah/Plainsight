"""The proof pages: the Scorecard's bars and misses, "How it's built", and the recorded replay."""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from web import main, scores

ROOT = Path(__file__).resolve().parent.parent


def client():
    return TestClient(main.app)


def write_agent_results(folder: Path):
    """Two passes of one set where one item is wrong both times and one only once, plus the choice and final."""
    folder.mkdir()
    summary = {"accuracy": 0.5, "n": 2, "passed": 1, "cost_usd": 0.001, "p50_ms": 1000, "p95_ms": 2000}
    wrong_run = {
        "status": "answered", "summary": "Bed bath table sold 10,953 items.", "answer_query_id": "q1",
        "assumptions": ["Delivered orders only."],
        "claims_text": [{"text": "bed_bath_table sold 10,953 items", "query_id": "q1", "status": "checked"},
                        {"text": "about 11k in all", "query_id": "q1", "status": "unmatched"}],
        "guard_log": [{"query_id": "q1", "sql": "SELECT 1 AS <b>x</b>", "allowed": True}],
    }
    for p in (1, 2):
        items = [
            {"id": "m02", "set": "regression", "question": "Which category has the most items sold?",
             "correct": False, "runs": [wrong_run]},
            {"id": "e01", "set": "regression", "question": "How many orders?", "correct": p == 1,
             "runs": [wrong_run]},
        ]
        (folder / f"regression__some-model__p{p}.json").write_text(json.dumps(
            {"set": "regression", "model": "some/model", "pass": p, "summary": summary, "items": items}))
    (folder / "screen_choice.json").write_text(json.dumps({
        "model": "some/model", "accuracy": 0.85, "bar": {"regression": 0.9, "adversarial": 1.0},
        "rescored": "2026-12-14", "as_run": {"model": None, "best_accuracy": 0.7}}))
    overall = {"items": 2, "passes": 2, "accuracy": 0.75, "right_every_pass": 0.5, "exam_accuracy": 0.5,
               "cost_per_correct": 0.001, "p95_ms": 2000}
    (folder / "final__some-model.json").write_text(json.dumps({
        "model": "some/model", "overall": overall,
        "sets": {"regression": overall | {"accuracy": 0.95}, "adversarial": overall | {"accuracy": 0.9091}}}))


def test_bars_compare_the_fixed_bar_with_the_final_passes(tmp_path):
    folder = tmp_path / "agent"
    write_agent_results(folder)
    agent = scores.load_agent_runs(str(folder))
    bars = agent["bars"]
    assert [(r["key"], r["met"]) for r in bars["rows"]] == [("regression", True), ("adversarial", False)]
    assert bars["as_run_model"] is None and bars["as_run_best"] == 0.7 and bars["has_as_run"]
    assert [r["key"] for r in bars["missed"]] == ["adversarial"]


def test_failures_split_always_from_sometimes_with_a_trace(tmp_path):
    folder = tmp_path / "agent"
    write_agent_results(folder)
    fl = scores.load_agent_runs(str(folder))["failures"]
    assert [e["id"] for e in fl["always"]] == ["m02"]
    assert [(e["id"], e["wrong"]) for e in fl["sometimes"]] == [("e01", [2])]
    m02 = fl["always"][0]
    assert m02["kind"] == "mistake" and "10,953" in m02["why"]  # the hand-written reason from the labels file
    turn = m02["trace"]["turns"][0]
    assert turn["queries"][0]["sql"].startswith("SELECT 1") and turn["unchecked"] == 1


def test_scorecard_shows_bars_misses_and_replays(tmp_path, monkeypatch):
    folder = tmp_path / "agent"
    write_agent_results(folder)
    real = scores.load_agent_runs
    monkeypatch.setattr(main.scores, "load_agent_runs", lambda: real(str(folder)))
    main.scorecard_data.cache_clear()
    try:
        page = client().get("/scorecard").text
    finally:
        main.scorecard_data.cache_clear()
    assert "Bars we set, and what we got" in page
    assert "90.9%" in page and "Missed" in page and "Met" in page
    assert "only after rescoring" in page and "70.0%" in page
    assert "What went wrong" in page and "Which category has the most items sold?" in page
    assert "Replay pass 1" in page and "named as the answer" in page
    assert "SELECT 1 AS &lt;b&gt;x&lt;/b&gt;" in page  # SQL is escaped, not rendered
    assert "wrong in some passes but not all" in page


def test_real_results_disclose_the_two_missed_bars():
    """The committed results: the pinned model misses investigations and adversarial."""
    agent = scores.load_agent_runs(str(ROOT / "results" / "agent"))
    missed = {r["key"]: round(r["got"], 4) for r in agent["bars"]["missed"]}
    assert missed == {"investigations": 0.7222, "adversarial": 0.9848}
    assert len(agent["failures"]["always"]) == 10
    assert all(e["why"] for e in agent["failures"]["always"])  # every always-wrong item has a reason


def test_how_page_renders_with_diagram_and_links():
    main.scorecard_data.cache_clear()
    r = client().get("/how")
    assert r.status_code == 200
    page = r.text
    assert "How it's built" in page
    assert '<svg viewBox="0 0 400 684" role="img"' in page and "<title id=\"arch-title\">" in page and "<desc" in page
    assert "Grounding check" in page and "Guard" in page and "Python sandbox" in page
    assert 'href="/scorecard"' in page and 'href="/ops"' in page
    assert "/static/proof.css" in page
    assert client().head("/how").status_code == 200


def test_replay_is_a_real_recorded_run():
    data = json.loads((ROOT / "web" / "static" / "replay.json").read_text())
    source = data["source"].split(",")[0]
    run = json.loads((ROOT / source).read_text())
    item = next(i for i in run["items"] if i["id"] == "inv26")
    recorded = item["runs"][0]
    assert data["question"] == item["question"]
    assert data["answer"]["summary"] == recorded["summary"]
    assert [q["sql"] for q in data["queries"]] == [g["sql"] for g in recorded["guard_log"]]
    for mark in data["answer"]["highlight"]:  # every highlighted number is in the summary and a checked claim
        assert mark in data["answer"]["summary"]
        assert any(mark in c["text"] and c["status"] == "checked" for c in data["answer"]["claims"])
    chart = data["chart"]
    assert chart["data"]["rows"] == data["queries"][0]["rows"]


def test_replay_partial_and_script_are_served():
    t = main.templates.env.get_template("_replay.html")
    html = t.render(asset_version="1")
    assert 'id="replay"' in html and "/static/replay.js" in html and "/static/replay.json" in html
    assert client().get("/static/replay.js").status_code == 200
    assert client().get("/static/replay.json").status_code == 200


def test_new_sets_show_pass_rates_with_n_or_not_yet_run(tmp_path, monkeypatch):
    folder = tmp_path / "agent"
    write_agent_results(folder)
    for p, passed in ((1, 7), (2, 8)):
        (folder / f"charts__some-model__p{p}.json").write_text(json.dumps({
            "set": "charts", "model": "some/model", "pass": p,
            "summary": {"accuracy": passed / 10, "n": 10, "passed": passed},
            "items": [{"id": "c1", "set": "charts", "question": "Plot it", "correct": False, "runs": []}]}))
    (folder / "planted_claims__offline.json").write_text(json.dumps({  # no model, items only
        "set": "planted_claims", "summary": {}, "items": [{"id": f"p{i}", "correct": i < 19} for i in range(20)]}))
    agent = scores.load_agent_runs(str(folder))
    rows = {r["key"]: r for r in agent["new_sets"]}
    assert (rows["charts"]["right"], rows["charts"]["n"], rows["charts"]["items"]) == (15, 20, 10)
    assert (rows["planted_claims"]["right"], rows["planted_claims"]["n"]) == (19, 20)
    assert not rows["stats"]["run"] and not rows["first_look"]["run"]
    assert "charts" not in agent["models"]["some/model"]  # kept out of the final-pass table
    assert all(e["set"] in scores.AGENT_SETS for e in agent["failures"]["always"] + agent["failures"]["sometimes"])

    real = scores.load_agent_runs
    monkeypatch.setattr(main.scores, "load_agent_runs", lambda: real(str(folder)))
    main.scorecard_data.cache_clear()
    try:
        page = client().get("/scorecard").text
    finally:
        main.scorecard_data.cache_clear()
    assert "Charts, statistics and the first look" in page
    assert "75.0%" in page and "15 of 20" in page and "70%–80%" in page
    assert "95.0%" in page and "19 of 20" in page and "one run" in page
    assert page.count("Not yet run") == 2


def test_new_sets_say_not_yet_run_when_there_are_no_files(tmp_path):
    folder = tmp_path / "agent"
    write_agent_results(folder)
    rows = scores.load_agent_runs(str(folder))["new_sets"]
    assert [r["key"] for r in rows] == list(scores.NEW_SETS) and not any(r["run"] for r in rows)
