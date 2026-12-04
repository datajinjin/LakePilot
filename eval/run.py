"""Run an agent over the evaluation set, grade it and write a result file.

    python -m eval.run --agent oracle
    python -m eval.run --agent lakepilot --out eval/results/run.json   # needs OPENAI_API_KEY, OPENAI_MODEL
    python -m eval.run --agent lakepilot --no-output-guard              # model only, no caveat guard
    python -m eval.run --agent lakepilot --repeat 3 --out r.json        # 3 runs: mean, range, flaky questions
    python -m eval.run --agent lakepilot --repeat 3 --no-metrics ...    # ablations: also --compact-schema,
                                                                        # --no-final-check, --no-output-guard

Model answers vary between runs even at temperature 0, so compare setups with --repeat, not single runs.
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
from lakepilot.agent import LakePilotAgent
from lakepilot.answer import Agent
from lakepilot.backends import Backend, DuckDBBackend
from lakepilot.guardrails import Policy
from lakepilot.tracing import JsonlTraceSink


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


def cost_summary(records: list[dict]) -> dict:
    metas = [r["meta"] for r in records if r["meta"].get("llm_calls")]
    if not metas:
        return {}
    costs = [m["cost_usd"] for m in metas]
    n = len(metas)
    return {
        "avg_llm_calls": round(sum(m["llm_calls"] for m in metas) / n, 2),
        "avg_tool_calls": round(sum(m["tool_calls"] for m in metas) / n, 2),
        "blocked_sql_total": sum(m["blocked_sql"] for m in metas),
        "failed_sql_total": sum(m["failed_sql"] for m in metas),
        "avg_input_tokens": round(sum(m["input_tokens"] for m in metas) / n),
        "avg_output_tokens": round(sum(m["output_tokens"] for m in metas) / n),
        "total_cost_usd": round(sum(costs), 4) if all(c is not None for c in costs) else None,
        "avg_elapsed_ms": round(sum(m["elapsed_ms"] for m in metas) / n),
        "output_guard_added": sum(1 for m in metas if m.get("caveats_added")),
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
    summary = {**summarize(grades), **cost_summary(records)}
    return {"agent": agent.name, "eval_version": dataset.version(), "as_of": dataset.as_of(),
            "summary": summary, "records": records}


def aggregate(reports: list[dict]) -> dict:
    """Mean/min/max of the headline numbers over repeated runs, and how often each question was right."""
    def stats(values: list[float]) -> dict:
        return {"mean": round(sum(values) / len(values), 4), "min": min(values), "max": max(values)}

    summaries = [r["summary"] for r in reports]
    kinds = sorted(summaries[0]["accuracy_by_kind"])
    per_question: dict[str, int] = defaultdict(int)
    for r in reports:
        for rec in r["records"]:
            per_question[rec["qid"]] += int(rec["correct"])
    n = len(reports)
    return {
        "runs": n,
        "accuracy": stats([s["accuracy"] for s in summaries]),
        "accuracy_by_kind": {k: stats([s["accuracy_by_kind"][k] for s in summaries]) for k in kinds},
        "always_wrong": sorted(q for q, c in per_question.items() if c == 0),
        "flaky": {q: f"{c}/{n}" for q, c in sorted(per_question.items()) if 0 < c < n},
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--agent", choices=sorted(BASELINES) + ["lakepilot"], default="oracle")
    p.add_argument("--data", type=Path, default=Path("data/lakehouse.duckdb"))
    p.add_argument("--out", type=Path)
    p.add_argument("--traces", type=Path, default=Path("traces/eval.jsonl"))
    p.add_argument("--no-output-guard", action="store_true")
    p.add_argument("--no-metrics", action="store_true", help="ablation: no metric list, no get_metric tool")
    p.add_argument("--compact-schema", action="store_true",
                   help="ablation: one line per table in the prompt, columns fetched with describe_table")
    p.add_argument("--no-final-check", action="store_true", help="ablation: accept the final answer unchecked")
    p.add_argument("--repeat", type=int, default=1, help="run the whole set this many times")
    a = p.parse_args()
    backend, policy = DuckDBBackend(a.data), Policy.default()
    if a.agent == "lakepilot":
        from lakepilot.llm import OpenAIClient

        agent: Agent = LakePilotAgent(OpenAIClient(), backend, policy, trace_sink=JsonlTraceSink(a.traces),
                                      output_guard=not a.no_output_guard, metrics=not a.no_metrics,
                                      full_schema=not a.compact_schema, final_check=not a.no_final_check)
    else:
        agent = BASELINES[a.agent]()
    reports = []
    for i in range(a.repeat):
        reports.append(run(agent, backend, policy))
        print(f"run {i + 1}/{a.repeat}:", json.dumps(reports[-1]["summary"], ensure_ascii=False))
    report = reports[0] if a.repeat == 1 else {
        "agent": agent.name, "eval_version": dataset.version(), "as_of": dataset.as_of(),
        "aggregate": aggregate(reports), "runs": reports}
    print(json.dumps(report["aggregate"] if "aggregate" in report else report["summary"], ensure_ascii=False, indent=2))
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
