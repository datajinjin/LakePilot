from decimal import Decimal

from lakepilot import semantic
from sample_data.generate import REVENUE_STATUSES, generate

PII = {"email", "email_hash", "phone", "phone_masked", "full_name", "street_address", "payment_token"}


def test_generation_is_deterministic():
    assert generate(seed=3).truth == generate(seed=3).truth
    assert generate(seed=3).truth != generate(seed=4).truth


def test_gold_tables_match_the_semantic_layer_exactly(backend):
    for table, spec in semantic.tables().items():
        assert [c for c, _ in backend.table_columns(table)] == list(spec["columns"]), table


def test_revenue_definition_matches_semantic_layer():
    assert set(REVENUE_STATUSES) == set(semantic.tables()["fact_orders"]["revenue_statuses"])


def test_no_pii_columns(backend):
    for table in semantic.tables():
        assert not {c for c, _ in backend.table_columns(table)} & PII


def test_gold_daily_sales_equals_fact_orders(backend):
    a = backend.query("SELECT SUM(gross_revenue) FROM lakehouse.gold.daily_sales", 1).rows[0][0]
    b = backend.query("SELECT SUM(total_amount) FROM lakehouse.gold.fact_orders WHERE is_revenue", 1).rows[0][0]
    assert a == b and a > 0


def test_cancellations_in_gold_are_an_undercount(backend, truth):
    """The trap the semantic layer warns about must exist in the sample data."""
    gold = backend.query("SELECT SUM(cancelled_orders) FROM lakehouse.gold.daily_sales", 1).rows[0][0]
    true_total = sum(truth["cancelled_orders_by_day"].values())
    assert 0 < gold < true_total


def test_refunds_in_gold_are_an_undercount(backend, truth):
    gold = backend.query(
        "SELECT SUM(amount) FROM lakehouse.gold.payment_metrics WHERE status = 'REFUNDED'", 1).rows[0][0]
    true_total = sum(Decimal(v) for v in truth["refunded_amount_by_day"].values())
    assert 0 < gold < true_total


def test_dim_date_uses_spark_day_of_week(backend):
    # 2026-10-04 is a Sunday: Spark dayofweek = 1
    row = backend.query(
        "SELECT day_of_week, is_weekend FROM lakehouse.gold.dim_date WHERE date_key = DATE '2026-10-04'", 1).rows
    assert row == [(1, True)]
