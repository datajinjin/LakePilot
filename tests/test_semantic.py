import re

import pytest

from lakepilot import semantic

WINDOW = ("2026-10-01", "2026-11-30")


def test_source_is_pinned():
    src = semantic.source()
    assert re.fullmatch(r"[0-9a-f]{40}", src["commit"])
    assert src["repository"].endswith("/commercelake")


@pytest.mark.parametrize("name", sorted(semantic.metrics()))
def test_every_metric_runs_on_the_sample_lakehouse(backend, name):
    result = backend.query(semantic.render_metric_sql(name, *WINDOW), 100)
    assert result.rows and result.rows[0][-1] is not None, name


def test_metric_matches_mart(backend):
    metric = backend.query(semantic.render_metric_sql("gross_revenue", *WINDOW), 1).rows[0][0]
    mart = backend.query("SELECT SUM(gross_revenue) FROM lakehouse.gold.daily_sales", 1).rows[0][0]
    assert metric == mart


def test_render_rejects_non_dates():
    with pytest.raises(ValueError):
        semantic.render_metric_sql("gross_revenue", "2026-10-01' OR 1=1 --", WINDOW[1])
