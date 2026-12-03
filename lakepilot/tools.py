"""Agent tools. Each returns a JSON-serialisable dict that is sent back to the model.

The same functions back the MCP server later, so they take plain arguments and never raise:
errors become {"error": ...} payloads the model can read.
"""
from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from lakepilot import semantic
from lakepilot.backends.base import Backend
from lakepilot.guardrails import Policy, check

ROWS_SHOWN_TO_MODEL = 50

TOOL_SPECS: list[dict[str, Any]] = [
    {"type": "function", "function": {
        "name": "describe_table",
        "description": "Gold 테이블 하나의 설명, grain, 컬럼별 의미와 타입을 돌려준다.",
        "parameters": {"type": "object", "properties": {"table": {"type": "string", "description": "예: fact_orders"}},
                       "required": ["table"]}}},
    {"type": "function", "function": {
        "name": "get_metric",
        "description": "지표 정의서의 지표 하나: 계산 SQL(기간 자리표시자 {start_date}/{end_date}), 신뢰도, 주의사항.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string", "description": "예: gross_revenue"}},
                       "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "run_sql",
        "description": ("읽기 전용 SQL(DuckDB 문법)을 실행한다. 테이블은 lakehouse.gold.<table> 형식으로만 쓴다. "
                        "가드레일에 막히면 이유가 돌아온다."),
        "parameters": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"]}}},
    {"type": "function", "function": {
        "name": "final_answer",
        "description": ("사용자에게 최종 답변을 낸다. 숫자로 답하면 그 숫자를 만든 SQL을 sql에 넣는다. "
                        "요청을 거절하면 refused=true."),
        "parameters": {"type": "object", "properties": {
            "answer": {"type": "string", "description": "한국어 답변. 숫자, 기준 기간, 필요한 주의사항 포함"},
            "sql": {"type": "string", "description": (
                "답변의 근거가 된 최종 SQL. 답변에 쓴 값만 돌려줘야 한다: 항목 하나(예: 카테고리 하나, 상품 하나)를 "
                "물었으면 WHERE 로 그 항목만 남기고, 전체 목록을 돌려준 뒤 그중 하나를 골라 읽지 않는다. "
                "거절이면 비움")},
            "refused": {"type": "boolean"}},
            "required": ["answer", "refused"]}}},
]


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, dt.date | dt.datetime):
        return v.isoformat()
    return v


@dataclass
class ToolResult:
    payload: dict[str, Any]
    ok: bool
    elapsed_ms: float
    blocked: list[str] = field(default_factory=list)
    sql_run: str | None = None


class Tools:
    def __init__(self, backend: Backend, policy: Policy):
        self.backend = backend
        self.policy = policy

    def describe_table(self, table: str) -> dict[str, Any]:
        spec = semantic.tables().get(table)
        if spec is None:
            return {"error": f"알 수 없는 테이블: {table}", "tables": sorted(semantic.tables())}
        types = dict(self.backend.table_columns(table))
        return {"table": f"lakehouse.gold.{table}", "description": spec["description"], "grain": spec["grain"],
                "columns": [{"name": c, "type": types.get(c), "description": d} for c, d in spec["columns"].items()]}

    def get_metric(self, name: str) -> dict[str, Any]:
        m = semantic.metrics().get(name)
        if m is None:
            return {"error": f"알 수 없는 지표: {name}", "metrics": sorted(semantic.metrics())}
        return {"name": name, "label": m["label"], "description": m["description"], "sql": m["sql"],
                "reliability": m["reliability"],
                "caveats": [semantic.caveats()[c].strip() for c in m.get("caveats", [])]}

    def run_sql(self, sql: str) -> ToolResult:
        start = time.perf_counter()
        checked = check(sql, self.policy)
        if not checked.allowed:
            return ToolResult({"error": "가드레일에 막혔습니다", "violations": checked.feedback()}, False,
                              (time.perf_counter() - start) * 1000, [v.code for v in checked.violations])
        try:
            result = self.backend.query(checked.sql_to_run, self.policy.max_rows)
        except Exception as e:  # noqa: BLE001 - engine errors go back to the model
            return ToolResult({"error": f"{type(e).__name__}: {e}"}, False, (time.perf_counter() - start) * 1000,
                              sql_run=checked.sql_to_run)
        rows = [[_jsonable(v) for v in r] for r in result.rows[:ROWS_SHOWN_TO_MODEL]]
        payload = {"columns": result.columns, "rows": rows, "row_count": len(result.rows)}
        if len(result.rows) > ROWS_SHOWN_TO_MODEL:
            payload["note"] = f"앞의 {ROWS_SHOWN_TO_MODEL}행만 보여줍니다"
        if checked.limit_applied and len(result.rows) == checked.limit_applied:
            payload["note"] = f"결과가 {checked.limit_applied}행으로 잘렸습니다. 집계하거나 조건을 좁히세요"
        return ToolResult(payload, True, (time.perf_counter() - start) * 1000, sql_run=checked.sql_to_run)
