.PHONY: install data test lint eval-baselines eval mcp

DATA := data/lakehouse.duckdb

install:
	pip install -e ".[dev]"

data:
	python -m sample_data.generate --out $(DATA)

test:
	python -m pytest

lint:
	ruff check .

eval-baselines: data
	python -m eval.run --agent oracle
	python -m eval.run --agent oracle_no_caveats
	python -m eval.run --agent refuse_all

# Needs OPENAI_API_KEY and OPENAI_MODEL (see .env.example). Costs money: 50 questions x a few model calls.
eval: data
	python -m eval.run --agent lakepilot --out eval/results/lakepilot.json

# MCP server over stdio (what an MCP client such as Claude Desktop runs). Audit log: traces/mcp.jsonl
mcp: data
	python -m lakepilot.mcp_server --data $(DATA) --audit traces/mcp.jsonl
