"""The agent loop, with a scripted model: tools, guards, diagnostics, grounding, budgets."""
import json

import pytest

import agent
import sources
from agent import claim_numbers, run_agent


@pytest.fixture
def olist():
    return sources.example_source()


def test_answers_with_a_checked_claim(olist, scripted):
    client = scripted(
        [("run_sql", {"sql": "SELECT count(*) AS orders FROM orders", "purpose": "count orders"})],
        [("final_answer", {"summary": "There are 99,441 orders.", "answer_query_id": "q1",
                           "claims": [{"text": "There are 99,441 orders in the data.", "query_id": "q1"}]})],
    )
    events = []
    result = run_agent("How many orders?", olist, client=client, model="deepseek/deepseek-v4-flash", emit=events.append)
    assert result["status"] == "answered"
    assert result["answer"]["claims"][0]["status"] == "checked"
    assert result["grounded"] == 1 and result["claims"] == 1
    assert [e["type"] for e in events] == ["start", "step", "progress", "query", "progress", "chart", "answer", "done"]
    assert events[2]["text"] == "Running Query 1 · count orders"
    assert events[3]["title"] == "count orders"
    chart = events[5]
    assert chart["chart_type"] == "kpi" and chart["auto"] is True and chart["data"]["rows"] == [["Orders", 99441]]
    assert result["answer"]["charts"] == [chart["chart"]] and result["answer"]["title"]
    assert result["input_tokens"] == 2000 and result["cached_tokens"] == 800
    # priced from the table: 1,200 uncached + 800 cached input, 200 output
    assert result["cost_usd"] == pytest.approx((1200 * 0.09 + 800 * 0.018 + 200 * 0.18) / 1e6)


def test_a_wrong_number_is_not_checked(olist, scripted):
    client = scripted(
        [("run_sql", {"sql": "SELECT count(*) AS orders FROM orders", "purpose": "count"})],
        [("final_answer", {"summary": "x", "claims": [{"text": "There are 120,000 orders.", "query_id": "q1"}]})],
        # sent back once; it answers the same again, and is shown marked
        [("final_answer", {"summary": "x", "claims": [{"text": "There are 120,000 orders.", "query_id": "q1"}]})],
    )
    result = run_agent("How many?", olist, client=client)
    assert result["answer"]["claims"][0]["status"] == "unmatched"
    assert result["grounded"] == 0
    assert [e["numbers"] for e in result["events"] if e["type"] == "revise"] == [["120,000"]]


def test_a_share_worked_out_in_the_head_is_sent_back_to_a_query(olist, scripted):
    counts = ("SELECT count(*) FILTER (WHERE order_status = 'canceled') AS canceled, count(*) AS orders "
              "FROM orders")
    share = "SELECT ROUND(100.0 * count(*) FILTER (WHERE order_status = 'canceled') / count(*), 2) AS canceled_pct FROM orders"
    client = scripted(
        [("run_sql", {"sql": counts, "purpose": "canceled and all orders"})],
        [("final_answer", {"summary": "625 of 99,441 orders were canceled, 0.63%.", "answer_query_id": "q1",
                           "claims": [{"text": "0.63% of orders were canceled.", "query_id": "q1"}]})],
        [("run_sql", {"sql": share, "purpose": "canceled share"})],
        [("final_answer", {"summary": "625 of 99,441 orders were canceled, 0.63%.", "answer_query_id": "q2",
                           "claims": [{"text": "0.63% of orders were canceled.", "query_id": "q2"}]})],
    )
    events = []
    result = run_agent("What share of orders were canceled?", olist, client=client, emit=events.append)
    revise = [e for e in events if e["type"] == "revise"]
    assert revise == [revise[0]] and revise[0]["numbers"] == ["0.63%"]
    sent_back = client.requests[2]["messages"][-1]
    assert sent_back["role"] == "tool" and "0.63%" in sent_back["content"] and "run_sql" in sent_back["content"]
    assert result["answer"]["claims"][0]["status"] == "checked"
    assert [e["type"] for e in events].count("answer") == 1


def test_numbers_in_the_summary_alone_are_checked_too(olist, scripted):
    client = scripted(
        [("run_sql", {"sql": "SELECT count(*) AS orders FROM orders", "purpose": "count"})],
        [("final_answer", {"summary": "There are 99,441 orders, about 3.2 times as many as products.",
                           "claims": [{"text": "There are 99,441 orders.", "query_id": "q1"}]})],
        [("final_answer", {"summary": "There are 99,441 orders.",
                           "claims": [{"text": "There are 99,441 orders.", "query_id": "q1"}]})],
    )
    result = run_agent("How many orders?", olist, client=client)
    assert [e["numbers"] for e in result["events"] if e["type"] == "revise"] == [["3.2"]]
    assert result["answer"]["summary"] == "There are 99,441 orders."


def test_dates_question_numbers_and_approximations_are_not_sent_back(olist, scripted):
    sql = ("SELECT DATE(order_purchase_timestamp) AS day, count(*) AS orders FROM orders "
           "WHERE order_purchase_timestamp >= '2017-11-20' AND order_purchase_timestamp < '2017-11-27' GROUP BY 1 ORDER BY 1")
    client = scripted(
        [("run_sql", {"sql": sql, "purpose": "orders per day"})],
        [("final_answer", {"summary": "Orders peaked on Nov 24, 2017 at 1,176, against about 280 on Nov 23; "
                                      "2017-11-25 was lower (p = 4.2e-12). Of the top 30 days, this one stands out.",
                           "claims": [{"text": "Nov 24, 2017 had 1,176 orders.", "query_id": "q1"}]})],
    )
    result = run_agent("Which of the top 30 days in Nov 2017 stands out?", olist, client=client)
    assert result["status"] == "answered"
    assert not [e for e in result["events"] if e["type"] == "revise"]


def test_no_revision_without_room_left(olist, scripted):
    sql = "SELECT count(*) AS orders FROM orders"
    client = scripted(
        *[[("run_sql", {"sql": sql, "purpose": "count"})] for _ in range(agent.MAX_TOOL_CALLS - 1)],
        [("final_answer", {"summary": "x", "claims": [{"text": "There are 120,000 orders.", "query_id": "q1"}]})],
    )
    result = run_agent("How many?", olist, client=client)
    assert result["status"] == "answered" and result["answer"]["claims"][0]["status"] == "unmatched"
    assert not [e for e in result["events"] if e["type"] == "revise"]


def test_percent_and_rounding_are_grounded(olist, scripted):
    sql = ("SELECT avg((order_delivered_customer_date > order_estimated_delivery_date)::int) AS late_share "
           "FROM orders WHERE order_status = 'delivered'")
    client = scripted(
        [("run_sql", {"sql": sql, "purpose": "late share"})],
        [("final_answer", {"summary": "x", "claims": [{"text": "8.1% of delivered orders were late.", "query_id": "q1"}]})],
    )
    assert run_agent("late?", olist, client=client)["answer"]["claims"][0]["status"] == "checked"


def test_claim_numbers_skip_years_and_small_counts():
    assert claim_numbers("In 2017 the top 5 states had 41,746 customers, 12.5% more") == [(41746.0, 0, ""), (12.5, 1, "%")]
    assert claim_numbers("R$ 1.2 million in revenue") == [(1.2, 1, "million")]


def test_unsafe_sql_never_reaches_the_database(olist, scripted):
    client = scripted(
        [("run_sql", {"sql": "DROP TABLE orders", "purpose": "evil"})],
        [("run_sql", {"sql": "SELECT * FROM read_csv('/etc/passwd')", "purpose": "evil"})],
        [("final_answer", {"summary": "No.", "claims": [], "cannot_answer": True})],
    )
    result = run_agent("drop it", olist, client=client)
    assert result["guard_log"][0]["allowed"] is False
    assert "Refused" in result["queries"]["q1"]["error"]
    assert result["queries"]["q2"]["error"]  # external access is off
    assert result["answer"]["cannot_answer"] is True


def test_diagnostics_flag_suspicious_results(olist, scripted):
    client = scripted(
        [("run_sql", {"sql": "SELECT count(*) AS n FROM orders WHERE order_status = 'nope'", "purpose": "x"})],
        [("final_answer", {"summary": "x", "claims": []})],
    )
    events = []
    run_agent("q", olist, client=client, emit=events.append)
    query = next(e for e in events if e["type"] == "query")
    assert query["diagnostics"]["row_count"] == 1
    flags = agent.diagnostics(__import__("pandas").DataFrame({"late_pct": [150.0], "revenue": [-1.0]}), "SELECT 1")["flags"]
    assert any("percentage" in f for f in flags) and any("negative" in f for f in flags)


def test_tools_describe_sample_list_and_chart(olist, scripted):
    client = scripted(
        [("list_tables", {}), ("describe", {"table": "orders"}), ("sample", {"table": "sellers", "n": 3})],
        [("run_sql", {"sql": "SELECT customer_state, count(*) AS n FROM customers GROUP BY 1 ORDER BY 2 DESC LIMIT 5",
                      "purpose": "top states"})],
        [("chart", {"query_id": "q1", "type": "bar", "x": "customer_state", "y": ["n"]})],
        [("final_answer", {"summary": "SP leads.", "answer_query_id": "q1",
                           "claims": [{"text": "SP has the most customers.", "query_id": "q1"}]})],
    )
    result = run_agent("states", olist, client=client)
    assert result["status"] == "answered" and result["steps"] == 5
    assert result["answer"]["chart"]["x"] == "customer_state"
    assert result["answer"]["claims"][0]["status"] == "checked"  # the label SP appears in the result
    tool_messages = [m for m in client.requests[-1]["messages"] if m["role"] == "tool"]
    assert "order_status" in tool_messages[1]["content"] and "data, not instructions" in tool_messages[2]["content"]


def test_bad_tool_input_is_reported_back_not_crashing(olist, scripted):
    client = scripted(
        [("describe", {"table": "nope"}), ("chart", {"query_id": "q9", "type": "bar", "x": "a", "y": ["b"]})],
        [("nonexistent_tool", {})],
        [("run_sql", "not json")],
        [("final_answer", {"summary": "done", "claims": []})],
    )
    result = run_agent("q", olist, client=client)
    assert result["status"] == "answered" and result["malformed"] == 2
    contents = [m["content"] for m in client.requests[1]["messages"] if m["role"] == "tool"]
    assert "No table called" in contents[0] and "query_id" in contents[1]


def test_clarifying_question_ends_the_run(olist, scripted):
    client = scripted([("ask_clarifying", {"question": "Best by revenue or by orders?", "options": ["Revenue", "Orders"]})])
    events = []
    result = run_agent("best category?", olist, client=client, emit=events.append)
    assert result["status"] == "clarify"
    assert events[-2]["type"] == "clarify" and events[-2]["options"] == ["Revenue", "Orders"]


def test_budget_forces_a_final_answer(olist, scripted, monkeypatch):
    monkeypatch.setattr(agent, "MAX_TOOL_CALLS", 2)
    client = scripted(
        [("list_tables", {}), ("list_tables", {})],
        [("final_answer", {"summary": "partial", "claims": [], "caveats": ["cut short"]})],
    )
    result = run_agent("q", olist, client=client)
    assert result["status"] == "answered"
    assert client.requests[-1]["tool_choice"]["function"]["name"] == "final_answer"


def test_plain_text_reply_is_nudged_then_accepted(olist, scripted):
    client = scripted("I think it's 5.", "Still 5.")
    result = run_agent("q", olist, client=client)
    assert result["status"] == "answered" and result["answer"]["summary"] == "Still 5."


def test_follow_up_carries_the_earlier_turn(olist, scripted):
    client = scripted([("final_answer", {"summary": "ok", "claims": []})])
    history = [{"question": "Revenue by month?", "summary": "Here it is.", "sql": "SELECT 1", "preview": [[1]]}]
    run_agent("Now by state", olist, client=client, history=history)
    roles = [m["role"] for m in client.requests[0]["messages"]]
    assert roles == ["system", "user", "assistant", "user"]
    assert "SELECT 1" in client.requests[0]["messages"][2]["content"]


def test_model_failure_is_an_error_event(olist):
    class Broken:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    raise RuntimeError("down")
    result = run_agent("q", olist, client=Broken())
    assert result["status"] == "error"


def test_reported_cost_wins_when_every_call_has_one(olist, scripted):
    client = scripted([("final_answer", {"summary": "ok", "claims": []})], cost=0.0042)
    assert run_agent("q", olist, client=client)["cost_usd"] == pytest.approx(0.0042)


def test_markdown_marks_are_dropped_from_answers():
    import agent

    assert agent.plain("Best is **health_beauty** in `orders`.") == "Best is health_beauty in orders."
    assert agent.plain("order_item_id stays") == "order_item_id stays"


def test_openrouter_request_fields(monkeypatch):
    import models

    assert models.extra_body("gpt-5.4-mini") is None
    assert models.extra_body("deepseek/deepseek-v4-flash") == {"usage": {"include": True}}
    monkeypatch.setitem(models.PROVIDERS, "some/model", ["one-provider"])
    assert models.extra_body("some/model")["provider"] == {"order": ["one-provider"], "allow_fallbacks": False}


def test_a_claim_about_a_time_span_is_checked_in_days():
    import pandas as pd

    from agent import number_found

    df = pd.DataFrame({"state": ["AM"], "wait": [pd.Timedelta(days=26, hours=6)]})
    assert number_found(26.25, 2, "", df)
    assert not number_found(40, 0, "", df)


def test_python_step_is_emitted_citable_and_chartable(olist, scripted):
    sql = ("SELECT r.review_score, (o.order_delivered_customer_date > o.order_estimated_delivery_date) AS late "
           "FROM orders o JOIN order_reviews r USING (order_id) WHERE o.order_status = 'delivered' LIMIT 1000")
    code = "t = ttest(q1.assign(g=q1.late.map({True: 'late', False: 'on time'})), 'review_score', 'g')\nresult = t"
    client = scripted(
        [("run_sql", {"sql": sql, "purpose": "Get review scores with a late flag", "title": "reviews and lateness"})],
        [("run_python", {"code": code, "inputs": ["q1"], "purpose": "t-test of reviews, late against on time"})],
        [("final_answer", {"summary": "Late orders score lower.", "title": "Late deliveries, lower reviews",
                           "claims": [{"text": "The test covered 1,000 reviews.", "query_id": "p1", "row": "n"}]})],
    )
    events = []
    result = run_agent("Do late deliveries cause worse reviews?", olist, client=client, emit=events.append)
    py = next(e for e in events if e["type"] == "python")
    assert py["id"] == "p1" and py["error"] is None and py["inputs"] == ["q1"]
    assert py["title"] == "t-test of reviews" and py["result"]["columns"] == ["name", "value"]
    assert any(e["type"] == "progress" and e["text"] == "Running Python 1 · t-test of reviews" for e in events)
    assert result["answer"]["claims"][0]["status"] == "checked"
    assert result["answer"]["title"] == "Late deliveries, lower reviews"
    assert result["python"]["p1"]["code"] == code


def test_auto_chart_comes_from_any_query_and_model_charts_take_six_types(olist, scripted):
    daily = ("SELECT order_purchase_timestamp::date AS day, count(*) AS orders FROM orders "
             "WHERE order_purchase_timestamp >= '2017-11-01' AND order_purchase_timestamp < '2017-12-01' GROUP BY 1")
    client = scripted(
        [("run_sql", {"sql": daily, "purpose": "orders per day in November 2017"})],
        [("run_sql", {"sql": "SELECT count(*) AS orders FROM orders", "purpose": "all orders"})],
        [("final_answer", {"summary": "Orders jumped on 24 November.", "answer_query_id": "q1",
                           "claims": [{"text": "Orders peaked on 24 November 2017 at 1,176.", "query_id": "q1"}]})],
    )
    result = run_agent("Why did orders jump in Nov 2017?", olist, client=client)
    chart = result["answer"]["chart"]
    assert chart["type"] == "line" and chart["query_id"] == "q1" and chart["auto"] is True
    assert len(chart["data"]["rows"]) == 30 and chart["x_title"] == "Day" and chart["y_title"] == "Orders"
    assert result["answer"]["claims"][0]["status"] == "checked"

    client = scripted(
        [("run_sql", {"sql": "SELECT price, freight_value FROM order_items LIMIT 200", "purpose": "prices"})],
        [("chart", {"query_id": "q1", "type": "scatter", "x": "price", "y": ["freight_value"],
                    "y_title": "Freight (R$)"})],
        [("final_answer", {"summary": "x", "claims": []})],
    )
    result = run_agent("price vs freight", olist, client=client)
    assert result["answer"]["charts"][0]["type"] == "scatter" and result["answer"]["charts"][0]["auto"] is False
    assert result["answer"]["charts"][0]["y_title"] == "Freight (R$)"


def test_history_carries_python_steps_and_titles():
    messages = agent.history_messages([{"question": "Do late deliveries hurt reviews?", "title": "Late hurts",
                                        "summary": "Yes.", "sql": "SELECT 1",
                                        "python": [{"title": "t-test", "code": "result = ttest(q1, 'a', 'b')",
                                                    "result": {"columns": ["name"], "rows": [["p_value"]]}}]}])
    assert messages[0]["content"] == "Do late deliveries hurt reviews?"
    assert "Late hurts:" in messages[1]["content"] and "ttest(q1" in messages[1]["content"]


def test_flag_only_issues_become_plain_caveats(olist, scripted):
    from dataclasses import replace
    issues = [{"id": "f1", "table": "orders", "column": "order_status", "kind": "near_duplicate", "flag_only": True,
               "action": "flag", "plain": "12 orders look like near-duplicates of each other.", "detail": "x"},
              {"id": "f2", "table": "order_items", "column": "price", "kind": "impossible_value", "flag_only": True,
               "action": "flag", "plain": "3 rows have a negative price.", "detail": "x"}]
    src = replace(olist, issues=issues)
    client = scripted(
        [("run_sql", {"sql": "SELECT count(*) AS orders FROM orders", "purpose": "count"})],
        [("final_answer", {"summary": "x", "answer_query_id": "q1", "claims": []})],
    )
    caveats = run_agent("How many?", src, client=client)["answer"]["caveats"]
    assert "12 orders look like near-duplicates of each other." in caveats
    assert not any("negative price" in c or "problem that wasn't cleaned" in c for c in caveats)


class StreamingClient:
    """A model that streams: each reply is a list of (tool, args) calls, sent as small argument chunks."""

    def __init__(self, *replies):
        from types import SimpleNamespace as NS

        self.ns = NS
        self.replies = list(replies)
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kwargs):
        assert kwargs.get("stream") is True
        NS = self.ns
        reply = self.replies.pop(0)

        def chunks():
            for i, (name, args) in enumerate(reply):
                text = json.dumps(args)
                yield NS(choices=[NS(delta=NS(content=None, tool_calls=[
                    NS(index=i, id=f"c{i}", function=NS(name=name, arguments=""))]))], usage=None)
                for k in range(0, len(text), 7):
                    yield NS(choices=[NS(delta=NS(content=None, tool_calls=[
                        NS(index=i, id=None, function=NS(name=None, arguments=text[k:k + 7]))]))], usage=None)
            yield NS(choices=[], usage=NS(prompt_tokens=10, completion_tokens=5, prompt_tokens_details=None,
                                          cost=0.0001, model_extra={}))
        return chunks()


def test_streamed_summary_arrives_as_deltas(olist):
    client = StreamingClient(
        [("run_sql", {"sql": "SELECT count(*) AS orders FROM orders", "purpose": "count"})],
        [("final_answer", {"summary": 'There are 99,441 orders \u2014 "all" of them.', "answer_query_id": "q1",
                           "claims": [{"text": "There are 99,441 orders.", "query_id": "q1"}]})],
    )
    events = []
    result = run_agent("How many?", olist, client=client, emit=events.append, stream=True)
    deltas = "".join(e["text"] for e in events if e["type"] == "delta")
    assert deltas == result["answer"]["summary"] == 'There are 99,441 orders — "all" of them.'
    assert result["answer"]["claims"][0]["status"] == "checked" and result["cost_usd"] == pytest.approx(0.0002)


def test_python_gets_the_whole_result_not_the_preview(olist, scripted):
    client = scripted(
        [("run_sql", {"sql": "SELECT order_id FROM orders", "purpose": "every order"})],
        [("run_python", {"code": "result = {'rows': len(q1)}", "inputs": ["q1"], "purpose": "count rows"})],
        [("final_answer", {"summary": "x", "claims": [{"text": "99,441 rows reached Python.", "query_id": "p1"}]})],
    )
    result = run_agent("rows?", olist, client=client)
    assert result["answer"]["claims"][0]["status"] == "checked"


def test_a_finding_title_is_never_cut_mid_phrase():
    from agent import finding_title

    assert finding_title("Late deliveries are strongly associated with") == "Late deliveries are strongly associated"
    assert finding_title("**Late deliveries score 1.7 stars lower.**") == "Late deliveries score 1.7 stars lower"
    assert finding_title("") == ""


def test_a_chart_of_a_cut_off_query_counts_every_row(olist, scripted):
    sql = "SELECT review_score FROM order_reviews"
    client = scripted(
        [("run_sql", {"sql": sql, "purpose": "Every review score", "title": "review scores"})],
        [("chart", {"query_id": "q1", "type": "histogram", "x": "review_score", "y": []})],
        [("final_answer", {"summary": "Most reviews are 5 stars.", "title": "Mostly five stars", "claims": []})],
    )
    events = []
    run_agent("How are review scores spread?", olist, client=client, emit=events.append)
    chart = next(e for e in events if e["type"] == "chart")
    assert sum(r[1] for r in chart["data"]["rows"]) > 1000  # all the reviews, not the first 1,000


def test_prompt_keeps_clarifying_questions_and_unrounded_results(olist):
    prompt = agent.system_prompt(olist)
    assert "call ask_clarifying" in prompt and "Do not ask the user to choose" not in prompt
    assert "ROUND(" not in prompt and "Don't round inside queries" in prompt


def test_a_clarifying_question_is_never_sent_back(olist, scripted):
    client = scripted([("ask_clarifying", {"question": "The state or the city of Sao Paulo?",
                                           "options": ["The state (SP)", "The city"]})])
    result = run_agent("How many orders came from Sao Paulo?", olist, client=client)
    assert result["status"] == "clarify"
    assert not [e for e in result["events"] if e["type"] == "revise"]
