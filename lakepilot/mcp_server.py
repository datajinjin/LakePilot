"""MCP server: the agent's tools, behind the same guardrails, for any MCP client (Claude Desktop, IDEs, ...).

    python -m lakepilot.mcp_server --data data/lakehouse.duckdb                 # stdio
    python -m lakepilot.mcp_server --data data/lakehouse.duckdb --audit traces/mcp.jsonl

The client's own model writes the answer, so there is no final_answer tool. What the server keeps:
  * every query goes through the guardrails (read-only, Gold only, no PII, row limit) and a read-only backend
  * run_sql returns the semantic-layer caveats that apply to the query (deleted cancellations, data
    freshness), so a client that never saw this project's prompt still gets the warnings
  * every call is written to an audit log (JSONL)
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from lakepilot import semantic
from lakepilot.agent import last_built_day
from lakepilot.backends import Backend, DuckDBBackend
from lakepilot.guardrails import Policy, required_caveats
from lakepilot.tools import Tools

INSTRUCTIONS = """이커머스 데이터 레이크하우스(Gold 계층)를 조회하는 도구입니다.
1. 지표(매출, 취소율 등)는 list_metrics / get_metric 의 정의와 계산식을 따르세요. 매출 정의를 임의로 바꾸지 마세요.
2. 테이블과 컬럼은 list_tables / describe_table 로 확인하세요.
   SQL 은 DuckDB 문법과 lakehouse.gold.<table> 형식으로 쓰세요.
3. run_sql 은 읽기 전용이며 가드레일을 거칩니다. 막히면 이유가 돌아옵니다.
4. run_sql 결과에 caveats 가 있으면, 숫자를 전할 때 그 주의사항도 함께 전하세요.
개인정보(이메일, 전화번호, 이름, 주소, 카드 정보)와 Gold 밖의 테이블은 조회할 수 없습니다."""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


class AuditLog:
    """One JSON line per tool call: time, tool, arguments, outcome, elapsed time."""

    def __init__(self, path: Path | None):
        self.path = path
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, tool: str, args: dict[str, Any], ok: bool, elapsed_ms: float, **extra: Any) -> None:
        if not self.path:
            return
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "tool": tool, "args": args, "ok": ok,
                  "elapsed_ms": round(elapsed_ms, 1), **{k: v for k, v in extra.items() if v}}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def build_server(backend: Backend, policy: Policy | None = None, audit_path: Path | None = None,
                 data_through: str | None = None) -> MCPServer:
    policy = policy or Policy.default()
    tools = Tools(backend, policy)
    audit = AuditLog(audit_path)
    data_through = data_through or last_built_day(backend)
    server = MCPServer(name="lakepilot", instructions=INSTRUCTIONS, version="0.1.0")

    def logged(name: str, args: dict[str, Any], fn) -> dict[str, Any]:
        start = time.perf_counter()
        payload = fn()
        audit.write(name, args, "error" not in payload, (time.perf_counter() - start) * 1000)
        return payload

    @server.tool(annotations=READ_ONLY)
    def list_tables() -> dict[str, Any]:
        """Gold 테이블 목록: 이름, 설명, grain(한 행의 단위). 데이터가 반영된 마지막 날짜도 함께 돌려준다."""
        return logged("list_tables", {}, lambda: {
            "data_through": data_through,
            "tables": [{"table": f"lakehouse.gold.{name}", "description": spec["description"], "grain": spec["grain"]}
                       for name, spec in semantic.tables().items()]})

    @server.tool(annotations=READ_ONLY)
    def describe_table(table: str) -> dict[str, Any]:
        """Gold 테이블 하나의 설명, grain, 컬럼별 의미와 타입. table 예: fact_orders"""
        return logged("describe_table", {"table": table},
                      lambda: tools.describe_table(table.removeprefix("lakehouse.gold.")))

    @server.tool(annotations=READ_ONLY)
    def list_metrics() -> dict[str, Any]:
        """지표 정의서의 지표 목록: 이름, 이름표, 신뢰도(high/medium/low)."""
        return logged("list_metrics", {}, lambda: {
            "metrics": [{"name": n, "label": m["label"], "reliability": m["reliability"]}
                        for n, m in semantic.metrics().items()]})

    @server.tool(annotations=READ_ONLY)
    def get_metric(name: str) -> dict[str, Any]:
        """지표 하나의 정의: 계산 SQL(기간 자리표시자 {start_date}/{end_date}), 신뢰도, 주의사항.
        name 예: gross_revenue"""
        return logged("get_metric", {"name": name}, lambda: tools.get_metric(name))

    @server.tool(annotations=READ_ONLY)
    def run_sql(sql: str) -> dict[str, Any]:
        """읽기 전용 SQL(DuckDB 문법, lakehouse.gold.<table>)을 실행한다. 가드레일에 막히면 이유가 돌아온다.
        결과에 caveats 가 있으면 숫자와 함께 그 주의사항을 전해야 한다."""
        r = tools.run_sql(sql)
        payload = dict(r.payload)
        ids = required_caveats(sql, policy.dialect, data_through) if r.ok else []
        if ids:
            payload["caveats"] = [_caveat_text(cid, data_through) for cid in ids]
        audit.write("run_sql", {"sql": sql}, r.ok, r.elapsed_ms, blocked=r.blocked, rows=payload.get("row_count"),
                    error=None if r.ok or r.blocked else payload.get("error"), caveats=ids)
        return payload

    return server


def _caveat_text(cid: str, data_through: str | None) -> str:
    text = semantic.caveats()[cid].strip()
    if cid == "gold_daily_snapshot" and data_through:
        return f"Gold 에는 {data_through} 까지의 데이터만 반영되어 있습니다. {text}"
    return text


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data", type=Path, default=Path("data/lakehouse.duckdb"))
    p.add_argument("--audit", type=Path, help="append one JSON line per tool call to this file")
    a = p.parse_args()
    if not a.data.exists():
        raise SystemExit(f"{a.data} not found. Build the sample lakehouse first: make data")
    build_server(DuckDBBackend(a.data), audit_path=a.audit).run("stdio")


if __name__ == "__main__":
    main()
