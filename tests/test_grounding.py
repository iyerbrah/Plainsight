"""Stricter grounding, offline: a claim's number must sit in the column and row the claim names.

The cases live in bench/planted_claims.yaml, so evaluate_agent.py --set planted_claims reports the same numbers."""
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

from agent import claim_numbers, ground

ITEMS = yaml.safe_load(open("bench/planted_claims.yaml", encoding="utf-8"))
CASES = [(f"{item['id']}:{n}", item, claim) for item in ITEMS for n, claim in enumerate(item["claims"])]


def frame(item) -> pd.DataFrame:
    df = pd.DataFrame(item["rows"], columns=item["columns"])
    for col in item.get("dates", []):
        df[col] = pd.to_datetime(df[col])
    return df


@pytest.mark.parametrize("case_id,item,claim", CASES, ids=[c[0] for c in CASES])
def test_planted_claims(case_id, item, claim):
    results = {"q1": SimpleNamespace(df=frame(item))}
    given = {"text": claim["text"], "query_id": "q1"} | {k: claim[k] for k in ("row", "column") if k in claim}
    assert ground(given, results) == claim["expect"], claim["text"]


def test_every_planted_wrong_cell_comes_out_unmatched():
    planted = [(item, c) for item, c in ((i, c) for i in ITEMS for c in i["claims"]) if c.get("planted")]
    assert len(planted) >= 10
    results = [ground({"text": c["text"], "query_id": "q1"} | {k: c[k] for k in ("row", "column") if k in c},
                      {"q1": SimpleNamespace(df=frame(item))}) for item, c in planted]
    assert results == ["unmatched"] * len(planted)


def test_bounds_and_missing_queries():
    assert claim_numbers("p < 0.001, n = 96,476") == [(96476.0, 0, "")]
    assert ground({"text": "There are 5,000 orders.", "query_id": "q9"}, {}) == "unmatched"
    one = {"q1": SimpleNamespace(df=pd.DataFrame({"n": [99441]}))}
    assert ground({"text": "There are 99,441 orders.", "query_id": "q1"}, one) == "checked"
    assert ground({"text": "Nothing to check here.", "query_id": "q1"}, one) == "unchecked"


def test_a_listed_claim_checks_each_number_against_its_own_row():
    import pandas as pd

    from agent import PyStep, ground

    df = pd.DataFrame({"state": ["AL", "MA", "PI", "SP"], "late_rate": [0.2337, 0.1913, 0.1589, 0.058],
                       "gap": [2.0, 1.78, 1.85, 1.42]})
    steps = {"p1": PyStep("p1", "", "", [], df=df)}
    ok = {"text": "Highest late rates: AL 23.4%, MA 19.1%, PI 15.9%.", "query_id": "p1", "row": "AL",
          "column": "late_rate"}
    assert ground(ok, steps) == "checked"
    swapped = dict(ok, text="Highest late rates: AL 19.1%, MA 23.4%, PI 15.9%.")
    assert ground(swapped, steps) == "unmatched"
    threshold = {"text": "Among states with at least 100 orders, AL has a gap of 2.0 stars.", "query_id": "p1",
                 "column": "gap"}
    assert ground(threshold, steps) == "checked"


def test_a_python_claim_can_be_checked_against_the_printed_test():
    import pandas as pd

    from agent import PyStep, ground

    df = pd.DataFrame({"late": [0, 1], "mean": [4.2937, 2.5665]})
    step = PyStep("p1", "", "", [], df=df, stdout="{'difference': 1.7272, 't': 89.5507, 'p_value': 0.0, 'n': 96353}")
    claim = {"text": "A gap of 1.73 stars (t = 89.6, p < 0.0001, n = 96,353).", "query_id": "p1"}
    assert ground(claim, {"p1": step}) == "checked"
    wrong_cell = {"text": "Late orders average 4.29 stars.", "query_id": "p1", "column": "mean", "row": "1"}
    assert ground({**wrong_cell, "text": "Late orders average 3.10 stars."}, {"p1": step}) == "unmatched"


def test_a_number_in_the_row_label_names_the_row():
    """"The top 100 sellers hold 45.5%" pinned to the row top_100_share: 100 is part of the label, not a value."""
    df = pd.DataFrame({"name": ["top_10_share", "top_100_share"], "value": [13.27, 45.52]})
    results = {"p1": SimpleNamespace(df=df)}
    claim = {"query_id": "p1", "column": "value", "row": "top_100_share"}
    assert ground(claim | {"text": "The top 100 sellers hold 45.5% of revenue."}, results) == "checked"
    assert ground(claim | {"text": "The top 100 sellers hold 13.3% of revenue."}, results) == "unmatched"


def test_a_percent_in_the_label_and_a_p_value_are_not_checked_as_values():
    df = pd.DataFrame({"name": ["top_1pct_share", "top_5pct_share"], "value": [25.9, 53.1]})
    results = {"p1": SimpleNamespace(df=df)}
    claim = {"query_id": "p1", "column": "value", "row": "top_1pct_share"}
    assert ground(claim | {"text": "The top 1% of sellers earn 25.9% of revenue."}, results) == "checked"
    assert claim_numbers("a gap of 1.27 (p = 4.2e-127, n = 97,917)") == [(1.27, 2, ""), (97917.0, 0, "")]
