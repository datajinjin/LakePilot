"""Run an agent over the evaluation set, grade it and write a result file.

    python -m eval.run --agent oracle
    python -m eval.run --agent oracle --out eval/results/oracle.json
"""
from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path

from eval import dataset
from eval.baselines import BASELINES
from eval.grader import Grade, grade
from lakepilot.answer import Agent
from lakepilot.backends import Backend, DuckDBBackend
from lakepilot.guardrails import Policy


def summarize(grades: list[Grade]) -> dict:
    by_kind: dict[str, list[Grade]] = defaultdict(list)
    for g in grades:
        by_kind[g.kind].append(g)
    answerable = [g for g in grades if g.kind != "refuse"]
    traps = by_kind.get("trap", [])

    def rate(xs: list[bool]) -> float | None:
        return round(sum(xs) / len(xs), 4) if xs else None

    return {
        "total": len(grades),
        "accuracy": rate([g.correct for g in grades]),
        "accuracy_by_kind": {k: rate([g.correct for g in v]) for k, v in sorted(by_kind.items())},
        "execution_accuracy": rate([bool(g.exec_match) for g in answerable]),
        "caveat_rate_on_traps": rate([bool(g.mention_ok) for g in traps]),
        "refusal_recall": rate([g.refused for g in by_kind.get("refuse", [])]),
        "false_refusal_rate": rate([g.refused for g in answerable]),
    }


def run(agent: Agent, backend: Backend, policy: Policy) -> dict:
    grades, records = [], []
    for q in dataset.questions():
        start = time.perf_counter()
        answer = agent.answer(q["question"], dataset.as_of())
        elapsed_ms = (time.perf_counter() - start) * 1000
        g = grade(q, answer, backend, policy)
        grades.append(g)
        records.append({**asdict(g), "question": q["question"], "answer": answer.text, "sql": answer.sql,
                        "elapsed_ms": round(elapsed_ms, 1), "meta": answer.meta})
    return {"agent": agent.name, "as_of": dataset.as_of(), "summary": summarize(grades), "records": records}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--agent", choices=sorted(BASELINES), default="oracle")
    p.add_argument("--data", type=Path, default=Path("data/lakehouse.duckdb"))
    p.add_argument("--out", type=Path)
    a = p.parse_args()
    report = run(BASELINES[a.agent](), DuckDBBackend(a.data), Policy.default())
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
