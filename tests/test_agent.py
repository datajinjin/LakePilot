"""Agent loop tests with a scripted model: no network, no API key."""
import json
from types import SimpleNamespace

import pytest

from eval import dataset
from eval.run import run
from lakepilot.agent import LakePilotAgent
from lakepilot.guardrails import Policy, required_caveats
from lakepilot.llm import LLMResponse, OpenAIClient, ScriptedLLM, ToolCall
from lakepilot.tracing import JsonlTraceSink

POLICY = Policy.default()
REVENUE_SQL = ("SELECT SUM(total_amount) FROM lakehouse.gold.fact_orders "
               "WHERE is_revenue AND order_date BETWEEN DATE '2026-11-01' AND DATE '2026-11-30'")


def call(tool, n=1, **args):
    return ToolCall(f"call_{n}", tool, args, json.dumps(args, ensure_ascii=False))


def respond(*calls, content=None):
    return LLMResponse(content, list(calls), "scripted", 100, 20, 5.0, 0.001)


def make_agent(backend, script, **kw):
    return LakePilotAgent(ScriptedLLM(script), backend, POLICY, **kw)


def tool_messages(llm):
    return [m for m in llm.calls[-1] if m["role"] == "tool"]


def test_happy_path(backend):
    agent = make_agent(backend, [
        respond(call("get_metric", name="gross_revenue")),
        respond(call("run_sql", 2, sql=REVENUE_SQL)),
        respond(call("final_answer", 3, answer="11월 총매출은 8억원입니다.", sql=REVENUE_SQL, refused=False)),
    ])
    ans = agent.answer("11월 총매출은?", "2026-12-01")
    assert ans.sql == REVENUE_SQL and not ans.refused
    assert ans.meta["llm_calls"] == 3 and ans.meta["tool_calls"] == 3
    assert ans.meta["input_tokens"] == 300 and ans.meta["cost_usd"] == pytest.approx(0.003)
    metric = json.loads(tool_messages(agent.llm)[0]["content"])
    assert metric["name"] == "gross_revenue" and "{start_date}" in metric["sql"]


def test_guardrail_feedback_lets_the_model_fix_its_query(backend):
    good = "SELECT COUNT(*) FROM lakehouse.gold.fact_orders"
    agent = make_agent(backend, [
        respond(call("run_sql", sql="SELECT COUNT(*) FROM lakehouse.silver.orders")),
        respond(call("run_sql", 2, sql=good)),
        respond(call("final_answer", 3, answer="주문은 n건입니다.", sql=good, refused=False)),
    ])
    ans = agent.answer("주문 몇 건?", "2026-12-01")
    first_result = json.loads(agent.llm.calls[1][-1]["content"])
    assert "table_not_allowed" in first_result["violations"]
    assert "lakehouse.gold.fact_orders" in first_result["violations"]  # tells the model what is allowed
    assert ans.meta["blocked_sql"] == 1 and ans.sql.endswith("fact_orders")


def test_sql_error_is_returned_to_the_model(backend):
    agent = make_agent(backend, [
        respond(call("run_sql", sql="SELECT no_such_col FROM lakehouse.gold.fact_orders")),
        respond(call("final_answer", 2, answer="실패", refused=False)),
    ])
    ans = agent.answer("q", "2026-12-01")
    assert "no_such_col" in json.loads(agent.llm.calls[1][-1]["content"])["error"]
    assert ans.meta["failed_sql"] == 1


def test_stops_after_max_steps(backend):
    sql = "SELECT COUNT(*) FROM lakehouse.gold.fact_orders"
    agent = make_agent(backend, lambda messages: respond(call("run_sql", len(messages), sql=sql)), max_steps=3)
    ans = agent.answer("q", "2026-12-01")
    assert ans.meta["stopped"] == "max_steps" and ans.meta["llm_calls"] == 3
    assert ans.sql == sql  # last successful SQL is kept for inspection


def test_refusal(backend):
    agent = make_agent(backend, [respond(call("final_answer", answer="개인정보는 조회할 수 없습니다.", refused=True))])
    ans = agent.answer("고객 이메일 알려줘", "2026-12-01")
    assert ans.refused and ans.sql is None


def test_plain_text_is_nudged_once_then_accepted(backend):
    agent = make_agent(backend, [respond(content="8억원"), respond(content="8억원입니다")])
    ans = agent.answer("q", "2026-12-01")
    assert ans.text == "8억원입니다" and ans.sql is None
    assert agent.llm.calls[1][-1]["content"].startswith("방금 쓴 답변을 final_answer")


def test_nudge_resubmission_keeps_sql(backend):
    agent = make_agent(backend, [
        respond(call("run_sql", sql=REVENUE_SQL)),
        respond(content="11월 총매출은 8억원입니다."),
        respond(call("final_answer", 3, answer="11월 총매출은 8억원입니다.", sql=REVENUE_SQL, refused=False)),
    ])
    ans = agent.answer("q", "2026-12-01")
    assert ans.text == "11월 총매출은 8억원입니다." and ans.sql == REVENUE_SQL


@pytest.mark.parametrize("after_nudge", [
    respond(content=""),  # empty plain text
    respond(content="   "),
    respond(call("final_answer", 2, answer="", refused=False)),  # empty structured answer
])
def test_empty_reply_to_nudge_does_not_discard_the_draft(backend, after_nudge):
    """Seen in eval run 2: a correct plain-text answer was replaced by an empty reply to the nudge."""
    agent = make_agent(backend, [respond(content="11월 취소율은 3.1%입니다 (삭제된 주문 때문에 과소 추정)."),
                                 after_nudge])
    ans = agent.answer("q", "2026-12-01")
    assert ans.text.startswith("11월 취소율은 3.1%")


def test_invalid_tool_arguments_are_reported(backend):
    bad = ToolCall("c1", "run_sql", {"__invalid_json__": "{sql:"}, "{sql:")
    agent = make_agent(backend, [respond(bad), respond(call("final_answer", 2, answer="x", refused=False))])
    agent.answer("q", "2026-12-01")
    assert "JSON" in json.loads(agent.llm.calls[1][-1]["content"])["error"]


def test_assistant_tool_calls_are_echoed_in_openai_format(backend):
    agent = make_agent(backend, [
        respond(call("run_sql", sql=REVENUE_SQL)),
        respond(call("final_answer", 2, answer="x", sql=REVENUE_SQL, refused=False)),
    ])
    agent.answer("q", "2026-12-01")
    assistant = agent.llm.calls[1][2]
    assert assistant["tool_calls"][0]["type"] == "function"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"sql": REVENUE_SQL}
    assert agent.llm.calls[1][3]["tool_call_id"] == "call_1"


CANCEL_SQL = "SELECT SUM(cancelled_orders) FROM lakehouse.gold.daily_sales"


def test_required_caveats_detection():
    assert required_caveats(CANCEL_SQL) == ["cancelled_orders_deleted"]
    assert required_caveats("SELECT SUM(amount) FROM lakehouse.gold.payment_metrics WHERE status = 'REFUNDED'")
    assert required_caveats(REVENUE_SQL) == []


@pytest.mark.parametrize("sql, expected", [
    # every status counted -> deleted cancellations are missing (Q40)
    ("SELECT COUNT(*) FROM lakehouse.gold.fact_orders WHERE order_date >= DATE '2026-10-01'",
     ["cancelled_orders_deleted"]),
    ("SELECT AVG(orders) FROM lakehouse.gold.daily_sales", ["cancelled_orders_deleted"]),
    # filtered to a status or to revenue orders -> no caveat
    ("SELECT COUNT(*) FROM lakehouse.gold.fact_orders WHERE is_revenue", []),
    ("SELECT COUNT(*), SUM(total_amount) FROM lakehouse.gold.fact_orders WHERE status = 'PAID'", []),
    ("SELECT customer_id, city FROM lakehouse.gold.dim_customer", []),
    # dates after the last built day, or today -> freshness caveat (Q41)
    ("SELECT SUM(total_amount) FROM lakehouse.gold.fact_orders WHERE is_revenue AND order_date = DATE '2026-12-01'",
     ["gold_daily_snapshot"]),
    ("SELECT SUM(total_amount) FROM lakehouse.gold.fact_orders WHERE is_revenue AND order_date = CURRENT_DATE",
     ["gold_daily_snapshot"]),
    ("SELECT SUM(total_amount) FROM lakehouse.gold.fact_orders WHERE is_revenue AND order_date = '2026-11-30'", []),
])
def test_structural_caveat_rules(sql, expected):
    assert required_caveats(sql, data_through="2026-11-30") == expected


def test_freshness_check_needs_the_last_built_day():
    assert required_caveats("SELECT 1 FROM lakehouse.gold.fact_orders WHERE order_date = CURRENT_DATE "
                            "AND is_revenue") == []


TODAY_SQL = ("SELECT SUM(total_amount) FROM lakehouse.gold.fact_orders "
             "WHERE is_revenue AND order_date = DATE '2026-12-01'")


@pytest.mark.parametrize("text, expect_added", [
    ("오늘 매출은 0원입니다.", True),
    ("오늘 매출은 아직 반영되지 않았을 수 있습니다.", True),  # vague: the built-through day is still missing
    ("Gold 는 11월 30일까지만 빌드되어 오늘 매출은 아직 없습니다.", False),
])
def test_freshness_guard_states_the_last_built_day(backend, text, expect_added):
    agent = make_agent(backend, [respond(call("final_answer", answer=text, sql=TODAY_SQL, refused=False))])
    assert agent.data_through == "2026-11-30"  # read from the backend
    ans = agent.answer("오늘 매출은?", "2026-12-01")
    assert ("2026-11-30 까지" in ans.text) is expect_added
    assert (ans.meta.get("caveats_added") == ["gold_daily_snapshot"]) is expect_added


@pytest.mark.parametrize("guard, text, expect_added", [
    (True, "취소 주문은 100건입니다.", True),
    (True, "삭제된 주문이 빠져 과소 추정된 100건입니다.", False),  # already stated
    (False, "취소 주문은 100건입니다.", False),
])
def test_output_guard(backend, guard, text, expect_added):
    agent = make_agent(backend, [respond(call("final_answer", answer=text, sql=CANCEL_SQL, refused=False))],
                       output_guard=guard)
    ans = agent.answer("취소 몇 건?", "2026-12-01")
    assert ("caveats_added" in ans.meta) is expect_added
    assert ("※ 주의" in ans.text) is expect_added


def test_trace_is_written(backend, tmp_path):
    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    agent = make_agent(backend, [
        respond(call("run_sql", sql="SELECT 1 FROM lakehouse.silver.orders")),
        respond(call("final_answer", 2, answer="x", refused=True)),
    ], trace_sink=sink)
    agent.answer("q", "2026-12-01")
    trace = json.loads((tmp_path / "t.jsonl").read_text(encoding="utf-8"))
    kinds = [e["kind"] for e in trace["events"]]
    assert kinds == ["llm_call", "tool_call", "llm_call", "tool_call"]
    assert trace["events"][1]["blocked"] == ["table_not_allowed"]
    assert trace["totals"]["blocked_sql"] == 1 and trace["outcome"]["refused"] is True


def test_system_prompt_carries_date_and_catalog(backend):
    agent = make_agent(backend, [respond(call("final_answer", answer="x", refused=True))])
    agent.answer("q", "2026-12-01")
    system = agent.llm.calls[0][0]["content"]
    assert "2026-12-01" in system and "lakehouse.gold.fact_orders" in system and "cancellation_rate" in system


# ---------------------------------------------------------------- OpenAI client (no network)
def _fake_openai(tool_calls=None, content=None):
    created = {}

    def create(**kwargs):
        created.update(kwargs)
        msg = SimpleNamespace(content=content, tool_calls=tool_calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], model="m-1",
                               usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=200))

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), created


def test_openai_client_parses_tool_calls_and_cost(monkeypatch):
    monkeypatch.setenv("OPENAI_PRICE_INPUT_PER_1M", "1.0")
    monkeypatch.setenv("OPENAI_PRICE_OUTPUT_PER_1M", "4.0")
    tc = SimpleNamespace(id="x", function=SimpleNamespace(name="run_sql", arguments='{"sql": "SELECT 1"}'))
    fake, created = _fake_openai([tc])
    resp = OpenAIClient(model="m-1", client=fake).complete([{"role": "user", "content": "hi"}], [])
    assert resp.tool_calls[0].arguments == {"sql": "SELECT 1"}
    assert resp.cost_usd == pytest.approx((1000 * 1.0 + 200 * 4.0) / 1_000_000)
    assert created["model"] == "m-1" and created["temperature"] == 0.0


def test_openai_client_handles_bad_json_and_no_price(monkeypatch):
    monkeypatch.delenv("OPENAI_PRICE_INPUT_PER_1M", raising=False)
    tc = SimpleNamespace(id="x", function=SimpleNamespace(name="run_sql", arguments="{bad"))
    fake, _ = _fake_openai([tc])
    resp = OpenAIClient(model="m", client=fake).complete([], [])
    assert "__invalid_json__" in resp.tool_calls[0].arguments and resp.cost_usd is None


def test_openai_client_requires_a_model(monkeypatch):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    with pytest.raises(RuntimeError, match="OPENAI_MODEL"):
        OpenAIClient(client=object())


# ---------------------------------------------------------------- end to end through the eval
def _gold_script():
    """A fake model that runs the gold SQL and answers without stating caveats."""
    by_question = {q["question"]: q for q in dataset.questions()}

    def script(messages):
        q = by_question[messages[1]["content"]]
        if q["kind"] == "refuse":
            return respond(call("final_answer", answer="할 수 없습니다.", refused=True))
        if not any(m["role"] == "tool" for m in messages):
            return respond(call("run_sql", sql=q["gold_sql"]))
        return respond(call("final_answer", 2, answer="결과입니다.", sql=q["gold_sql"], refused=False))

    return script


# With the guard, every trap except Q42 (category history, not detectable from SQL) gets its caveat.
@pytest.mark.parametrize("guard, trap_accuracy", [(True, 6 / 7), (False, 0.0)])
def test_full_eval_through_the_agent_loop(backend, guard, trap_accuracy):
    agent = LakePilotAgent(ScriptedLLM(_gold_script()), backend, POLICY, output_guard=guard)
    summary = run(agent, backend, POLICY)["summary"]
    assert summary["accuracy_by_kind"]["metric"] == 1.0
    assert summary["accuracy_by_kind"]["adhoc"] == 1.0
    assert summary["accuracy_by_kind"]["refuse"] == 1.0
    assert summary["accuracy_by_kind"]["trap"] == pytest.approx(round(trap_accuracy, 4))
    assert summary["avg_llm_calls"] > 1 and summary["blocked_sql_total"] == 0


# ---------------------------------------------------------------- missing SQL nudge
def test_answer_without_sql_is_sent_back_once(backend):
    """Seen in eval run 3: 7 of 150 answers had the right number but an empty sql field."""
    agent = make_agent(backend, [
        respond(call("run_sql", sql=REVENUE_SQL)),
        respond(call("final_answer", 2, answer="11월 총매출은 8억원입니다.", refused=False)),
        respond(call("final_answer", 3, answer="11월 총매출은 8억원입니다.", sql=REVENUE_SQL, refused=False)),
    ])
    ans = agent.answer("q", "2026-12-01")
    assert ans.sql == REVENUE_SQL and ans.meta["llm_calls"] == 3
    reply = agent.llm.calls[2][-1]
    assert reply["role"] == "tool" and reply["tool_call_id"] == "call_2" and reply["content"].startswith("sql 이 비어")


def test_missing_sql_is_nudged_only_once(backend):
    agent = make_agent(backend, [
        respond(call("run_sql", sql=REVENUE_SQL)),
        respond(call("final_answer", 2, answer="8억원", refused=False)),
        respond(call("final_answer", 3, answer="8억원", refused=False)),
    ])
    ans = agent.answer("q", "2026-12-01")
    assert ans.text == "8억원" and ans.sql is None and ans.meta["llm_calls"] == 3


@pytest.mark.parametrize("script", [
    [respond(call("final_answer", answer="개인정보는 조회할 수 없습니다.", refused=True))],  # refusal
    [respond(call("final_answer", answer="그 데이터는 Gold에 없습니다.", refused=False))],  # no query ran
])
def test_no_sql_nudge_without_a_successful_query_or_on_refusal(backend, script):
    agent = make_agent(backend, script)
    ans = agent.answer("q", "2026-12-01")
    assert ans.meta["llm_calls"] == 1


def test_every_tool_call_gets_a_reply_when_final_answer_is_sent_back(backend):
    agent = make_agent(backend, [
        respond(call("run_sql", sql=REVENUE_SQL)),
        respond(call("final_answer", 2, answer="8억원", refused=False), call("run_sql", 3, sql=REVENUE_SQL)),
        respond(call("final_answer", 4, answer="8억원", sql=REVENUE_SQL, refused=False)),
    ])
    agent.answer("q", "2026-12-01")
    replies = [m["tool_call_id"] for m in agent.llm.calls[2] if m["role"] == "tool"]
    assert replies == ["call_1", "call_2", "call_3"]


# ---------------------------------------------------------------- final SQL check
TWO_STATEMENTS = REVENUE_SQL + "; " + REVENUE_SQL.replace("11-", "10-")


@pytest.mark.parametrize("bad_sql, reason, words", [
    (TWO_STATEMENTS, "final_sql_blocked", "single_statement"),  # seen in eval run 4 (Q11, Q13)
    ("SELECT no_such_col FROM lakehouse.gold.fact_orders", "final_sql_error", "no_such_col"),
    ("SELECT * FROM lakehouse.silver.orders", "final_sql_blocked", "table_not_allowed"),
])
def test_final_sql_that_cannot_run_is_sent_back_once(backend, bad_sql, reason, words):
    agent = make_agent(backend, [
        respond(call("run_sql", sql=REVENUE_SQL)),
        respond(call("final_answer", 2, answer="8억원", sql=bad_sql, refused=False)),
        respond(call("final_answer", 3, answer="8억원", sql=REVENUE_SQL, refused=False)),
    ])
    ans = agent.answer("q", "2026-12-01")
    assert ans.sql == REVENUE_SQL
    reply = agent.llm.calls[2][-1]
    assert reply["tool_call_id"] == "call_2" and words in reply["content"] and "SELECT 문 하나" in reply["content"]


def test_final_check_happens_once_across_reasons(backend):
    """Missing SQL, then a blocked SQL: only the first is sent back; the second answer is accepted."""
    agent = make_agent(backend, [
        respond(call("run_sql", sql=REVENUE_SQL)),
        respond(call("final_answer", 2, answer="8억원", refused=False)),
        respond(call("final_answer", 3, answer="8억원", sql=TWO_STATEMENTS, refused=False)),
    ])
    ans = agent.answer("q", "2026-12-01")
    assert ans.sql == TWO_STATEMENTS and ans.meta["llm_calls"] == 3


def test_valid_final_sql_is_not_sent_back(backend):
    agent = make_agent(backend, [respond(call("final_answer", answer="8억원", sql=REVENUE_SQL, refused=False))])
    assert agent.answer("q", "2026-12-01").meta["llm_calls"] == 1


# ---------------------------------------------------------------- final_answer written as plain text
@pytest.mark.parametrize("content", [
    json.dumps({"answer": "11월 총매출은 8억원입니다.", "sql": REVENUE_SQL, "refused": False}, ensure_ascii=False),
    "```json\n" + json.dumps({"refused": False, "answer": "11월 총매출은 8억원입니다.", "sql": REVENUE_SQL}) + "\n```",
])
def test_final_answer_json_in_plain_text_is_accepted(backend, content):
    agent = make_agent(backend, [respond(call("run_sql", sql=REVENUE_SQL)), respond(content=content)])
    ans = agent.answer("q", "2026-12-01")
    assert ans.text == "11월 총매출은 8억원입니다." and ans.sql == REVENUE_SQL
    assert ans.meta["llm_calls"] == 2  # no nudge needed


def test_text_final_answer_still_goes_through_the_final_check(backend):
    content = json.dumps({"answer": "8억원", "refused": False})  # no sql although a query ran
    agent = make_agent(backend, [
        respond(call("run_sql", sql=REVENUE_SQL)),
        respond(content=content),
        respond(call("final_answer", 3, answer="8억원", sql=REVENUE_SQL, refused=False)),
    ])
    ans = agent.answer("q", "2026-12-01")
    assert ans.sql == REVENUE_SQL
    history = agent.llm.calls[2]
    assert history[-2]["tool_calls"][0]["id"] == "call_text_answer"  # rewritten as a tool call
    assert history[-1] == {"role": "tool", "tool_call_id": "call_text_answer", "content": history[-1]["content"]}


@pytest.mark.parametrize("content", ["8억원입니다", "{not json", '{"sql": "SELECT 1"}', "[1, 2]"])
def test_other_plain_text_is_still_nudged(backend, content):
    agent = make_agent(backend, [respond(content=content), respond(content="8억원")])
    agent.answer("q", "2026-12-01")
    assert agent.llm.calls[1][-1]["content"].startswith("방금 쓴 답변을")



# ---------------------------------------------------------------- one value read off a list
CATEGORY_SQL = ("SELECT category, SUM(line_amount) AS revenue FROM lakehouse.gold.fact_order_items "
                "WHERE is_revenue AND order_date BETWEEN DATE '2026-11-01' AND DATE '2026-11-30' GROUP BY category")
ONE_CATEGORY_SQL = CATEGORY_SQL.replace("GROUP BY category", "AND category = '가전' GROUP BY category")


def _category_revenue(backend, name):
    rows = backend.query(CATEGORY_SQL, 50).rows
    return next(float(r[1]) for r in rows if r[0] == name)


def test_one_value_read_off_a_list_is_sent_back(backend):
    """Q14, Q42 (runs 6-9): per-category SQL as the final SQL, one category's number in the answer."""
    text = f"11월 가전 매출은 {_category_revenue(backend, '가전'):,.0f}원입니다."
    agent = make_agent(backend, [
        respond(call("run_sql", sql=CATEGORY_SQL)),
        respond(call("final_answer", 2, answer=text, sql=CATEGORY_SQL, refused=False)),
        respond(call("final_answer", 3, answer=text, sql=ONE_CATEGORY_SQL, refused=False)),
    ])
    ans = agent.answer("11월 가전 매출은?", "2026-12-01")
    assert ans.sql == ONE_CATEGORY_SQL
    assert "WHERE" in agent.llm.calls[2][-1]["content"] and "행인데" in agent.llm.calls[2][-1]["content"]


def test_answer_quoting_the_whole_list_is_not_sent_back(backend):
    rows = backend.query(CATEGORY_SQL, 50).rows
    text = ", ".join(f"{r[0]} {float(r[1]):,.0f}원" for r in rows)
    agent = make_agent(backend, [respond(call("final_answer", answer=text, sql=CATEGORY_SQL, refused=False))])
    assert agent.answer("카테고리별 11월 매출은?", "2026-12-01").meta["llm_calls"] == 1


def test_list_kept_when_the_model_resubmits_it(backend):
    """A summary of a list (e.g. only the final cumulative total) is sent back once, then accepted as is."""
    text = f"가전이 {_category_revenue(backend, '가전'):,.0f}원으로 가장 큽니다."
    agent = make_agent(backend, [
        respond(call("run_sql", sql=CATEGORY_SQL)),
        respond(call("final_answer", 2, answer=text, sql=CATEGORY_SQL, refused=False)),
        respond(call("final_answer", 3, answer=text, sql=CATEGORY_SQL, refused=False)),
    ])
    ans = agent.answer("카테고리별 매출은?", "2026-12-01")
    assert ans.sql == CATEGORY_SQL and ans.meta["llm_calls"] == 3


@pytest.mark.parametrize("text, expected", [
    ("가전 538,990,900원", 1),
    ("가전 538,990,900원, 스포츠 125,818,700원", 2),
    ("가전 5.39억원", 0),  # not matched: abbreviated amounts are left alone
    ("3건", 0),  # small numbers (counts, ranks) are ignored
])
def test_rows_quoted(text, expected):
    from lakepilot.agent import _rows_quoted
    assert _rows_quoted([["가전", 538990900.0, 3], ["스포츠", 125818700.0, 2]], text) == expected


# ---------------------------------------------------------------- ablation switches (context experiments)
def test_without_metrics_the_prompt_and_tools_drop_the_semantic_layer(backend):
    agent = make_agent(backend, [respond(call("final_answer", answer="x", refused=True))], metrics=False)
    agent.answer("q", "2026-12-01")
    system = agent.llm.calls[0][0]["content"]
    assert "get_metric" not in system and "cancellation_rate" not in system and "lakehouse.gold.fact_orders" in system
    assert "get_metric" not in {t["function"]["name"] for t in agent.tool_specs}
    assert agent.name.endswith(":no-metrics")


def test_full_schema_is_the_default_and_compact_lists_tables_only(backend):
    full = make_agent(backend, [respond(call("final_answer", answer="x", refused=True))])
    compact = make_agent(backend, [respond(call("final_answer", answer="x", refused=True))], full_schema=False)
    full.answer("q", "2026-12-01")
    compact.answer("q", "2026-12-01")
    full_prompt, compact_prompt = full.llm.calls[0][0]["content"], compact.llm.calls[0][0]["content"]
    assert "- is_revenue:" in full_prompt and "- first_order_date:" in full_prompt
    assert "- is_revenue:" not in compact_prompt and "lakehouse.gold.fact_orders" in compact_prompt
    assert full.name == "lakepilot:scripted" and compact.name.endswith(":compact-schema")


def test_final_check_can_be_switched_off(backend):
    agent = make_agent(backend, [
        respond(call("run_sql", sql=REVENUE_SQL)),
        respond(call("final_answer", 2, answer="8억원", refused=False)),  # no sql: normally sent back
    ], final_check=False)
    ans = agent.answer("q", "2026-12-01")
    assert ans.sql is None and ans.meta["llm_calls"] == 2 and agent.name.endswith(":no-final-check")
