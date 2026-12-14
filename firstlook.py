"""First look: right after an upload (or on the example), one agent run that finds 3-5 things worth knowing.

    run_first_look(source, emit=print, profile=None)  ->  {"insights": [...], "run": <agent summary>}

Each insight is {title, text, chart, query_id, claims, followup}: one chart, one grounded sentence, and a
question to open a thread with. The run uses the same tools and checks as a question, a smaller budget
(FIRST_LOOK_CALLS tool calls, FIRST_LOOK_SECONDS) and its own finishing tool, final_insights.
"""
import json

import agent
import charts

EXAMPLE_FILE = "bench/first_look_example.json"  # the example's first look, made once: python firstlook.py
FIRST_LOOK_CALLS = 7
FIRST_LOOK_SECONDS = 45
MAX_INSIGHTS = 5
PROFILE_CHARS = 6000

QUESTION = "Take a first look at this data and tell me the 3 to 5 most useful things in it."

PROMPT = """This is a first look at a dataset the user has just opened. Find 3 to 5 insights a busy analyst \
would want first: the size and time span, the biggest categories or segments, a trend over time, a skew or \
outlier, a data-quality surprise. Work fast: one run_sql per insight, aggregated, small results (under 30 rows). \
Use run_python only if a statistic is the point. Then call final_insights. Each insight cites the query_id (or \
python id) behind it, says one plain sentence with its numbers taken from that result, gives each number a claim \
(set column and row), and suggests one follow-up question the user could ask next.

What code already knows about the columns:
{profile}
"""

FINAL_INSIGHTS = {"type": "function", "function": {
    "name": "final_insights", "description": "Finish with 3-5 insights.",
    "parameters": {"type": "object", "properties": {
        "insights": {"type": "array", "items": {"type": "object", "properties": {
            "title": {"type": "string", "description": "At most 8 words."},
            "text": {"type": "string", "description": "One plain sentence with the key numbers."},
            "query_id": {"type": "string"},
            "chart": {"type": "object", "properties": {
                "type": {"type": "string", "enum": list(charts.TYPES)}, "x": {"type": "string"},
                "y": {"type": "array", "items": {"type": "string"}}, "series": {"type": "string"},
                "x_title": {"type": "string"}, "y_title": {"type": "string"}}},
            "claims": {"type": "array", "items": {"type": "object", "properties": {
                "text": {"type": "string"}, "query_id": {"type": "string"}, "column": {"type": "string"},
                "row": {"type": "string"}}, "required": ["text", "query_id"]}},
            "followup": {"type": "string", "description": "A question to ask next."}},
            "required": ["title", "text", "query_id"]}}},
        "required": ["insights"]}}}


def profile_text(profile: dict) -> str:
    """The profile, compact: one line per column."""
    lines = []
    for table, info in (profile.get("tables") or {}).items():
        lines.append(f"{table} ({info['rows']:,} rows)")
        for c in info["columns"]:
            lines.append(f"  {c['column']} {c['type']}: {c['null_pct']:.0f}% empty, {c['distinct']:,} distinct, "
                         f"{c['min']} .. {c['max']}")
    for j in profile.get("joins") or []:
        lines.append(f"join: {json.dumps(j, default=str)}")
    return "\n".join(lines)[:PROFILE_CHARS]


class FirstLook(agent.Agent):
    def __init__(self, source, profile=None, **kwargs):
        super().__init__(source, QUESTION, **kwargs)
        self.tools = [t for t in agent.TOOLS if t["function"]["name"] not in ("ask_clarifying", "final_answer")]
        self.tools.append(FINAL_INSIGHTS)
        self.final_tool = "final_insights"
        self.max_calls = FIRST_LOOK_CALLS
        self.deadline = FIRST_LOOK_SECONDS
        self.insights = []
        self.set_aside = []
        extra = PROMPT.format(profile=profile_text(profile) if profile else "(no profile)")
        self.messages[0]["content"] += "\n\n" + extra

    def finish(self, args: dict):
        self.progress("Checking the numbers")
        results = self.results()
        raw = args.get("insights") if isinstance(args.get("insights"), list) else []
        used = set()
        for item in raw[:MAX_INSIGHTS]:
            if not isinstance(item, dict):
                continue
            insight = self.insight(item, results)
            if not insight:
                continue
            used.add(insight["query_id"])
            if any(c["status"] == "unmatched" for c in insight["claims"]):
                self.set_aside.append(insight)  # a first look shows only findings whose numbers check out
            else:
                self.insights.append(insight)
        if self.set_aside:
            n = len(self.set_aside)
            self.progress(f"Set aside {n} finding{'s' if n > 1 else ''} whose numbers didn't match "
                          f"{'their queries' if n > 1 else 'its query'}")
        if len(self.insights) < 3:  # the model fell short: fill in from its own queries, charted by code
            for step in results.values():
                if len(self.insights) >= 3:
                    break
                if step.df is None or step.id in used:
                    continue
                spec = charts.auto(step.df, step.id)
                if spec:
                    self.insights.append({"title": step.title[:1].upper() + step.title[1:], "text": step.purpose,
                                          "chart": spec, "query_id": step.id, "claims": [], "followup": ""})
        for insight in self.insights:
            self.emit("insight", **insight)
        self.trace.claims = sum(len(i["claims"]) for i in self.insights)
        self.trace.grounded = sum(c["status"] == "checked" for i in self.insights for c in i["claims"])
        self.trace.status = "answered"
        self.answer = {"insights": self.insights, "set_aside": [i["title"] for i in self.set_aside]}

    def insight(self, item: dict, results: dict) -> dict | None:
        qid = str(item.get("query_id") or "")
        step = results.get(qid)
        if step is None or step.df is None:
            return None
        spec = None
        want = item.get("chart") if isinstance(item.get("chart"), dict) else None
        if want and want.get("type") in charts.TYPES:
            try:
                spec = charts.build(step.df, want["type"], want.get("x"), want.get("y") or [],
                                    series=want.get("series") or None, title=item.get("title") or "",
                                    source_id=qid, x_title=want.get("x_title") or None,
                                    y_title=want.get("y_title") or None)
            except (ValueError, TypeError, KeyError):
                spec = None
        spec = spec or charts.auto(step.df, qid, title=str(item.get("title") or ""))
        claims = []
        for c in item.get("claims") or [{"text": item.get("text", ""), "query_id": qid}]:
            if not isinstance(c, dict):
                continue
            claim = {"text": agent.plain(c.get("text", ""))[:600], "query_id": str(c.get("query_id") or qid)}
            for key in ("row", "column"):
                if c.get(key) not in (None, ""):
                    claim[key] = str(c[key])[:120]
            claim["status"] = agent.ground(claim, results)
            claims.append(claim)
        return {"title": agent.plain(item.get("title") or step.title)[:80], "text": agent.plain(item.get("text", ""))[:400],
                "chart": spec, "query_id": qid, "claims": claims, "followup": agent.plain(item.get("followup") or "")[:200]}


def run_first_look(source, emit=None, profile=None, client=None, model=None, run_id=None) -> dict:
    look = FirstLook(source, profile=profile, client=client, model=model, emit=emit, run_id=run_id)
    result = look.run()
    return {"insights": look.insights, "set_aside": [i["title"] for i in look.set_aside], "run": result}


if __name__ == "__main__":  # one paid run on the example data, saved for the site to serve
    import profiler
    import sources

    src = sources.example_source()
    out = run_first_look(src, emit=lambda e: print(e["type"], e.get("text") or e.get("title") or ""),
                         profile=profiler.profile(src))
    run = out["run"]
    payload = {"insights": out["insights"], "model": run["model"], "cost_usd": run["cost_usd"],
               "latency_ms": run["latency_ms"], "events": run["events"]}
    with open(EXAMPLE_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=1, default=str)
    print(f"{len(out['insights'])} insights, ${run['cost_usd']:.5f}, {run['latency_ms'] / 1000:.1f}s -> {EXAMPLE_FILE}")
