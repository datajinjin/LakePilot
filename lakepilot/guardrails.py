"""SQL guardrails: inspect a query's syntax tree before it reaches a backend.

Checks are structural (sqlglot AST), not string matching, so comments, casing and extra
whitespace cannot hide a statement. Every violation carries a code and a message written
for the model: the agent loop sends it back so the model can correct its query.

Rules
  parse_error        the SQL must parse
  single_statement   exactly one statement
  read_only          the statement is a query (SELECT / set operation); no DML, DDL or commands
  table_not_allowed  every table is lakehouse.gold.<allowed table> (or a CTE defined in the query)
  table_function     no table functions and no file scans (range, read_csv, 'file.csv', ...)
  function_blocked   no functions that read files, settings or the environment
  pii_column         no column from the PII deny list
The row cap is not a violation: a missing or larger LIMIT is rewritten to max_rows.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from lakepilot import semantic

CATALOG, SCHEMA = "lakehouse", "gold"

# Raw PII and pseudonyms from commercelake's PII policy. Gold never has them; the check
# guards against a backend that exposes more than Gold.
PII_COLUMNS = frozenset({
    "email", "email_hash", "phone", "phone_masked", "full_name", "street_address", "payment_token", "card_last4",
})

# Any of these node types anywhere in the tree makes the statement non-read-only.
WRITE_OR_COMMAND = (
    exp.DML, exp.DDL, exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter,
    exp.Command, exp.Copy, exp.Attach, exp.Detach, exp.Pragma, exp.Set, exp.Install, exp.Use,
    exp.Transaction, exp.Commit, exp.Rollback, exp.Export, exp.LoadData, exp.Describe, exp.Show,
    exp.Kill, exp.Cache, exp.Uncache, exp.Refresh,
)

BLOCKED_FUNCTION = re.compile(
    r"^(read_\w+|\w+_scan|glob|getenv|current_setting|set_config|query|query_table|"
    r"duckdb_\w+|pg_\w+|sqlite_\w+|load_\w+|sniff_csv|delta_scan|iceberg_\w+)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Violation:
    code: str
    message: str


@dataclass
class GuardrailResult:
    sql: str
    violations: list[Violation] = field(default_factory=list)
    sql_to_run: str | None = None
    limit_applied: int | None = None

    @property
    def allowed(self) -> bool:
        return not self.violations

    def feedback(self) -> str:
        """Message for the model when the query is rejected."""
        return "\n".join(f"[{v.code}] {v.message}" for v in self.violations)


@dataclass(frozen=True)
class Policy:
    allowed_tables: frozenset[str]
    max_rows: int = 200
    dialect: str = "duckdb"

    @classmethod
    def default(cls, max_rows: int = 200, dialect: str = "duckdb") -> Policy:
        return cls(frozenset(semantic.tables()), max_rows, dialect)


def _function_name(func: exp.Func) -> str:
    return func.name if isinstance(func, exp.Anonymous) else func.sql_name()


def check(sql: str, policy: Policy) -> GuardrailResult:
    result = GuardrailResult(sql=sql)
    add = result.violations.append

    try:
        statements = [s for s in sqlglot.parse(sql, read=policy.dialect) if s is not None]
    except ParseError as e:
        add(Violation("parse_error", f"SQL을 해석할 수 없습니다: {str(e).splitlines()[0]}"))
        return result
    if len(statements) != 1:
        add(Violation("single_statement", f"SQL 문장은 정확히 1개여야 합니다 (받은 개수: {len(statements)})."))
        return result
    tree = statements[0]

    writes = sorted({type(n).__name__ for n in tree.walk() if isinstance(n, WRITE_OR_COMMAND)})
    if writes or not isinstance(tree, exp.Query):
        found = ", ".join(writes) or type(tree).__name__
        add(Violation("read_only", f"조회(SELECT)만 허용됩니다. 금지된 구문: {found}"))
        return result

    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    allowed = ", ".join(f"{CATALOG}.{SCHEMA}.{t}" for t in sorted(policy.allowed_tables))
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            add(Violation("table_function", f"테이블 함수는 쓸 수 없습니다: {table.this.sql(policy.dialect)}"))
            continue
        name, db, catalog = table.name.lower(), table.db.lower(), table.catalog.lower()
        if not db and not catalog and name in cte_names:
            continue
        if (catalog, db) != (CATALOG, SCHEMA) or name not in policy.allowed_tables:
            full = ".".join(p for p in (catalog, db, name) if p)
            add(Violation("table_not_allowed", f"허용되지 않은 테이블입니다: {full}. 허용 테이블: {allowed}"))

    for func in tree.find_all(exp.Func):
        fname = _function_name(func)
        if BLOCKED_FUNCTION.match(fname):
            add(Violation("function_blocked", f"이 함수는 쓸 수 없습니다: {fname}"))

    pii = sorted({c.name.lower() for c in tree.find_all(exp.Column)} & PII_COLUMNS)
    if pii:
        add(Violation("pii_column", f"개인정보 컬럼은 조회할 수 없습니다: {', '.join(pii)}"))

    if result.violations:
        return result

    limit = tree.args.get("limit")
    current = None
    if limit is not None and isinstance(limit.expression, exp.Literal) and limit.expression.is_int:
        current = int(limit.expression.this)
    if current is None or current > policy.max_rows:
        tree = tree.limit(policy.max_rows)
        result.limit_applied = policy.max_rows
    result.sql_to_run = tree.sql(dialect=policy.dialect)
    return result


# ---------------------------------------------------------------- output guard
# Some numbers are known to be wrong in a specific direction (semantic layer caveats). When the
# final SQL computes one of them, the answer must say so. Detection is structural (the SQL's AST),
# never the wording of the question:
#   cancelled_orders_deleted  the cancelled-order column, a CANCELLED/REFUNDED filter, or an order count/sum
#                             over every status (fact_orders without a status/is_revenue filter,
#                             daily_sales.orders): cancelled orders are deleted at the source, so these undercount
#   gold_daily_snapshot       a date after the last built day, or CURRENT_DATE: that data is not in Gold yet
CAVEAT_TRIGGERS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    # caveat id: (columns, string literals)
    "cancelled_orders_deleted": (frozenset({"cancelled_orders"}), frozenset({"CANCELLED", "REFUNDED"})),
}
STATUS_FILTER_COLUMNS = frozenset({"is_revenue", "status"})
DATE_LITERAL = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _counts_every_status(tree: exp.Expression, tables: set[str], columns: set[str]) -> bool:
    if "daily_sales" in tables and "orders" in columns:
        return True
    has_aggregate = any(True for _ in tree.find_all(exp.Count, exp.Sum))
    return "fact_orders" in tables and has_aggregate and not columns & STATUS_FILTER_COLUMNS


def _reads_unbuilt_dates(tree: exp.Expression, literals: set[str], data_through: str | None) -> bool:
    if data_through is None:
        return False
    if any(True for _ in tree.find_all(exp.CurrentDate, exp.CurrentTimestamp)):
        return True
    return any(DATE_LITERAL.match(v) and v[:10] > data_through for v in literals)


def required_caveats(sql: str, dialect: str = "duckdb", data_through: str | None = None) -> list[str]:
    """Semantic-layer caveat ids that an answer based on `sql` must state.

    data_through: last day present in Gold (yyyy-mm-dd); enables the freshness check.
    """
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except ParseError:
        return []
    columns = {c.name.lower() for c in tree.find_all(exp.Column)}
    tables = {t.name.lower() for t in tree.find_all(exp.Table)}
    raw_literals = {lit.this for lit in tree.find_all(exp.Literal) if lit.is_string}
    literals = {v.upper() for v in raw_literals}
    found = [cid for cid, (cols, lits) in CAVEAT_TRIGGERS.items() if columns & cols or literals & lits]
    if "cancelled_orders_deleted" not in found and _counts_every_status(tree, tables, columns):
        found.append("cancelled_orders_deleted")
    if _reads_unbuilt_dates(tree, raw_literals, data_through):
        found.append("gold_daily_snapshot")
    return found
