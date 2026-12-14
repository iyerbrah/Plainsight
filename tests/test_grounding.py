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
