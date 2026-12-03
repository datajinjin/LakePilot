"""DuckDB backend over the bundled sample lakehouse file.

The file is attached read-only under the catalog name `lakehouse`, so SQL written for
commercelake's Trino (`lakehouse.gold.fact_orders`) runs unchanged.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import duckdb

from lakepilot.backends.base import QueryResult


class DuckDBBackend:
    name = "duckdb"

    def __init__(self, path: str | Path, timeout_s: float = 10.0):
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"{path} not found; run `make data` first")
        self._con = duckdb.connect(":memory:")
        self._con.execute(f"ATTACH '{path}' AS lakehouse (READ_ONLY)")
        self._timeout_s = timeout_s

    def query(self, sql: str, max_rows: int) -> QueryResult:
        start = time.perf_counter()
        cur = self._con.cursor()
        # DuckDB has no per-statement timeout setting; interrupt from a timer instead.
        timer = threading.Timer(self._timeout_s, cur.interrupt)
        timer.start()
        try:
            cur.execute(sql)
            columns = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(max_rows)
        except duckdb.InterruptException as exc:
            raise TimeoutError(f"query exceeded {self._timeout_s}s") from exc
        finally:
            timer.cancel()
        return QueryResult(columns, rows, (time.perf_counter() - start) * 1000)

    def table_columns(self, table: str) -> list[tuple[str, str]]:
        rows = self._con.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_catalog = 'lakehouse' AND table_schema = 'gold' AND table_name = ? ORDER BY ordinal_position",
            [table],
        ).fetchall()
        return [(c, t) for c, t in rows]
