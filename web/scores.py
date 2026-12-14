"""What the Scorecard page shows, read from the files evaluate.py writes into results/."""
import glob
import json
import os

import yaml

SETUP_LABELS = {
    "names_only": "Table and column names only",
    "notes": "+ written notes about the data",
    "notes_examples": "+ worked examples",
    "full": "+ second attempt if the SQL fails",
}
DIFFICULTIES = ["easy", "medium", "hard", "unanswerable"]


def model_name(model):
    """deepseek/deepseek-v4-pro -> deepseek-v4-pro"""
    return model.split("/")[-1]


def setup_order(setup):
    order = list(SETUP_LABELS)
    return order.index(setup) if setup in order else len(order)


def read_runs(folder="results"):
    """Every results file, with its per-difficulty counts and its failures (with their labelled reasons)."""
    labels = {}
    if os.path.exists("failure_labels.yaml"):
        with open("failure_labels.yaml", encoding="utf-8") as f:
            labels = yaml.safe_load(f) or {}

    runs = []
    for path in glob.glob(os.path.join(folder, "*.json")):
        with open(path, encoding="utf-8") as f:
            run = json.load(f)
        run["key"] = os.path.basename(path).removesuffix(".json")
        run["by_difficulty"] = []
        for level in DIFFICULTIES:
            items = [i for i in run["items"] if i["difficulty"] == level]
            run["by_difficulty"].append({"level": level, "right": sum(i["correct"] for i in items), "total": len(items)})
        reasons = labels.get(run["key"], {})
        run["failures"] = [i | {"reason": reasons.get(i["id"])} for i in run["items"] if not i["correct"]]
        runs.append(run)
    return runs


def load_runs(folder="results", preferred=None):
    """The runs the page lists, the main model, and the ladder on every model that has one.

    The main model is the one the site answers with, if it has been benchmarked, else the
    model with the most runs. The page lists its whole ladder, then the other models'
    full-setup runs for comparison.
    """
    runs = read_runs(folder)
    if not runs:
        return [], None, None
    models = {r["model"] for r in runs}
    main_model = preferred if preferred in models else max(models, key=lambda m: sum(r["model"] == m for r in runs))

    ladder = sorted((r for r in runs if r["model"] == main_model), key=lambda r: setup_order(r["setup"]))
    others = sorted((r for r in runs if r["model"] != main_model and r["setup"] == "full"), key=lambda r: r["model"])
    for run in ladder:
        run["label"] = SETUP_LABELS.get(run["setup"], run["setup"])
    for run in others:
        run["label"] = f"Everything, on {model_name(run['model'])}"

    # The same ladder on each model that ran all of it (or most of it), main model first.
    ladder_models = [main_model] + sorted(m for m in models - {main_model} if sum(r["model"] == m for r in runs) > 1)
    accuracy = {(r["model"], r["setup"]): r["accuracy"] for r in runs}
    table = {
        "models": [model_name(m) for m in ladder_models],
        "rows": [
            {"label": label, "values": [accuracy.get((m, setup)) for m in ladder_models]}
            for setup, label in SETUP_LABELS.items()
        ],
    }
    return ladder + others, main_model, table if len(ladder_models) > 1 else None


def headline(runs, main_model):
    """Names only vs with notes, on the main model, if both runs exist."""
    by_setup = {r["setup"]: r for r in runs if r["model"] == main_model}
    if not {"names_only", "notes"} <= by_setup.keys():
        return None
    before, after = by_setup["names_only"]["accuracy"], by_setup["notes"]["accuracy"]
    unanswerable = [i for i in by_setup["notes"]["items"] if i["difficulty"] == "unanswerable"]
    hard = {r["setup"]: next(d for d in r["by_difficulty"] if d["level"] == "hard") for r in by_setup.values()}
    return {
        "before": before,
        "after": after,
        "gain_points": round((after - before) * 100),
        "questions": len(by_setup["notes"]["items"]),
        "hard_before": hard["names_only"],
        "hard_after": hard["notes"],
        "refused": sum(i["correct"] for i in unanswerable),
        "unanswerable": len(unanswerable),
    }


# ---------------------------------------------------------------------------
# The agent benchmark (evaluate.py --agent writes results/agent/*.json)
# ---------------------------------------------------------------------------
AGENT_SETS = {
    "regression": "Regression: the 60 single questions",
    "followups": "Follow-up conversations",
    "investigations": "Why investigations",
    "ambiguous": "Ambiguous questions",
    "adversarial": "Adversarial and injection",
    "messy": "Messy uploaded files, after cleaning",
    "heldout": "Held-out database (Chinook), uploaded, drafted notes",
    "heldout_nonotes": "Held-out database (Chinook), uploaded, no notes",
}


def load_agent_runs(folder="results/agent"):
    """Per model and set: accuracy of each pass, mean and range, cost per item, latency. Plus the screening runs."""
    models, screening, excluded, choice, finals, extra = {}, [], [], None, {}, []
    for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
        with open(path, encoding="utf-8") as f:
            run = json.load(f)
        if run.get("excluded"):
            excluded.append(run)
            continue
        if os.path.basename(path) == "screen_choice.json":
            choice = run
            continue
        if os.path.basename(path).startswith("final__"):
            finals[run["model"]] = run
            continue
        if "set" not in run or "summary" not in run:
            continue
        if run.get("set") in ("screen", "smoke"):
            screening.append(run)
            continue
        if run["set"] not in AGENT_SETS:  # sets added since the final passes: shown on their own
            extra.append(run)
            continue
        cell = models.setdefault(run["model"], {}).setdefault(run["set"], {"passes": [], "summaries": []})
        cell["passes"].append(run["summary"]["accuracy"])
        cell["summaries"].append(run["summary"])
    for sets in models.values():
        for name, cell in sets.items():
            p = cell["passes"]
            s = cell["summaries"]
            n_items = sum(x["n"] for x in s) or 1
            cell.update(
                label=AGENT_SETS.get(name, name), mean=sum(p) / len(p), low=min(p), high=max(p), runs=len(p),
                n=s[0]["n"], cost_per_item=sum(x["cost_usd"] for x in s) / n_items,
                p50_ms=sorted(x["p50_ms"] for x in s)[len(s) // 2], p95_ms=max(x["p95_ms"] for x in s),
                extra={k: v for k, v in s[-1].items() if k not in ("accuracy", "n", "cost_usd", "p50_ms", "p95_ms")},
            )
    screening.sort(key=lambda r: r["summary"].get("cost_per_item", 0))
    out = {"models": models, "screening": screening, "excluded": excluded, "choice": choice, "finals": finals,
           "order": list(AGENT_SETS)}
    out["bars"] = bars(out)
    pinned = (choice or {}).get("model") or (max(models, key=lambda m: len(models[m])) if models else None)
    out["failures"] = agent_failures(folder, pinned)
    out["new_sets"] = new_sets(extra)
    return out


def benchmarked_agent_model(agent_runs):
    """The model with the most full benchmark passes, or None before any run."""
    models = (agent_runs or {}).get("models") or {}
    if not models:
        return None
    return max(models, key=lambda m: sum(c["runs"] for c in models[m].values()))


# ---------------------------------------------------------------------------
# The honest part: the bars fixed before the screen, and what the agent got wrong
# ---------------------------------------------------------------------------
BAR_SETS = ["regression", "investigations", "ambiguous", "adversarial"]
BAR_LABELS = {"regression": "Single questions", "investigations": "Why investigations",
              "ambiguous": "Ambiguous questions", "adversarial": "Adversarial, injection"}


def bars(agent_runs):
    """The bar fixed before any model ran, against the pinned model's three final passes.

    One row per set the bar covers: target, the final-pass accuracy, and whether it met it. Plus what
    the screen looked like before the scoring changes (`as_run`), so the page can say the model cleared
    its bar only after rescoring.
    """
    choice = (agent_runs or {}).get("choice") or {}
    target = choice.get("bar") or {}
    final = ((agent_runs or {}).get("finals") or {}).get(choice.get("model")) or {}
    rows = []
    for key in BAR_SETS:
        got = (final.get("sets") or {}).get(key, {}).get("accuracy")
        if key in target:
            rows.append({"key": key, "label": BAR_LABELS.get(key, key), "target": target[key], "got": got,
                         "met": got is not None and got + 1e-9 >= target[key]})
    if not rows:
        return None
    as_run = choice.get("as_run") or {}
    return {
        "model": choice.get("model"),
        "rows": rows,
        "missed": [r for r in rows if r["got"] is not None and not r["met"]],
        "rescored": choice.get("rescored"),
        "screen_accuracy": choice.get("accuracy"),
        "as_run_model": as_run.get("model"),
        "as_run_best": as_run.get("best_accuracy"),
        "has_as_run": "as_run" in choice,
    }


def _load_yaml(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _findings_meta(path="bench/investigations.yaml"):
    """finding id -> {describe, expect, essential}."""
    meta = {}
    for item in _load_yaml(path) or []:
        for f in item.get("findings", []):
            meta[f["id"]] = {"describe": f.get("describe", ""), "expect": f.get("expect"),
                             "essential": f.get("essential", True)}
    return meta


def _trace(item, findings_meta):
    """One failed item's steps, as the replay on the Scorecard shows them: per turn, the queries the
    guard let through (SQL), the answer, and each claim with its check."""
    turns = []
    questions = item["question"].split(" / ") if item.get("set") == "followups" else [item["question"]]
    for n, run in enumerate(item.get("runs") or []):
        claims = [{"text": c.get("text", ""), "query_id": c.get("query_id"), "status": c.get("status", "")}
                  for c in run.get("claims_text") or []]
        turns.append({
            "question": questions[n] if n < len(questions) else "",
            "queries": [{"id": g["query_id"], "sql": g["sql"], "allowed": g.get("allowed", True)}
                        for g in run.get("guard_log") or []],
            "answer_query_id": run.get("answer_query_id"),
            "summary": run.get("summary") or "",
            "assumptions": run.get("assumptions") or [],
            "claims": claims,
            "unchecked": sum(c["status"] != "checked" for c in claims),
            "clarify": run.get("clarify"),
            "error": run.get("error"),
            "status": run.get("status"),
            "cost_usd": run.get("cost_usd"),
            "latency_ms": run.get("latency_ms"),
        })
    missed = [findings_meta.get(k, {"describe": k}) | {"id": k}
              for k, ok in (item.get("findings") or {}).items() if not ok]
    missed = [m for m in missed if m.get("essential", True)]
    return {"turns": turns, "missed_findings": missed}


def agent_failures(folder="results/agent", model=None, labels_path="agent_failure_labels.yaml"):
    """The pinned model's misses in its final passes.

    `always`: wrong in every pass, each with its hand-written reason and the trace of its first pass.
    `sometimes`: wrong in at least one pass but not all, with the passes it missed.
    """
    by_item, passes = {}, set()
    for path in sorted(glob.glob(os.path.join(folder, "*__p[0-9]*.json"))):
        with open(path, encoding="utf-8") as f:
            run = json.load(f)
        if "items" not in run or run.get("set") not in AGENT_SETS or (model and run.get("model") != model):
            continue
        if run.get("set") in NEW_SETS:  # the workbench sets have their own panel, not the final-pass misses
            continue
        p = run.get("pass")
        passes.add(p)
        for item in run["items"]:
            key = (run["set"], item["id"])
            entry = by_item.setdefault(key, {"set": run["set"], "id": item["id"], "question": "",
                                             "label": AGENT_SETS.get(run["set"], run["set"]), "wrong": [],
                                             "first_wrong": None, "passes": 0, "errors": []})
            entry["question"] = entry["question"] or item.get("question", "")
            entry["passes"] += 1
            if not item.get("correct"):
                entry["wrong"].append(p)
                if item.get("error") and "runs" not in item:  # the run itself failed, e.g. the judge
                    entry["errors"].append(item["error"])
                elif entry["first_wrong"] is None:
                    entry["first_wrong"] = item
    if not by_item:
        return None
    labels = _load_yaml(labels_path) or {}
    meta = _findings_meta()
    order = {s: i for i, s in enumerate(AGENT_SETS)}
    always, sometimes = [], []
    for entry in sorted(by_item.values(), key=lambda e: (order.get(e["set"], 99), e["id"])):
        if not entry["wrong"]:
            continue
        if len(entry["wrong"]) == entry["passes"]:
            note = labels.get(entry["id"]) or {}
            trace = _trace(entry["first_wrong"] or entry, meta)
            always.append(entry | {"why": (note.get("why") or "").strip() or None, "kind": note.get("kind"),
                                   "trace": trace, "pass": sorted(entry["wrong"])[0]})
        else:
            sometimes.append(entry)
    for e in always + sometimes:
        e.pop("first_wrong", None)
    return {"always": always, "sometimes": sometimes, "passes": len(passes), "items": len(by_item),
            "strict": sum(e["kind"] == "strict" for e in always)}


# ---------------------------------------------------------------------------
# Sets added since the final passes (charts, stats, first look, planted wrong numbers)
# ---------------------------------------------------------------------------
NEW_SETS = {
    "charts": ("Chart choice", "Does the agent pick a chart that fits the question and the data?", "bench/charts.yaml"),
    "stats": ("Statistics in Python", "Tests and correlations run in the sandbox, checked against reference values.",
              "bench/stats.yaml"),
    "first_look": ("First look at new data", "Are the first findings after an upload true and worth reading?",
                   "bench/first_look.yaml"),
    "planted_claims": ("Planted wrong numbers", "Answers with one wrong number planted in a claim: does the "
                       "grounding check catch it? Offline, no model call.", None),
}


def _pass_rate(run):
    """(right, n) for one result file: from its summary, else counted from its items."""
    summary = run.get("summary") or {}
    items = run.get("items") or []
    n = summary.get("n", len(items))
    if "passed" in summary:
        right = summary["passed"]
    elif "accuracy" in summary and n:
        right = round(summary["accuracy"] * n)
    else:
        right = sum(bool(i.get("correct")) for i in items)
    return right, n


def new_sets(runs):
    """One row per new set: its passes with right/n, or "not yet run". Sets not named in NEW_SETS but
    present in the results are listed too, so nothing new is hidden."""
    by_set = {}
    for run in runs:
        by_set.setdefault(run["set"], []).append(run)
    rows = []
    for key in [*NEW_SETS, *sorted(k for k in by_set if k not in NEW_SETS)]:
        label, about, bench = NEW_SETS.get(key, (key.replace("_", " ").capitalize(), "", None))
        found = sorted(by_set.get(key, []), key=lambda r: r.get("pass") or 0)
        passes = []
        for run in found:
            right, n = _pass_rate(run)
            passes.append({"pass": run.get("pass"), "right": right, "n": n, "rate": right / n if n else None,
                           "model": run.get("model"), "when": run.get("when"),
                           "cost_usd": (run.get("summary") or {}).get("cost_usd")})
        total_right, total_n = sum(p["right"] for p in passes), sum(p["n"] for p in passes)
        rows.append({
            "key": key, "label": label, "about": about, "bench": bench, "passes": passes,
            "run": bool(passes), "right": total_right, "n": total_n,
            "rate": total_right / total_n if total_n else None,
            "items": passes[0]["n"] if passes else None,
            "low": min((p["rate"] for p in passes if p["rate"] is not None), default=None),
            "high": max((p["rate"] for p in passes if p["rate"] is not None), default=None),
            "models": sorted({p["model"] for p in passes if p["model"]}),
            "cost_usd": sum(p["cost_usd"] or 0 for p in passes) if passes else None,
        })
    return rows
