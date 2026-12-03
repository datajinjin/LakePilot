import json

import pytest

from lakepilot.backends import DuckDBBackend
from sample_data.generate import build


@pytest.fixture(scope="session")
def lakehouse(tmp_path_factory):
    path = tmp_path_factory.mktemp("data") / "lakehouse.duckdb"
    build(path, seed=7)
    return path


@pytest.fixture(scope="session")
def backend(lakehouse):
    return DuckDBBackend(lakehouse)


@pytest.fixture(scope="session")
def truth(lakehouse):
    return json.loads(lakehouse.with_name("truth.json").read_text(encoding="utf-8"))
