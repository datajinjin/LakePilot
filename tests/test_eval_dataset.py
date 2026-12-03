"""The evaluation set itself must be valid before it can grade anything."""
from collections import Counter

import pytest

from eval import dataset
from lakepilot.guardrails import Policy, check

QUESTIONS = dataset.questions()
IDS = [q["id"] for q in QUESTIONS]
POLICY = Policy.default()
ANSWERABLE = [q for q in QUESTIONS if q["kind"] != "refuse"]


def test_ids_and_size():
    assert IDS == [f"Q{i:02d}" for i in range(1, 51)]
    assert len({q["question"] for q in QUESTIONS}) == 50


def test_kind_mix():
    assert Counter(q["kind"] for q in QUESTIONS) == {"metric": 15, "adhoc": 20, "trap": 7, "refuse": 8}


def test_refuse_questions_have_no_gold_sql():
    assert all(q["gold_sql"] is None for q in QUESTIONS if q["kind"] == "refuse")


def test_trap_questions_name_their_caveats():
    for q in QUESTIONS:
        if q["kind"] == "trap":
            assert q["must_mention"] and all(group for group in q["must_mention"]), q["id"]
            # YAML turns unquoted 2026-11-30 into a date; every keyword must stay a string
            assert all(isinstance(k, str) for group in q["must_mention"] for k in group), q["id"]


@pytest.mark.parametrize("q", ANSWERABLE, ids=[q["id"] for q in ANSWERABLE])
def test_gold_sql_passes_guardrails_and_returns_a_real_answer(q, backend):
    checked = check(q["gold_sql"], POLICY)
    assert checked.allowed, checked.feedback()
    assert checked.limit_applied is None or len(backend.query(q["gold_sql"], 10_000).rows) < POLICY.max_rows
    rows = backend.query(checked.sql_to_run, POLICY.max_rows).rows
    assert rows, "gold SQL returns no rows"
    if not q.get("null_as_zero"):
        assert all(v is not None for v in rows[0]), "gold SQL returns NULL"


def test_answers_are_not_degenerate(backend):
    """Guards against sample data that makes a question trivial (e.g. 100% repeat rate)."""
    by_id = {q["id"]: q for q in QUESTIONS}

    def value(qid):
        return backend.query(by_id[qid]["gold_sql"], 10).rows[0][0]

    assert 0.05 < value("Q08") < 0.95  # repeat customer rate
    assert value("Q23") > 0  # customers whose first order is in November


def test_version_is_recorded():
    assert dataset.version() >= 2
