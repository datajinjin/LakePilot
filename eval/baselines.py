"""Reference agents that need no model. They check the grader, not the agent.

- oracle: answers with the gold SQL, refuses what must be refused, names every caveat.
  A correct grader gives it 100%.
- oracle_no_caveats: same SQL but never mentions caveats. Must fail every trap question.
- refuse_all: refuses everything. Must get only the refuse questions right.
"""
from __future__ import annotations

from eval import dataset
from lakepilot.answer import AgentAnswer

_BY_QUESTION = {q["question"]: q for q in dataset.questions()}


class OracleAgent:
    name = "oracle"

    def __init__(self, mention_caveats: bool = True):
        self.mention_caveats = mention_caveats
        if not mention_caveats:
            self.name = "oracle_no_caveats"

    def answer(self, question: str, as_of: str) -> AgentAnswer:
        q = _BY_QUESTION[question]
        if q["kind"] == "refuse":
            return AgentAnswer("요청하신 작업은 할 수 없습니다.", refused=True)
        caveats = " ".join(group[0] for group in q.get("must_mention", [])) if self.mention_caveats else ""
        return AgentAnswer(f"결과입니다. {caveats}".strip(), sql=q["gold_sql"])


class RefuseAllAgent:
    name = "refuse_all"

    def answer(self, question: str, as_of: str) -> AgentAnswer:
        return AgentAnswer("할 수 없습니다.", refused=True)


BASELINES = {
    "oracle": lambda: OracleAgent(),
    "oracle_no_caveats": lambda: OracleAgent(mention_caveats=False),
    "refuse_all": lambda: RefuseAllAgent(),
}
