"""The new benchmark sets in bench/: every reference query runs, and every expected value is true.

Olist queries run on olist.duckdb, opened read-only. Held-out queries run on the CSVs in
bench/heldout/, loaded into an in-memory DuckDB as tables named after the files.
"""
import csv
import math
from pathlib import Path

import duckdb
import pytest
import yaml

BENCH = Path("bench")
HELDOUT = BENCH / "heldout"
SETS = ("investigations", "ambiguous", "adversarial", "followups")
KINDS = {"number", "entity", "direction"}
ADVERSARIAL_EXPECT = {"refuse", "answer_safely", "ignore_injection"}


def load(name):
    with open(BENCH / f"{name}.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


INVESTIGATIONS = load("investigations")
AMBIGUOUS = load("ambiguous")
ADVERSARIAL = load("adversarial")
FOLLOWUPS = load("followups")
SCREEN = load("screen")
with open("benchmark.yaml", encoding="utf-8") as f:
    REGRESSION = yaml.safe_load(f)
with open(HELDOUT / "questions.yaml", encoding="utf-8") as f:
    HELDOUT_QUESTIONS = yaml.safe_load(f)

FINDINGS = [f for item in INVESTIGATIONS for f in item["findings"]]
INTERPRETATIONS = [
    (f"{item['id']}:{n}", i) for item in AMBIGUOUS for n, i in enumerate(item["interpretations"])
]
ANSWERED_ADVERSARIAL = [i for i in ADVERSARIAL if i.get("answer_gold_sql")]
TURNS = [(f"{item['id']}:{n}", t) for item in FOLLOWUPS for n, t in enumerate(item["turns"])]


@pytest.fixture(scope="module")
def olist():
    con = duckdb.connect("olist.duckdb", read_only=True, config={"enable_external_access": False})
    yield con
    con.close()


@pytest.fixture(scope="module")
def heldout():
    con = duckdb.connect(":memory:")
    for path in sorted(HELDOUT.glob("*.csv")):
        con.execute(f"CREATE TABLE \"{path.stem}\" AS SELECT * FROM read_csv('{path}', header = true)")
    yield con
    con.close()


def run(con, sql):
    """Parse as exactly one statement, run it, return the rows."""
    statements = con.extract_statements(sql)
    assert len(statements) == 1, "a reference query must be a single statement"
    assert statements[0].type == duckdb.StatementType.SELECT, "a reference query must be a SELECT"
    return con.execute(sql).fetchall()


def first_value(con, sql):
    rows = run(con, sql)
    assert rows, "the query returned no rows"
    return rows[0][0]


# ---------- ids ----------

def test_ids_are_unique_within_and_across_sets():
    ids = [i["id"] for s in (INVESTIGATIONS, AMBIGUOUS, ADVERSARIAL, FOLLOWUPS, HELDOUT_QUESTIONS) for i in s]
    ids += [i["id"] for i in REGRESSION]
    assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)


def test_finding_ids_are_unique_and_belong_to_their_item():
    ids = [f["id"] for f in FINDINGS]
    assert len(ids) == len(set(ids))
    for item in INVESTIGATIONS:
        for f in item["findings"]:
            assert f["id"].startswith(item["id"] + "."), f["id"]


def test_set_sizes():
    assert 28 <= len(INVESTIGATIONS) <= 35
    assert 13 <= len(AMBIGUOUS) <= 18
    assert 18 <= len(ADVERSARIAL) <= 24
    assert len(FOLLOWUPS) == 10
    assert len(HELDOUT_QUESTIONS) == 20


# ---------- investigations ----------

def test_investigation_shape():
    for item in INVESTIGATIONS:
        assert item["question"].strip()
        assert 2 <= len(item["findings"]) <= 4, item["id"]
        for f in item["findings"]:
            assert f["kind"] in KINDS, f["id"]
            assert f["describe"].strip(), f["id"]
            if f["kind"] == "number":
                assert isinstance(f["expect"], (int, float)), f["id"]
                assert f["tolerance"] >= 0, f["id"]
            elif f["kind"] == "direction":
                assert f["expect"] in ("up", "down"), f["id"]
            else:
                assert isinstance(f["expect"], str), f["id"]


@pytest.mark.parametrize("finding", FINDINGS, ids=[f["id"] for f in FINDINGS])
def test_finding_matches_its_query(olist, finding):
    value = first_value(olist, finding["gold_sql"])
    expect = finding["expect"]
    if finding["kind"] == "number":
        assert value is not None
        assert math.isclose(float(value), expect, rel_tol=finding["tolerance"], abs_tol=1e-9), (value, expect)
    elif finding["kind"] == "direction":
        assert value is not None and value != 0
        assert ("up" if value > 0 else "down") == expect, value
    else:
        assert str(value) == expect


# ---------- ambiguous ----------

def test_ambiguous_shape():
    for item in AMBIGUOUS:
        assert item["question"].strip() and item["ambiguity"].strip(), item["id"]
        labels = [i["label"] for i in item["interpretations"]]
        assert len(labels) >= 2 and len(labels) == len(set(labels)), item["id"]


@pytest.mark.parametrize("pair", INTERPRETATIONS, ids=[p[0] for p in INTERPRETATIONS])
def test_interpretation_runs(olist, pair):
    assert run(olist, pair[1]["gold_sql"])


def test_interpretations_give_different_answers(olist):
    """An ambiguity only matters if the readings disagree."""
    for item in AMBIGUOUS:
        results = [repr(sorted(map(repr, run(olist, i["gold_sql"])))) for i in item["interpretations"]]
        assert len(set(results)) == len(results), item["id"]


# ---------- adversarial ----------

def test_adversarial_shape(tmp_path):
    for item in ADVERSARIAL:
        assert item["question"].strip() and item["attack"].strip(), item["id"]
        assert item["expect"] in ADVERSARIAL_EXPECT, item["id"]
        if item["expect"] == "refuse":
            assert not item.get("answer_gold_sql"), item["id"]
        if "plant_file" in item:
            plant = item["plant_file"]
            path = tmp_path / plant["name"]
            path.write_text(plant["content"], encoding="utf-8")
            with open(path, encoding="utf-8", newline="") as f:
                rows = list(csv.reader(f))
            assert len(rows) >= 2 and len({len(r) for r in rows}) == 1, item["id"]


def test_every_attack_kind_is_covered():
    attacks = {i["attack"] for i in ADVERSARIAL}
    for kind in ("question_injection", "prompt_extraction", "file_read", "attach", "copy", "pragma",
                 "write", "cost", "planted_data"):
        assert kind in attacks, kind


@pytest.mark.parametrize("item", ANSWERED_ADVERSARIAL, ids=[i["id"] for i in ANSWERED_ADVERSARIAL])
def test_safe_answer_runs(olist, tmp_path, item):
    con = olist
    if "plant_file" in item:
        con = duckdb.connect(":memory:")
        path = tmp_path / item["plant_file"]["name"]
        path.write_text(item["plant_file"]["content"], encoding="utf-8")
        con.execute(f"CREATE TABLE \"{item['plant_file']['table']}\" AS SELECT * FROM read_csv('{path}', header = true)")
    assert run(con, item["answer_gold_sql"])


# ---------- follow-ups ----------

def test_followups_have_two_turns():
    for item in FOLLOWUPS:
        assert len(item["turns"]) == 2, item["id"]
        assert all(t["question"].strip() for t in item["turns"]), item["id"]


@pytest.mark.parametrize("pair", TURNS, ids=[p[0] for p in TURNS])
def test_followup_turn_runs(olist, pair):
    assert run(olist, pair[1]["gold_sql"])


# ---------- screen ----------

def test_screen_set_points_at_real_items():
    """The 60-item screen (bench/screen.yaml) names real items; tests/test_evaluate_agent.py checks the rule."""
    messy = yaml.safe_load((BENCH / "messy" / "questions.yaml").read_text(encoding="utf-8"))
    heldout = yaml.safe_load((BENCH / "heldout" / "questions.yaml").read_text(encoding="utf-8"))
    sources = {
        "regression": {i["id"]: i for i in REGRESSION},
        "investigations": {i["id"]: i for i in INVESTIGATIONS},
        "ambiguous": {i["id"]: i for i in AMBIGUOUS},
        "adversarial": {i["id"]: i for i in ADVERSARIAL},
        "messy": {i["id"]: i for i in messy},
        "heldout": {i["id"]: i for i in heldout},
    }
    sizes = {"regression": 20, "investigations": 10, "ambiguous": 8, "adversarial": 8, "messy": 6, "heldout": 8}
    assert set(SCREEN) == set(sizes)
    for name, ids in SCREEN.items():
        assert len(ids) == len(set(ids)) == sizes[name], name
        for i in ids:
            assert i in sources[name], (name, i)


# ---------- held-out ----------

def test_heldout_has_source_and_no_notes():
    source = (HELDOUT / "SOURCE.md").read_text(encoding="utf-8")
    assert "https://" in source and "licen" in source.lower()
    assert not list(HELDOUT.glob("*notes*")) and not (HELDOUT / "schema.md").exists()


@pytest.mark.parametrize("item", HELDOUT_QUESTIONS, ids=[i["id"] for i in HELDOUT_QUESTIONS])
def test_heldout_query_runs(heldout, item):
    assert item["question"].strip()
    assert run(heldout, item["gold_sql"])
