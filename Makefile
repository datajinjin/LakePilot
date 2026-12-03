.PHONY: install data test lint

DATA := data/lakehouse.duckdb

install:
	pip install -e ".[dev]"

data:
	python -m sample_data.generate --out $(DATA)

test:
	python -m pytest

lint:
	ruff check .
