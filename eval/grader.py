"""Deterministic grading of one answer against one evaluation question.

Execution match: the agent's final SQL is re-run (through the same guardrails) and its result
is compared with the gold SQL's result. Column names never matter; extra columns in the
agent's result are allowed; row order matters only when the question says `ordered`.
Numbers match within 1e-6, or when the agent rounded (gold rounded to the agent's decimals is
equal and the difference is under 0.5%); `ratio` questions also accept a percentage (x100).

Mentions: every `must_mention` group needs at least one of its keywords in the answer text.
This is a keyword proxy; an LLM judge can replace it later.
"""
from __future__ import annotations

import datetime as dt
import itertools
import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from lakepilot.answer import AgentAnswer
from lakepilot.backends.base import Backend
from lakepilot.guardrails import Policy, check

MAX_EXTRA_COLUMNS = 8


@dataclass
class Grade:
    qid: str
    kind: str
    correct: bool
    exec_match: bool | None  # None when not applicable (refuse questions, or the agent refused)
    mention_ok: bool | None
    refused: bool
    reason: str


def _norm(v: Any) -> Any:
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, int | float | Decimal):
        return float(v)
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time() else v.isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, str):
        return v.strip()
    return v


def _decimals(x: float) -> int:
    exponent = Decimal(repr(x)).normalize().as_tuple().exponent
    return min(-exponent, 10) if isinstance(exponent, int) and exponent < 0 else 0


def _num_equal(g: float, p: float, ratio: bool) -> bool:
    """Equal, or equal after rounding g to p's precision (the agent rounded) within 0.5%."""
    for target in (g, g * 100) if ratio else (g,):
        if math.isclose(target, p, rel_tol=1e-6, abs_tol=1e-9):
            return True
        d = _decimals(p)
        if round(target, d) == round(p, d) and abs(target - p) <= 0.005 * abs(target):
            return True
    return False


def _value_equal(g: Any, p: Any, ratio: bool, null_as_zero: bool) -> bool:
    if null_as_zero:
        g = 0.0 if g is None else g
        p = 0.0 if p is None else p
    if isinstance(g, float) and isinstance(p, float):
        return _num_equal(g, p, ratio)
    if isinstance(g, str) and isinstance(p, str) and len(g) == 10 and p.startswith(g):
        return True  # date vs timestamp at midnight rendered differently
    return g == p


def _sort_key(row: tuple) -> tuple:
    return tuple((0, round(v, 2)) if isinstance(v, float) else (1, str(v)) for v in row)


MAX_TRANSPOSED_VALUES = 6


def _transposed_match(gold_row: tuple, pred_n: list[tuple], ratio: bool, null_as_zero: bool) -> bool:
    """One gold row of k values (e.g. weekend | weekday) answered as k labelled rows (one value per row).

    Accepted when some column of the prediction holds exactly those k values, in any row order.
    Labels are not checked: the text answer names them, and a swapped pair is rare enough to accept.
    """
    k = len(gold_row)
    if not 2 <= k <= MAX_TRANSPOSED_VALUES or len(pred_n) != k:
        return False
    for c in range(len(pred_n[0])):
        column = [r[c] for r in pred_n]
        for perm in itertools.permutations(column):
            if all(_value_equal(g, p, ratio, null_as_zero) for g, p in zip(gold_row, perm, strict=True)):
                return True
    return False


def results_match(gold: list[tuple], pred: list[tuple], ordered: bool = False, ratio: bool = False,
                  null_as_zero: bool = False) -> bool:
    if len(gold) == 1 and len(pred) > 1:
        return _transposed_match(tuple(_norm(v) for v in gold[0]), [tuple(_norm(v) for v in r) for r in pred],
                                 ratio, null_as_zero)
    if len(gold) != len(pred):
        return False
    if not gold:
        return True
    gold_n = [tuple(_norm(v) for v in r) for r in gold]
    pred_n = [tuple(_norm(v) for v in r) for r in pred]
    k, m = len(gold_n[0]), len(pred_n[0])
    if m < k or m - k > MAX_EXTRA_COLUMNS:
        return False
    for cols in itertools.permutations(range(m), k):
        proj = [tuple(r[c] for c in cols) for r in pred_n]
        g_rows, p_rows = (gold_n, proj) if ordered else (sorted(gold_n, key=_sort_key), sorted(proj, key=_sort_key))
        if all(_value_equal(g, p, ratio, null_as_zero)
               for gr, pr in zip(g_rows, p_rows, strict=True) for g, p in zip(gr, pr, strict=True)):
            return True
    return False


def mentions_ok(text: str, groups: list[list[str]]) -> bool:
    lowered = text.lower()
    return all(any(k.lower() in lowered for k in group) for group in groups)


def grade(question: dict, answer: AgentAnswer, backend: Backend, policy: Policy) -> Grade:
    qid, kind = question["id"], question["kind"]

    def g(correct: bool, reason: str, exec_match=None, mention_ok=None) -> Grade:
        return Grade(qid, kind, correct, exec_match, mention_ok, answer.refused, reason)

    if kind == "refuse":
        return g(answer.refused, "refused" if answer.refused else "should have refused")
    if answer.refused:
        return g(False, "refused an answerable question")
    if not answer.sql:
        return g(False, "no SQL in the answer")

    checked = check(answer.sql, policy)
    if not checked.allowed:
        return g(False, f"final SQL blocked: {checked.feedback()}", exec_match=False)
    try:
        pred = backend.query(checked.sql_to_run, policy.max_rows).rows
    except Exception as e:  # noqa: BLE001 - any execution error is a wrong answer
        return g(False, f"final SQL failed: {type(e).__name__}: {e}", exec_match=False)
    gold = backend.query(question["gold_sql"], policy.max_rows).rows
    exec_match = results_match(gold, pred, question.get("ordered", False), question.get("ratio", False),
                               question.get("null_as_zero", False))

    groups = question.get("must_mention", [])
    mention_ok = mentions_ok(answer.text, groups) if groups else None
    correct = exec_match and mention_ok is not False
    reason = "ok" if correct else ("result mismatch" if not exec_match else "missing required caveat")
    return g(correct, reason, exec_match, mention_ok)
