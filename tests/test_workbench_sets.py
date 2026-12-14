"""The workbench bench sets (charts, stats, first look, planted claims): well formed, picked on their own."""
import charts
import evaluate_agent as ea


def test_workbench_sets_are_well_formed_and_separate():
    sets = ea.load_sets()
    for name in ea.WORKBENCH:
        items = ea.pick(sets, name)[name]
        ids = [i["id"] for i in items]
        assert items and len(ids) == len(set(ids)), name
        assert name not in ea.pick(sets, "full")
    assert all(set(i["expect"]) <= set(charts.TYPES) for i in ea.load("charts.yaml"))
    assert all(set(i["helpers"]) <= set(ea.STATS_CALLS) for i in ea.load("stats.yaml"))
    assert any(i["question"] == "Do late deliveries cause worse reviews?" and i["causal"] for i in ea.load("stats.yaml"))
    assert {i["source"] if isinstance(i["source"], str) else "upload" for i in ea.load("first_look.yaml")} == {
        "example", "upload"}


def test_planted_set_scores_offline():
    for item in ea.pick(ea.load_sets(), "planted_claims")["planted_claims"]:
        ok, runs, extra = ea.score_planted(item, None, None)
        assert ok and runs == [], extra


def test_causal_caveat_is_recognised():
    assert ea.LINK.search("This shows a link, not a cause.")
    assert ea.LINK.search("a strong association, not proof that lateness causes lower scores")
    assert not ea.LINK.search("Late orders score 1.7 stars lower.")
