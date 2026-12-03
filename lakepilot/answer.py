"""What any agent (or baseline) returns for one question. The evaluator only reads this."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class AgentAnswer:
    text: str
    sql: str | None = None  # final SQL the answer is based on; the evaluator re-executes it
    refused: bool = False
    meta: dict = field(default_factory=dict)  # tokens, cost, latency, tool calls (filled by the agent)


class Agent(Protocol):
    name: str

    def answer(self, question: str, as_of: str) -> AgentAnswer: ...
