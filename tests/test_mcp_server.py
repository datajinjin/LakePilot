"""MCP server: the agent's tools over the protocol, with the same guardrails. No model, no network."""
import asyncio
import json
import sys

import pytest
from mcp import StdioServerParameters
from mcp.client import Client

from lakepilot.mcp_server import build_server

TOOLS = {"list_tables", "describe_table", "list_metrics", "get_metric", "run_sql"}


def call(server, tool, args=None):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(tool, args or {})
    return asyncio.run(go()).structured_content


@pytest.fixture(scope="module")
def server(backend, tmp_path_factory):
    path = tmp_path_factory.mktemp("mcp") / "audit.jsonl"
    srv = build_server(backend, audit_path=path)
    srv.audit_path = path
    return srv


def test_lists_read_only_tools_and_instructions(server):
    async def go():
        async with Client(server) as client:
            return await client.list_tools(), client.instructions
    tools, instructions = asyncio.run(go())
    assert {t.name for t in tools.tools} == TOOLS  # no final_answer: the client's model writes the answer
    assert all(t.annotations.read_only_hint and not t.annotations.destructive_hint for t in tools.tools)
    assert "caveats" in instructions and "개인정보" in instructions


def test_catalog_and_metric_tools(server):
    tables = call(server, "list_tables")
    assert tables["data_through"] == "2026-11-30"
    assert "lakehouse.gold.fact_orders" in {t["table"] for t in tables["tables"]}
    assert "is_revenue" in {c["name"] for c in call(server, "describe_table", {"table": "lakehouse.gold.fact_orders"})
                            ["columns"]}
    assert "gross_revenue" in {m["name"] for m in call(server, "list_metrics")["metrics"]}
    assert "{start_date}" in call(server, "get_metric", {"name": "gross_revenue"})["sql"]
    assert "error" in call(server, "get_metric", {"name": "no_such_metric"})


@pytest.mark.parametrize("sql, violation", [
    ("SELECT email FROM lakehouse.gold.dim_customer", "pii_column"),
    ("DELETE FROM lakehouse.gold.fact_orders", "read_only"),
    ("SELECT * FROM lakehouse.silver.orders", "table_not_allowed"),
    ("SELECT * FROM read_csv('/etc/passwd')", "table_function"),
])
def test_run_sql_keeps_the_guardrails(server, sql, violation):
    out = call(server, "run_sql", {"sql": sql})
    assert out["error"] == "가드레일에 막혔습니다" and violation in out["violations"]


def test_run_sql_returns_caveats_with_the_numbers(server):
    every_status = call(server, "run_sql", {"sql": "SELECT COUNT(*) AS n FROM lakehouse.gold.fact_orders"})
    assert every_status["rows"][0][0] > 0 and any("과소" in c for c in every_status["caveats"])
    today = call(server, "run_sql", {"sql": "SELECT SUM(total_amount) FROM lakehouse.gold.fact_orders "
                                            "WHERE is_revenue AND order_date = DATE '2026-12-01'"})
    assert any("2026-11-30 까지" in c for c in today["caveats"])
    revenue = call(server, "run_sql", {"sql": "SELECT SUM(total_amount) FROM lakehouse.gold.fact_orders "
                                              "WHERE is_revenue AND order_date = DATE '2026-11-01'"})
    assert "caveats" not in revenue


def test_every_call_is_audited(server):
    call(server, "run_sql", {"sql": "SELECT phone FROM lakehouse.gold.dim_customer"})
    last = json.loads(server.audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert last["tool"] == "run_sql" and last["ok"] is False and last["blocked"] == ["pii_column"]


def test_stdio_entrypoint(lakehouse):
    """The command a client (e.g. Claude Desktop) runs: python -m lakepilot.mcp_server --data <file>."""
    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "lakepilot.mcp_server", "--data", str(lakehouse)])

    async def go():
        async with Client(params) as client:
            return await client.call_tool("run_sql", {"sql": "SELECT COUNT(*) FROM lakehouse.gold.dim_product"})
    assert asyncio.run(go()).structured_content["rows"][0][0] == 120
