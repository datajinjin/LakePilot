.PHONY: install data test lint eval-baselines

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
