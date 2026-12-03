from eval.run import aggregate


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
