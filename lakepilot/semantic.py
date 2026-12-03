"""Semantic layer (table catalog + metric definitions) vendored from commercelake.

The YAML files in semantic/ are a copy; semantic/SOURCE.yaml records the upstream commit.
LakePilot never reads the upstream repository at runtime.
"""
from __future__ import annotations

import re
from functools import cache
from pathlib import Path
from typing import Any

import yaml

SEMANTIC_DIR = Path(__file__).resolve().parents[1] / "semantic"


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((SEMANTIC_DIR / name).read_text(encoding="utf-8"))


@cache
def tables() -> dict[str, Any]:
    return _load("tables.yaml")["tables"]


@cache
def metrics() -> dict[str, Any]:
    return _load("metrics.yaml")["metrics"]


@cache
def caveats() -> dict[str, str]:
    return _load("metrics.yaml")["caveats"]


@cache
def source() -> dict[str, Any]:
    return _load("SOURCE.yaml")


def render_metric_sql(name: str, start_date: str, end_date: str) -> str:
    """Fill {start_date}/{end_date} with DATE literals (ISO yyyy-mm-dd only)."""
    for value in (start_date, end_date):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(f"expected yyyy-mm-dd, got {value!r}")
    return metrics()[name]["sql"].replace("{start_date}", f"DATE '{start_date}'").replace(
        "{end_date}", f"DATE '{end_date}'")
