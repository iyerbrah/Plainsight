"""The agent loop, with a scripted model: tools, guards, diagnostics, grounding, budgets."""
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
    assert [e["type"] for e in events] == ["start", "step", "query", "answer", "done"]
    assert result["input_tokens"] == 2000 and result["cached_tokens"] == 800
    # priced from the table: 1,200 uncached + 800 cached input, 200 output
    assert result["cost_usd"] == pytest.approx((1200 * 0.09 + 800 * 0.018 + 200 * 0.18) / 1e6)


def test_a_wrong_number_is_not_checked(olist, scripted):
    client = scripted(
        [("run_sql", {"sql": "SELECT count(*) AS orders FROM orders", "purpose": "count"})],
        [("final_answer", {"summary": "x", "claims": [{"text": "There are 120,000 orders.", "query_id": "q1"}]})],
    )
    result = run_agent("How many?", olist, client=client)
    assert result["answer"]["claims"][0]["status"] == "not checked"
    assert result["grounded"] == 0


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
