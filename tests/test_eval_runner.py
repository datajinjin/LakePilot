import json

from eval.baselines import BASELINES
from eval.regrade import regrade_file
from eval.run import aggregate, run
from lakepilot.guardrails import Policy


def _report(acc, correct_by_q):
    return {"summary": {"accuracy": acc, "accuracy_by_kind": {"adhoc": acc}},
            "records": [{"qid": q, "correct": c} for q, c in correct_by_q.items()]}


def test_aggregate_repeated_runs():
    agg = aggregate([_report(0.8, {"Q1": True, "Q2": False, "Q3": True}),
                     _report(0.9, {"Q1": True, "Q2": False, "Q3": False}),
                     _report(1.0, {"Q1": True, "Q2": False, "Q3": True})])
    assert agg["runs"] == 3
    assert agg["accuracy"] == {"mean": 0.9, "min": 0.8, "max": 1.0}
    assert agg["accuracy_by_kind"]["adhoc"]["mean"] == 0.9
    assert agg["always_wrong"] == ["Q2"] and agg["flaky"] == {"Q3": "2/3"}


def test_regrade_matches_the_original_grading(backend, tmp_path):
    """Re-grading stored records with an unchanged grader changes nothing."""
    report = run(BASELINES["oracle"](), backend, Policy.default())
    path = tmp_path / "r.json"
    path.write_text(json.dumps(report, default=str), encoding="utf-8")
    out = regrade_file(path, backend, Policy.default())
    assert out["before"] == out["after"] == 1.0 and out["changed_questions"] == []
