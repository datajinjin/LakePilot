"""Per-question execution trace: every model call and tool call, with tokens, cost and latency.

One JSON object per question, appended to a JSONL file. Stage 3 loads these into the lakehouse.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Trace:
    question: str
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    started_at: float = field(default_factory=time.time)
    events: list[dict[str, Any]] = field(default_factory=list)
    outcome: dict[str, Any] = field(default_factory=dict)

    def add(self, kind: str, **data: Any) -> None:
        self.events.append({"kind": kind, "t_ms": round((time.time() - self.started_at) * 1000, 1), **data})

    def totals(self) -> dict[str, Any]:
        llm = [e for e in self.events if e["kind"] == "llm_call"]
        tools = [e for e in self.events if e["kind"] == "tool_call"]
        costs = [e["cost_usd"] for e in llm if e.get("cost_usd") is not None]
        return {
            "llm_calls": len(llm),
            "tool_calls": len(tools),
            "blocked_sql": sum(1 for e in tools if e.get("blocked")),
            "failed_sql": sum(1 for e in tools if e["name"] == "run_sql" and not e["ok"] and not e.get("blocked")),
            "input_tokens": sum(e["input_tokens"] for e in llm),
            "output_tokens": sum(e["output_tokens"] for e in llm),
            "cost_usd": round(sum(costs), 6) if len(costs) == len(llm) and llm else None,
            "elapsed_ms": round((time.time() - self.started_at) * 1000, 1),
        }

    def to_dict(self) -> dict[str, Any]:
        return {"trace_id": self.trace_id, "question": self.question, "totals": self.totals(),
                "outcome": self.outcome, "events": self.events}


class JsonlTraceSink:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, trace: Trace) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(trace.to_dict(), ensure_ascii=False, default=str) + "\n")
