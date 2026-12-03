import duckdb
import pytest

from lakepilot.backends import DuckDBBackend


def test_catalog_name_matches_trino(backend):
    assert backend.query("SELECT COUNT(*) FROM lakehouse.gold.fact_orders", 1).rows[0][0] > 0


def test_backend_is_read_only(backend):
    with pytest.raises(duckdb.Error):
        backend.query("DELETE FROM lakehouse.gold.fact_orders", 1)
    with pytest.raises(duckdb.Error):
        backend.query("CREATE TABLE lakehouse.gold.x (a INT)", 1)


def test_max_rows(backend):
    assert len(backend.query("SELECT * FROM lakehouse.gold.fact_orders", 7).rows) == 7


def test_timeout(lakehouse):
    slow = DuckDBBackend(lakehouse, timeout_s=0.2)
    with pytest.raises(TimeoutError):
        slow.query("SELECT COUNT(*) FROM range(1000000000) a, range(1000) b", 1)


def test_missing_file_is_explained(tmp_path):
    with pytest.raises(FileNotFoundError, match="make data"):
        DuckDBBackend(tmp_path / "nope.duckdb")
