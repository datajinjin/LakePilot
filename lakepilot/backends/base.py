"""Execution backend interface. The agent only sees this, never a concrete engine."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[tuple[Any, ...]]
    elapsed_ms: float

    def as_dicts(self) -> list[dict[str, Any]]:
        return [dict(zip(self.columns, r, strict=True)) for r in self.rows]


class Backend(Protocol):
    """Runs read-only SQL against tables named `lakehouse.gold.<table>`."""

    name: str

    def query(self, sql: str, max_rows: int) -> QueryResult: ...

    def table_columns(self, table: str) -> list[tuple[str, str]]: ...
