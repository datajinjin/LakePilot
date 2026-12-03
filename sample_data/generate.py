"""Build a self-contained sample lakehouse: Gold tables in one DuckDB file.

The tables have exactly the shape of commercelake's Gold layer (checked against
semantic/tables.yaml by the tests), so the agent runs without the real platform.

Pipeline (deterministic for a given seed):
  1. Python generates Silver-like rows with an `_is_deleted` flag, including the source
     behaviours that matter for analysis: cancelled orders that are later DELETEd
     (with their items and payments), refunds, failed payments, price changes.
  2. DuckDB runs the Gold SQL (a port of commercelake spark/gold/build_gold.py).
  3. Only the `gold` schema is written to the output file, plus truth.json with values
     that Gold cannot show (true cancellation counts), used by trap questions in eval.

Usage: python -m sample_data.generate --out data/lakehouse.duckdb --seed 7
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb

START = date(2026, 10, 1)
END = date(2026, 11, 30)
REVENUE_STATUSES = ("COMPLETED", "PAID", "SHIPPED")

REGIONS = {
    "서울": ["강남구", "마포구", "송파구", "종로구"],
    "경기": ["성남시", "수원시", "고양시"],
    "부산": ["해운대구", "부산진구"],
    "대구": ["수성구"],
    "인천": ["연수구", "부평구"],
}
CATEGORIES = {
    "가전": (150_000, 900_000), "패션": (20_000, 150_000), "식품": (5_000, 40_000),
    "뷰티": (10_000, 80_000), "도서": (10_000, 35_000), "스포츠": (20_000, 300_000),
    "리빙": (10_000, 200_000), "완구": (10_000, 120_000),
}
CARD_BRANDS = ["VISA", "MASTER", "KB", "SHINHAN", "HYUNDAI"]


@dataclass
class Silver:
    customers: list[tuple] = field(default_factory=list)
    products: list[tuple] = field(default_factory=list)
    orders: list[tuple] = field(default_factory=list)
    order_items: list[tuple] = field(default_factory=list)
    payments: list[tuple] = field(default_factory=list)
    truth: dict = field(default_factory=dict)


def _ts(day: date, rng: random.Random) -> datetime:
    return datetime(day.year, day.month, day.day) + timedelta(seconds=rng.randrange(86_400))


def _money(value: float) -> Decimal:
    return Decimal(int(round(value, -2))).quantize(Decimal("0.01"))


def generate(seed: int = 7, n_customers: int = 1500, n_products: int = 120, orders_per_day: int = 80) -> Silver:
    rng = random.Random(seed)
    s = Silver()
    days = [START + timedelta(d) for d in range((END - START).days + 1)]

    customer_ids = list(range(1, n_customers + 1))
    signup = {}
    for cid in customer_ids:
        region = rng.choice(list(REGIONS))
        signup[cid] = _ts(START - timedelta(days=rng.randrange(1, 365)), rng)
        s.customers.append([cid, rng.choice(REGIONS[region]), region, signup[cid], False])

    price_at_order: dict[int, Decimal] = {}
    for pid in range(1, n_products + 1):
        category = rng.choice(list(CATEGORIES))
        lo, hi = CATEGORIES[category]
        price_at_order[pid] = _money(rng.uniform(lo, hi))
        # ~15% of products changed price after the sample window (current_price != historical unit_price)
        current = price_at_order[pid]
        if rng.random() < 0.15:
            current = _money(float(current) * rng.uniform(0.8, 1.2))
        s.products.append((pid, f"SKU-{pid:05d}", f"{category} 상품 {pid}", category, current,
                           rng.random() > 0.05, False))

    # Skewed purchase frequency: a few heavy buyers, many one-off or inactive customers.
    shuffled = customer_ids[:]
    rng.shuffle(shuffled)
    weights = [1 / (rank + 1) ** 0.9 for rank in range(len(shuffled))]

    order_id = item_id = payment_id = 0
    true_cancelled: dict[str, int] = {}
    true_refunded: dict[str, Decimal] = {}
    for day in days:
        weekend = day.weekday() >= 5
        for _ in range(int(orders_per_day * (1.3 if weekend else 1.0) * rng.uniform(0.8, 1.2))):
            order_id += 1
            created = _ts(day, rng)
            cid = rng.choices(shuffled, weights)[0]
            total = Decimal("0.00")
            items = []
            for pid in rng.sample(range(1, n_products + 1), rng.choice([1, 1, 1, 2, 2, 3, 4])):
                item_id += 1
                qty = rng.choice([1, 1, 1, 2, 3])
                items.append((item_id, order_id, pid, qty, price_at_order[pid]))
                total += qty * price_at_order[pid]

            age = (END - day).days
            r = rng.random()
            payments = []
            if r < 0.04:  # payment failed, order stays CREATED
                status = "CREATED"
                payments.append(("FAILED", total))
            elif r < 0.10:  # cancelled before payment
                status = "CANCELLED"
            elif r < 0.15:  # paid, then cancelled and refunded
                status = "CANCELLED"
                payments.append(("REFUNDED", total))
            else:
                payments.append(("SUCCEEDED", total))
                status = "COMPLETED" if age > 5 else ("SHIPPED" if age > 1 else "PAID")

            # The source system later DELETEs most cancelled orders (ON DELETE CASCADE).
            deleted = status == "CANCELLED" and rng.random() < 0.6
            if status == "CANCELLED":
                key = day.isoformat()
                true_cancelled[key] = true_cancelled.get(key, 0) + 1
                for p_status, amount in payments:
                    if p_status == "REFUNDED":
                        true_refunded[key] = true_refunded.get(key, Decimal("0")) + amount

            updated = created + timedelta(minutes=rng.randrange(1, 60 * 24 * min(age + 1, 5)))
            s.orders.append((order_id, cid, status, total, "KRW", created, updated, deleted))
            s.order_items.extend((*it, deleted) for it in items)
            for p_status, amount in payments:
                payment_id += 1
                s.payments.append((payment_id, order_id, p_status, amount, rng.choice(CARD_BRANDS),
                                   created + timedelta(seconds=rng.randrange(5, 600)), deleted))

    # Delete a few customers who never ordered (tombstone keeps only the PK, as in commercelake Silver).
    ordered = {o[1] for o in s.orders}
    for row in [c for c in s.customers if c[0] not in ordered][:5]:
        row[1] = row[2] = row[3] = None
        row[4] = True
    s.customers = [tuple(c) for c in s.customers]

    s.truth = {
        "seed": seed,
        "window": [START.isoformat(), END.isoformat()],
        "orders_including_deleted": order_id,
        "cancelled_orders_by_day": true_cancelled,
        "refunded_amount_by_day": {k: str(v) for k, v in true_refunded.items()},
        "note": "Values Gold cannot show: cancelled orders are deleted at the source.",
    }
    return s


SILVER_DDL = {
    "customers": "customer_id BIGINT, city VARCHAR, region VARCHAR, created_at TIMESTAMP, _is_deleted BOOLEAN",
    "products": "product_id BIGINT, sku VARCHAR, name VARCHAR, category VARCHAR, price DECIMAL(12,2), "
                "is_active BOOLEAN, _is_deleted BOOLEAN",
    "orders": "order_id BIGINT, customer_id BIGINT, status VARCHAR, total_amount DECIMAL(12,2), currency VARCHAR, "
              "created_at TIMESTAMP, updated_at TIMESTAMP, _is_deleted BOOLEAN",
    "order_items": "order_item_id BIGINT, order_id BIGINT, product_id BIGINT, quantity INTEGER, "
                   "unit_price DECIMAL(12,2), _is_deleted BOOLEAN",
    "payments": "payment_id BIGINT, order_id BIGINT, status VARCHAR, amount DECIMAL(12,2), card_brand VARCHAR, "
                "created_at TIMESTAMP, _is_deleted BOOLEAN",
}

REVENUE_IN = ", ".join(f"'{s}'" for s in REVENUE_STATUSES)

# Port of commercelake spark/gold/build_gold.py (Spark SQL -> DuckDB). Differences are noted inline.
GOLD_STATEMENTS: list[tuple[str, str]] = [
    ("dim_customer", """
        CREATE TABLE gold.dim_customer AS
        SELECT customer_id, city, region, CAST(created_at AS DATE) AS signup_date, _is_deleted AS is_deleted
        FROM silver.customers"""),
    ("dim_product", """
        CREATE TABLE gold.dim_product AS
        SELECT product_id, sku, name, category, price AS current_price, is_active, _is_deleted AS is_deleted
        FROM silver.products"""),
    ("fact_orders", f"""
        CREATE TABLE gold.fact_orders AS
        SELECT o.order_id, o.customer_id, CAST(o.created_at AS DATE) AS order_date, o.status,
               o.total_amount, o.currency,
               COALESCE(i.item_count, 0) AS item_count,
               COALESCE(i.items_amount, CAST(0 AS DECIMAL(22,2))) AS items_amount,
               o.status IN ({REVENUE_IN}) AS is_revenue,
               o.created_at, o.updated_at
        FROM silver.orders o
        LEFT JOIN (
            SELECT order_id, SUM(quantity) AS item_count, SUM(quantity * unit_price) AS items_amount
            FROM silver.order_items WHERE NOT _is_deleted GROUP BY order_id
        ) i ON o.order_id = i.order_id
        WHERE NOT o._is_deleted"""),
    ("fact_order_items", """
        CREATE TABLE gold.fact_order_items AS
        SELECT i.order_item_id, i.order_id, i.product_id, p.category, f.order_date, f.status AS order_status,
               f.is_revenue, i.quantity, i.unit_price, i.quantity * i.unit_price AS line_amount
        FROM silver.order_items i
        JOIN gold.fact_orders f ON i.order_id = f.order_id
        LEFT JOIN gold.dim_product p ON i.product_id = p.product_id
        WHERE NOT i._is_deleted"""),
    # Spark dayofweek is 1=Sunday..7=Saturday; DuckDB is 0=Sunday..6, hence +1.
    ("dim_date", """
        CREATE TABLE gold.dim_date AS
        SELECT d AS date_key, year(d) AS year, month(d) AS month, day(d) AS day,
               dayofweek(d) + 1 AS day_of_week, dayofweek(d) IN (0, 6) AS is_weekend
        FROM (SELECT CAST(unnest(range(min(order_date), max(order_date) + INTERVAL 1 DAY, INTERVAL 1 DAY)) AS DATE) AS d
              FROM gold.fact_orders)"""),
    ("daily_sales", """
        CREATE TABLE gold.daily_sales AS
        SELECT order_date,
               COUNT(*) AS orders,
               SUM(CASE WHEN is_revenue THEN 1 ELSE 0 END) AS revenue_orders,
               SUM(CASE WHEN is_revenue THEN total_amount ELSE 0 END) AS gross_revenue,
               SUM(CASE WHEN status = 'CANCELLED' THEN 1 ELSE 0 END) AS cancelled_orders,
               CAST(SUM(CASE WHEN is_revenue THEN total_amount ELSE 0 END)
                    / NULLIF(SUM(CASE WHEN is_revenue THEN 1 ELSE 0 END), 0) AS DECIMAL(14,2)) AS avg_order_value
        FROM gold.fact_orders GROUP BY order_date"""),
    ("product_performance", """
        CREATE TABLE gold.product_performance AS
        SELECT product_id, category, SUM(quantity) AS units_sold, SUM(line_amount) AS revenue,
               COUNT(DISTINCT order_id) AS orders
        FROM gold.fact_order_items WHERE is_revenue GROUP BY product_id, category"""),
    ("customer_order_metrics", """
        CREATE TABLE gold.customer_order_metrics AS
        SELECT f.customer_id, c.region,
               COUNT(*) AS orders,
               SUM(CASE WHEN f.is_revenue THEN 1 ELSE 0 END) AS revenue_orders,
               SUM(CASE WHEN f.is_revenue THEN f.total_amount ELSE 0 END) AS lifetime_value,
               MIN(f.order_date) AS first_order_date, MAX(f.order_date) AS last_order_date
        FROM gold.fact_orders f LEFT JOIN gold.dim_customer c ON f.customer_id = c.customer_id
        GROUP BY f.customer_id, c.region"""),
    ("payment_metrics", """
        CREATE TABLE gold.payment_metrics AS
        SELECT CAST(created_at AS DATE) AS payment_date, card_brand, status,
               COUNT(*) AS payments, SUM(amount) AS amount
        FROM silver.payments WHERE NOT _is_deleted
        GROUP BY CAST(created_at AS DATE), card_brand, status"""),
]


def build(out: Path, seed: int = 7) -> dict:
    """Write Gold tables to `out` (catalog `lakehouse`, schema `gold`) and truth.json next to it."""
    silver = generate(seed)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)

    con = duckdb.connect()
    con.execute("CREATE SCHEMA silver; CREATE SCHEMA gold")
    with tempfile.TemporaryDirectory() as tmp:
        for table, ddl in SILVER_DDL.items():
            con.execute(f"CREATE TABLE silver.{table} ({ddl})")
            # Bulk load through CSV: row-by-row INSERT is ~100x slower.
            path = Path(tmp) / f"{table}.csv"
            with path.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(getattr(silver, table))
            con.execute(f"COPY silver.{table} FROM '{path}' (HEADER false)")
    for _, sql in GOLD_STATEMENTS:
        con.execute(sql)

    con.execute(f"ATTACH '{out}' AS lakehouse")
    con.execute("CREATE SCHEMA lakehouse.gold")
    for name, _ in GOLD_STATEMENTS:
        con.execute(f"CREATE TABLE lakehouse.gold.{name} AS SELECT * FROM gold.{name}")
    con.execute("DETACH lakehouse")
    con.close()

    truth_path = out.with_name("truth.json")
    truth_path.write_text(json.dumps(silver.truth, ensure_ascii=False, indent=2), encoding="utf-8")
    return silver.truth


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, default=Path("data/lakehouse.duckdb"))
    p.add_argument("--seed", type=int, default=7)
    a = p.parse_args()
    truth = build(a.out, a.seed)
    n = truth["orders_including_deleted"]
    print(f"wrote {a.out} and {a.out.with_name('truth.json')} ({n} orders before deletes)")


if __name__ == "__main__":
    main()
