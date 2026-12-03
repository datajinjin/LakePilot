"""Load the evaluation set."""
from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Any

import yaml

QUESTIONS_FILE = Path(__file__).resolve().parent / "questions.yaml"
KINDS = ("metric", "adhoc", "trap", "refuse")


@cache
def load() -> dict[str, Any]:
    return yaml.safe_load(QUESTIONS_FILE.read_text(encoding="utf-8"))


def questions() -> list[dict[str, Any]]:
    return load()["questions"]


def version() -> int:
    return int(load()["version"])


def as_of() -> str:
    return load()["as_of"]
