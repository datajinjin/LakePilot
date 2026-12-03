"""Re-grade stored result files with the current grader and keywords. No model calls.

    python -m eval.regrade eval/results/*.json

Use after a grader fix: old runs are re-scored on the same rules, so numbers stay comparable.
The agent's answers and SQL are the stored ones; questions are matched by id.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from eval import dataset
from eval.grader import grade
from eval.run import summarize
from lakepilot.answer import AgentAnswer
from lakepilot.backends import Backend, DuckDBBackend
from lakepilot.guardrails import Policy


def regrade_records(records: list[dict], backend: Backend, policy: Policy) -> list:
    by_id = {q["id"]: q for q in dataset.questions()}
    return [grade(by_id[r["qid"]], AgentAnswer(r["answer"] or "", r["sql"], r["refused"]), backend, policy)
            for r in records]


def regrade_file(path: Path, backend: Backend, policy: Policy) -> dict:
    report = json.loads(path.read_text(encoding="utf-8"))
    runs = report["runs"] if "runs" in report else [report]
    graded = [regrade_records(r["records"], backend, policy) for r in runs]
    after = [summarize(g) for g in graded]
    changed = sorted({rec["qid"] for r, gs in zip(runs, graded, strict=True)
                      for rec, g in zip(r["records"], gs, strict=True) if rec["correct"] != g.correct})

    def mean(xs: list[float]) -> float:
        return round(sum(xs) / len(xs), 4)

    return {"file": path.name, "eval_version": report.get("eval_version", 1), "runs": len(runs),
            "before": mean([r["summary"]["accuracy"] for r in runs]), "after": mean([s["accuracy"] for s in after]),
            "after_by_kind": {k: mean([s["accuracy_by_kind"][k] for s in after]) for k in after[0]["accuracy_by_kind"]},
            "changed_questions": changed}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("files", nargs="+", type=Path)
    p.add_argument("--data", type=Path, default=Path("data/lakehouse.duckdb"))
    a = p.parse_args()
    backend, policy = DuckDBBackend(a.data), Policy.default()
    for f in a.files:
        print(json.dumps(regrade_file(f, backend, policy), ensure_ascii=False))


if __name__ == "__main__":
    main()
