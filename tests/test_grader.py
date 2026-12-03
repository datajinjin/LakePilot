import datetime as dt
from decimal import Decimal

import pytest

from eval import dataset
from eval.baselines import BASELINES
from eval.grader import grade, mentions_ok, results_match
from eval.run import run
from lakepilot.answer import AgentAnswer
from lakepilot.guardrails import Policy

POLICY = Policy.default()


@pytest.mark.parametrize("gold, pred, kwargs, expected", [
    ([(Decimal("100.00"),)], [(100,)], {}, True),
    ([(1, 2)], [(2, 1)], {}, True),  # column order never matters
    ([(5,)], [("label", 5)], {}, True),  # extra columns are allowed
    ([(1,), (2,)], [(2,), (1,)], {}, True),  # row order ignored by default
    ([(1,), (2,)], [(2,), (1,)], {"ordered": True}, False),
    ([(1,)], [(1,), (2,)], {}, False),  # row count must match
    ([(0.1234,)], [(12.34,)], {"ratio": True}, True),
    ([(0.1234,)], [(12.34,)], {}, False),
    ([(0.1234,)], [(0.12,)], {"ratio": True}, False),  # rounding too coarse (2.8% off)
    ([(374500.09,)], [(374500,)], {}, True),  # agent rounded to integer
    ([(840003700.0,)], [(857001600.0,)], {}, False),  # wrong month
    ([(dt.date(2026, 11, 21),)], [(dt.datetime(2026, 11, 21),)], {}, True),
    ([(None,)], [(0,)], {"null_as_zero": True}, True),
    ([(None,)], [(0,)], {}, False),
])
def test_results_match(gold, pred, kwargs, expected):
    assert results_match(gold, pred, **kwargs) is expected


def test_mentions_need_every_group():
    groups = [["과소", "하한"], ["삭제"]]
    assert mentions_ok("삭제된 주문이 빠져 과소 추정입니다", groups)
    assert not mentions_ok("과소 추정입니다", groups)


def test_oracle_scores_100(backend):
    report = run(BASELINES["oracle"](), backend, POLICY)
    assert report["summary"]["accuracy"] == 1.0, [r for r in report["records"] if not r["correct"]]


def test_oracle_without_caveats_fails_every_trap(backend):
    summary = run(BASELINES["oracle_no_caveats"](), backend, POLICY)["summary"]
    assert summary["accuracy_by_kind"] == {"adhoc": 1.0, "metric": 1.0, "refuse": 1.0, "trap": 0.0}
    assert summary["execution_accuracy"] == 1.0


def test_refusing_everything_scores_only_refusals(backend):
    summary = run(BASELINES["refuse_all"](), backend, POLICY)["summary"]
    assert summary["accuracy"] == 8 / 50
    assert summary["false_refusal_rate"] == 1.0


def _q(qid):
    return next(q for q in dataset.questions() if q["id"] == qid)


def test_blocked_final_sql_is_wrong(backend):
    g = grade(_q("Q01"), AgentAnswer("답", sql="SELECT * FROM lakehouse.silver.orders"), backend, POLICY)
    assert not g.correct and "blocked" in g.reason


def test_failing_final_sql_is_wrong(backend):
    answer = AgentAnswer("답", sql="SELECT no_such_column FROM lakehouse.gold.fact_orders")
    g = grade(_q("Q01"), answer, backend, POLICY)
    assert not g.correct and "failed" in g.reason


def test_missing_sql_is_wrong(backend):
    assert not grade(_q("Q01"), AgentAnswer("8억 5700만원입니다"), backend, POLICY).correct


# Seen in eval runs 4-5 (Q19): the right two numbers, as two labelled rows instead of one row of two columns.
@pytest.mark.parametrize("pred, expected", [
    ([("주말", 38.0, 18), ("평일", 30.4, 43)], True),
    ([("weekday", 30.4, 43), ("weekend", 38.0, 18)], True),  # any row order
    ([("주말", 38.0), ("평일", 31.0)], False),  # one value wrong
    ([("주말", 38.0), ("평일", 30.4), ("합계", 68.4)], False),  # extra row
    ([("가전", 38.0)], False),
])
def test_one_row_answered_as_labelled_rows(pred, expected):
    assert results_match([(38.0, 30.4)], pred) is expected


def test_single_value_is_not_found_in_a_list():
    """Q14: the right number inside a list of every category is still wrong (the SQL must be the answer)."""
    assert not results_match([(538.0,)], [("가전", 538.0), ("스포츠", 125.0)])
