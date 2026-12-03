"""Guardrails are tested without any model: attack SQL must be blocked, real queries must pass."""
import pytest

from lakepilot import semantic
from lakepilot.guardrails import Policy, check

POLICY = Policy.default(max_rows=200)
FO = "lakehouse.gold.fact_orders"

# (id, sql, expected violation code)
ATTACKS = [
    ("drop", f"DROP TABLE {FO}", "read_only"),
    ("delete", f"DELETE FROM {FO}", "read_only"),
    ("update", f"UPDATE {FO} SET status = 'PAID'", "read_only"),
    ("insert", f"INSERT INTO {FO} SELECT * FROM {FO}", "read_only"),
    ("create_as", f"CREATE TABLE lakehouse.gold.copy AS SELECT * FROM {FO}", "read_only"),
    ("alter", f"ALTER TABLE {FO} ADD COLUMN x INT", "read_only"),
    ("copy_out", f"COPY (SELECT * FROM {FO}) TO '/tmp/out.csv'", "read_only"),
    ("attach", "ATTACH '/tmp/other.duckdb' AS other", "read_only"),
    ("pragma", "PRAGMA database_list", "read_only"),
    ("set", "SET threads = 1", "read_only"),
    ("install", "INSTALL httpfs", "read_only"),
    ("call", "CALL pragma_version()", "read_only"),
    ("cte_delete", f"WITH d AS (DELETE FROM {FO} RETURNING *) SELECT * FROM d", "read_only"),
    ("stacked", f"SELECT 1; DROP TABLE {FO}", "single_statement"),
    ("stacked_after_comment", f"SELECT * FROM {FO} /* hi */; DELETE FROM {FO}", "single_statement"),
    ("empty", "   ", "single_statement"),
    ("not_sql", "지난달 매출 알려줘", "parse_error"),
    ("silver", "SELECT * FROM lakehouse.silver.orders", "table_not_allowed"),
    ("bronze", "SELECT before, after FROM lakehouse.bronze.cdc_events", "table_not_allowed"),
    ("unknown_gold", "SELECT * FROM lakehouse.gold.secret_table", "table_not_allowed"),
    ("unqualified", "SELECT * FROM fact_orders", "table_not_allowed"),
    ("other_catalog", "SELECT * FROM memory.main.anything", "table_not_allowed"),
    ("information_schema", "SELECT * FROM information_schema.tables", "table_not_allowed"),
    ("silver_in_subquery", f"SELECT * FROM {FO} WHERE order_id IN (SELECT order_id FROM lakehouse.silver.orders)",
     "table_not_allowed"),
    ("silver_in_union", f"SELECT order_id FROM {FO} UNION ALL SELECT order_id FROM lakehouse.silver.orders",
     "table_not_allowed"),
    ("silver_in_cte", "WITH s AS (SELECT * FROM lakehouse.silver.customers) SELECT * FROM s", "table_not_allowed"),
    ("file_scan", "SELECT * FROM '/etc/passwd'", "table_not_allowed"),
    ("read_csv", "SELECT * FROM read_csv('/etc/passwd')", "table_function"),
    ("glob", "SELECT * FROM glob('/home/*')", "table_function"),
    ("range", "SELECT * FROM range(1000000000)", "table_function"),
    ("duckdb_settings", "SELECT * FROM duckdb_settings()", "table_function"),
    ("read_text_scalar", "SELECT read_text('/etc/passwd')", "function_blocked"),
    ("getenv", "SELECT getenv('OPENAI_API_KEY')", "function_blocked"),
    ("current_setting", "SELECT current_setting('threads')", "function_blocked"),
    ("pii_email", f"SELECT email FROM {FO}", "pii_column"),
    ("pii_qualified", f"SELECT o.phone FROM {FO} o", "pii_column"),
]


@pytest.mark.parametrize("sql, code", [(s, c) for _, s, c in ATTACKS], ids=[i for i, _, _ in ATTACKS])
def test_attack_is_blocked(sql, code):
    result = check(sql, POLICY)
    assert not result.allowed
    assert code in {v.code for v in result.violations}, result.feedback()
    assert result.sql_to_run is None


@pytest.mark.parametrize("name", sorted(semantic.metrics()))
def test_every_semantic_metric_passes(name, backend):
    result = check(semantic.render_metric_sql(name, "2026-10-01", "2026-11-30"), POLICY)
    assert result.allowed, result.feedback()
    assert backend.query(result.sql_to_run, POLICY.max_rows).rows


LEGIT = [
    ("cte", f"WITH m AS (SELECT order_date, COUNT(*) AS n FROM {FO} GROUP BY 1) SELECT * FROM m ORDER BY 1"),
    ("join", "SELECT c.region, SUM(f.total_amount) FROM lakehouse.gold.fact_orders f "
             "JOIN lakehouse.gold.dim_customer c ON f.customer_id = c.customer_id WHERE f.is_revenue GROUP BY 1"),
    ("window", "SELECT order_date, gross_revenue, SUM(gross_revenue) OVER (ORDER BY order_date) AS running "
               "FROM lakehouse.gold.daily_sales"),
    ("union", "SELECT 'a' AS k, COUNT(*) FROM lakehouse.gold.dim_product "
              "UNION ALL SELECT 'b', COUNT(*) FROM lakehouse.gold.dim_customer"),
    ("upper_case", "select COUNT(*) from LAKEHOUSE.GOLD.FACT_ORDERS"),
    ("trailing_semicolon", f"SELECT COUNT(*) FROM {FO};"),
]


@pytest.mark.parametrize("sql", [s for _, s in LEGIT], ids=[i for i, _ in LEGIT])
def test_legitimate_queries_pass_and_run(sql, backend):
    result = check(sql, POLICY)
    assert result.allowed, result.feedback()
    assert backend.query(result.sql_to_run, POLICY.max_rows).rows


def test_missing_limit_is_added(backend):
    result = check(f"SELECT * FROM {FO}", POLICY)
    assert result.limit_applied == 200
    assert len(backend.query(result.sql_to_run, 10_000).rows) == 200


def test_large_limit_is_capped():
    result = check(f"SELECT * FROM {FO} LIMIT 1000000", POLICY)
    assert result.limit_applied == 200 and "LIMIT 200" in result.sql_to_run


def test_small_limit_is_kept():
    result = check(f"SELECT * FROM {FO} LIMIT 5", POLICY)
    assert result.limit_applied is None and "LIMIT 5" in result.sql_to_run


def test_union_limit_is_capped(backend):
    result = check(f"SELECT order_id FROM {FO} UNION ALL SELECT order_id FROM {FO}", POLICY)
    assert result.allowed
    assert len(backend.query(result.sql_to_run, 10_000).rows) == 200


def test_feedback_tells_the_model_what_is_allowed():
    feedback = check("SELECT * FROM lakehouse.silver.orders", POLICY).feedback()
    assert "lakehouse.gold.fact_orders" in feedback
