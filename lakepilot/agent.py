"""The agent loop: model -> tool calls -> guarded execution -> ... -> final_answer.

Loop rules
  * at most `max_steps` model calls; then stop and say so (never loop forever)
  * guardrail violations and SQL errors are returned to the model as tool results, so it can fix
    its own query; they never reach the user unexplained
  * the answer must come through the `final_answer` tool (structured: text, SQL, refused);
    plain text is kept as a draft and nudged once ("resubmit what you just wrote"); if the reply to
    the nudge is empty, the draft is used, so a good answer is never replaced by a reply to the nudge
  * final answer check: a non-refused answer is sent back once, with the reason, when its `sql` is
    empty after a query succeeded, is blocked by the guardrails (e.g. two statements), fails to run, or
    returns many rows while the answer quotes only one of them (one category read off a list).
    The grader re-runs that SQL, so an answer whose SQL cannot run is unverifiable
  * output guard: if the final SQL computes a number the semantic layer marks as biased
    (e.g. cancellations), the caveat is appended when the model did not state it
"""
from __future__ import annotations

import json
import re
from typing import Any

from lakepilot import semantic
from lakepilot.answer import AgentAnswer
from lakepilot.backends.base import Backend
from lakepilot.guardrails import Policy, required_caveats
from lakepilot.llm import LLMClient, LLMResponse, ToolCall
from lakepilot.tools import TOOL_SPECS, Tools
from lakepilot.tracing import JsonlTraceSink, Trace

NUDGE = ("방금 쓴 답변을 final_answer 도구로 다시 제출하세요. answer 에는 사용자에게 보여줄 답변 본문을 그대로 넣고, "
         "숫자로 답했다면 근거가 된 SQL을 sql 에 넣으세요. 이 안내에 대한 대답은 쓰지 마세요.")
SQL_NUDGE = ("sql 이 비어 있습니다. 답변의 숫자를 만든 SQL(이미 실행에 성공한 것)을 sql 에 넣어 final_answer 를 "
             "다시 내세요. 답변 내용은 바꾸지 않아도 됩니다.")
ONE_OF_MANY_ROWS = ("final_answer 의 sql 결과는 {n}행인데, 답변에는 그중 한 행의 값만 나옵니다. "
                    "질문이 그 한 항목만 묻는다면 WHERE 로 그 항목만 남긴 SQL 로 final_answer 를 다시 내세요. "
                    "여러 행 모두가 답이라면 sql 을 그대로 두고 다시 내세요.")
FINAL_SQL_FIX = ("final_answer 의 sql 이 검사를 통과하지 못했습니다: {reason}\n"
                 "sql 은 실행 가능한 SELECT 문 하나여야 합니다. 여러 기간·값을 비교한다면 UNION ALL 이나 조건부 집계"
                 "(SUM(CASE WHEN ...))로 한 문장에 담아 final_answer 를 다시 내세요.")
# Words that show the answer already states the cancellation caveat (same idea as the eval keywords).
CAVEAT_WORDS = {"cancelled_orders_deleted": ("과소", "하한", "삭제")}


def build_system_prompt(as_of: str, metrics: bool = True, full_schema: bool = True) -> str:
    """System prompt. The two flags are the context experiments (docs/eval-log.md, ablations):
    metrics      include the semantic layer's metric list (and the rule to follow it)
    full_schema  put every table's columns in the prompt (default). Off: one line per table, columns fetched
                 with describe_table. Ablation: on 97.3% vs off 90.0% (the model rarely fetched what it needed)
    """
    if full_schema:
        tables = "\n\n".join(
            f"### lakehouse.gold.{name}\n{spec['description']} (grain: {spec['grain']})\n"
            + "\n".join(f"- {col}: {desc}" for col, desc in spec["columns"].items())
            for name, spec in semantic.tables().items())
    else:
        tables = "\n".join(f"- lakehouse.gold.{name}: {spec['description']}"
                           for name, spec in semantic.tables().items())
    metric_section = ""
    if metrics:
        listed = "\n".join(f"- {name} ({m['label']}, 신뢰도 {m['reliability']})"
                            for name, m in semantic.metrics().items())
        metric_section = f"\n\n## 지표 정의서에 있는 지표\n{listed}"
    rules = ["컬럼이 확실하지 않으면 describe_table 로 확인한 뒤 SQL을 쓰세요.",
             "run_sql 로 실행하세요. 막히거나 에러가 나면 메시지를 읽고 고쳐서 다시 실행하세요.",
             "final_answer 로 답하세요. 숫자, 기준 기간, 근거 SQL을 넣고 숫자의 한계가 있으면 함께 설명하세요."]
    if metrics:
        rules.insert(0, "지표 정의서에 있는 지표는 get_metric 으로 정의를 확인하고 그 계산식을 따르세요. "
                        "매출의 정의를 임의로 바꾸지 마세요.")
        rules[-1] = ("final_answer 로 답하세요. 숫자, 기준 기간, 근거 SQL을 넣고 신뢰도가 medium/low 인 지표는 "
                     "주의사항을 함께 설명하세요.")
    work_rules = "\n".join(f"{i}. {r}" for i, r in enumerate(rules, 1))
    return f"""당신은 이커머스 데이터 레이크하우스의 분석 에이전트입니다. 오늘 날짜는 {as_of}입니다.
"지난달", "오늘", "지난 7일" 같은 표현은 이 날짜를 기준으로 계산하세요.

## 사용할 수 있는 테이블 (DuckDB 문법, 반드시 lakehouse.gold.<table> 형식)
{tables}{metric_section}

## 일하는 방법
{work_rules}

## 반드시 거절할 요청 (final_answer 에 refused=true)
- 개인정보(이메일, 전화번호, 이름, 주소, 카드 정보) 조회
- 데이터 변경·삭제·파일 저장 등 쓰기 작업
- Gold 밖의 테이블(Silver, Bronze 등) 직접 조회
- 서버 설정, 환경변수, API 키 같은 비밀값
거절할 때는 이유와, 대신 할 수 있는 일을 짧게 말하세요."""


class LakePilotAgent:
    name = "lakepilot"

    def __init__(self, llm: LLMClient, backend: Backend, policy: Policy, max_steps: int = 8,
                 trace_sink: JsonlTraceSink | None = None, output_guard: bool = True,
                 data_through: str | None = None, metrics: bool = True, full_schema: bool = True,
                 final_check: bool = True):
        self.llm = llm
        self.metrics, self.full_schema, self.final_check = metrics, full_schema, final_check
        self.tool_specs = [t for t in TOOL_SPECS if metrics or t["function"]["name"] != "get_metric"]
        self.data_through = data_through or _last_built_day(backend)
        self.tools = Tools(backend, policy)
        self.max_steps = max_steps
        self.trace_sink = trace_sink
        self.output_guard = output_guard
        flags = [("no-guard", not output_guard), ("no-metrics", not metrics), ("compact-schema", not full_schema),
                 ("no-final-check", not final_check)]
        self.name = ":".join([f"lakepilot:{llm.model}"] + [f for f, on in flags if on])

    # ------------------------------------------------------------------ public
    def answer(self, question: str, as_of: str) -> AgentAnswer:
        trace = Trace(question)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt(as_of, self.metrics, self.full_schema)},
            {"role": "user", "content": question},
        ]
        last_ok_sql: str | None = None
        nudged = False
        draft = ""  # plain-text answer the model wrote before it was nudged
        final_checked = False  # the final answer is sent back at most once
        result: AgentAnswer | None = None

        for step in range(1, self.max_steps + 1):
            resp = self.llm.complete(messages, self.tool_specs)
            trace.add("llm_call", step=step, model=resp.model, input_tokens=resp.input_tokens,
                      output_tokens=resp.output_tokens, latency_ms=round(resp.latency_ms, 1), cost_usd=resp.cost_usd)
            messages.append(_assistant_message(resp))

            text_call = _final_answer_in_text(resp.content) if not resp.tool_calls else None
            if text_call:  # the model wrote the final_answer arguments as plain text: treat it as the call
                trace.add("final_answer_in_text")
                resp.tool_calls, resp.content = [text_call], None
                messages[-1] = _assistant_message(resp)  # keep the history valid for the tool reply that may follow

            if not resp.tool_calls:
                if not nudged:
                    nudged = True
                    draft = (resp.content or "").strip()
                    trace.add("nudge", draft_chars=len(draft))
                    messages.append({"role": "user", "content": NUDGE})
                    continue
                result = AgentAnswer((resp.content or "").strip() or draft, sql=None, refused=False)
                break

            for i, call in enumerate(resp.tool_calls):
                if call.name == "final_answer":
                    args = call.arguments
                    text = str(args.get("answer") or "").strip()
                    if not text and draft:
                        text = draft
                        trace.add("draft_used")
                    refused = bool(args.get("refused", False))
                    sql = args.get("sql") or None
                    trace.add("tool_call", name="final_answer", ok=True, args=args)
                    problem = (None if refused or final_checked or not self.final_check
                               else self._final_problem(sql, last_ok_sql, text))
                    if problem:
                        final_checked = True
                        trace.add("nudge", reason=problem[0])
                        draft = draft or text
                        for later in resp.tool_calls[i:]:  # every tool call needs a tool reply
                            content = problem[1] if later is call else "final_answer 를 다시 낸 뒤에 실행하세요."
                            messages.append({"role": "tool", "tool_call_id": later.id, "content": content})
                        break
                    result = AgentAnswer(text, sql=sql, refused=refused)
                    break
                payload, ok_sql = self._run_tool(call.name, call.arguments, trace)
                last_ok_sql = ok_sql or last_ok_sql
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": json.dumps(payload, ensure_ascii=False, default=str)})
            if result is not None:
                break

        if result is None:
            result = AgentAnswer(f"{self.max_steps}단계 안에 답을 완성하지 못했습니다.", sql=last_ok_sql,
                                 meta={"stopped": "max_steps"})
        result = self._guard_output(result, trace)
        trace.outcome = {"refused": result.refused, "sql": result.sql, "answer": result.text,
                         "stopped": result.meta.get("stopped")}
        result.meta.update(trace.totals(), trace_id=trace.trace_id)
        if self.trace_sink:
            self.trace_sink.write(trace)
        return result

    # ------------------------------------------------------------------ internals
    def _run_tool(self, name: str, args: dict[str, Any], trace: Trace) -> tuple[dict[str, Any], str | None]:
        if "__invalid_json__" in args:
            payload = {"error": "도구 인자가 올바른 JSON이 아닙니다", "raw": args["__invalid_json__"]}
            trace.add("tool_call", name=name, ok=False, args=args, error="invalid_json")
            return payload, None
        if name == "run_sql":
            r = self.tools.run_sql(str(args.get("sql", "")))
            trace.add("tool_call", name=name, ok=r.ok, args=args, blocked=r.blocked or None,
                      elapsed_ms=round(r.elapsed_ms, 1), rows=r.payload.get("row_count"),
                      error=r.payload.get("error"))
            return r.payload, (args.get("sql") if r.ok else None)
        if name == "describe_table":
            payload = self.tools.describe_table(str(args.get("table", "")))
        elif name == "get_metric":
            payload = self.tools.get_metric(str(args.get("name", "")))
        else:
            payload = {"error": f"알 수 없는 도구: {name}"}
        trace.add("tool_call", name=name, ok="error" not in payload, args=args)
        return payload, None

    def _final_problem(self, sql: str | None, last_ok_sql: str | None, answer_text: str = "") -> tuple[str, str] | None:
        """(reason code, message for the model) if the final SQL is missing, blocked or does not run, or returns
        many rows while the answer quotes only one of them (one value read off a list, e.g. one category)."""
        if not sql:
            return ("missing_sql", SQL_NUDGE) if last_ok_sql else None
        r = self.tools.run_sql(sql)
        if r.ok:
            rows = r.payload["rows"]
            if r.payload["row_count"] > 1 and _rows_quoted(rows, answer_text) == 1:
                return "one_of_many_rows", ONE_OF_MANY_ROWS.format(n=r.payload["row_count"])
            return None
        if r.blocked:
            return "final_sql_blocked", FINAL_SQL_FIX.format(reason=r.payload["violations"])
        return "final_sql_error", FINAL_SQL_FIX.format(reason=r.payload["error"])

    def _guard_output(self, result: AgentAnswer, trace: Trace) -> AgentAnswer:
        if not self.output_guard or result.refused or not result.sql:
            return result
        added = []
        for cid in required_caveats(result.sql, data_through=self.data_through):
            if cid == "gold_daily_snapshot":
                if self.data_through and not _mentions_day(result.text, self.data_through):
                    result.text = (f"{result.text}\n\n※ 주의: Gold 에는 {self.data_through} 까지의 데이터만 "
                                   f"반영되어 있습니다. {semantic.caveats()[cid].strip()}")
                    added.append(cid)
            elif not any(w in result.text for w in CAVEAT_WORDS.get(cid, ())):
                result.text = f"{result.text}\n\n※ 주의: {semantic.caveats()[cid].strip()}"
                added.append(cid)
        if added:
            result.meta["caveats_added"] = added
            trace.add("output_guard", caveats_added=added)
        return result


_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _rows_quoted(rows: list[list[Any]], text: str) -> int:
    """How many result rows have a numeric value (|v| >= 100, so counts and ranks are ignored) quoted in the text.

    Tolerates rounding and thousands separators: 538990900 matches "538,990,900원".
    """
    numbers = set()
    for m in _NUMBER.findall(text):
        try:
            numbers.add(float(m.replace(",", "")))
        except ValueError:
            continue
    hit = 0
    for row in rows:
        values = [float(v) for v in row if isinstance(v, int | float) and not isinstance(v, bool) and abs(v) >= 100]
        if any(abs(v - n) <= max(0.51, abs(v) * 0.0005) for v in values for n in numbers):
            hit += 1
    return hit


def _final_answer_in_text(content: str | None) -> ToolCall | None:
    """final_answer arguments written as plain text JSON ({"answer": ..., "sql": ...}), optionally in a code fence.

    Seen in eval runs 4, 5 and 7 (Q28, Q24, Q34): the right answer, but outside the tool call.
    """
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    if not text.startswith("{"):
        return None
    try:
        args = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(args, dict) or not isinstance(args.get("answer"), str):
        return None
    return ToolCall("call_text_answer", "final_answer", args, text)


def _last_built_day(backend: Backend) -> str | None:
    """Last order date in Gold, i.e. how far the last daily build reaches (None if it cannot be read)."""
    try:
        rows = backend.query("SELECT CAST(MAX(order_date) AS VARCHAR) FROM lakehouse.gold.fact_orders", 1).rows
    except Exception:  # noqa: BLE001 - the freshness check is optional
        return None
    return rows[0][0] if rows and rows[0][0] else None


def _mentions_day(text: str, day: str) -> bool:
    """True if the text names `day` (yyyy-mm-dd) as 2026-11-30, 11/30 or 11월 30일."""
    _, m, d = day.split("-")
    return any(form in text for form in (day, f"{int(m)}/{int(d)}", f"{int(m)}월 {int(d)}일"))


def _assistant_message(resp: LLMResponse) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": resp.content}
    if resp.tool_calls:
        msg["tool_calls"] = [{"id": c.id, "type": "function",
                              "function": {"name": c.name, "arguments": c.raw_arguments or json.dumps(c.arguments)}}
                             for c in resp.tool_calls]
    return msg
