"""Tests for redrawing the headline chart from `metrics.json` (`evaluate --figures-only`).

The redraw runs no backtest, so it must not add a row to the test-run log. The chart
shows every horizon that has a test-period score and skips one that has none.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

from household_credit_stress import evaluate

ROOT = Path(__file__).resolve().parents[1]
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _copy_metrics(tmp_path: Path) -> Path:
    reports = tmp_path / "reports"
    reports.mkdir()
    shutil.copy(ROOT / "reports" / evaluate.METRICS_FILE, reports / evaluate.METRICS_FILE)
    return reports


def test_redraw_writes_a_png_from_the_committed_metrics(tmp_path: Path) -> None:
    reports = _copy_metrics(tmp_path)
    evaluate.redraw_figures(reports)
    chart = reports / "figures" / evaluate.FIGURE_NAME
    assert chart.read_bytes().startswith(PNG_MAGIC)


def test_redraw_skips_a_horizon_with_no_test_score(tmp_path: Path) -> None:
    reports = _copy_metrics(tmp_path)
    metrics = json.loads((reports / evaluate.METRICS_FILE).read_text(encoding="utf-8"))
    shortened = copy.deepcopy(metrics)
    shortened["model"]["h3"] = None
    (reports / evaluate.METRICS_FILE).write_text(json.dumps(shortened), encoding="utf-8")
    evaluate.redraw_figures(reports)
    one_horizon = (reports / "figures" / evaluate.FIGURE_NAME).read_bytes()

    (reports / evaluate.METRICS_FILE).write_text(json.dumps(metrics), encoding="utf-8")
    evaluate.redraw_figures(reports)
    assert (reports / "figures" / evaluate.FIGURE_NAME).read_bytes() != one_horizon


def test_redraw_draws_nothing_when_no_horizon_has_a_score(tmp_path: Path) -> None:
    reports = _copy_metrics(tmp_path)
    metrics = json.loads((reports / evaluate.METRICS_FILE).read_text(encoding="utf-8"))
    metrics["model"]["h1"] = None
    metrics["model"]["h3"] = None
    (reports / evaluate.METRICS_FILE).write_text(json.dumps(metrics), encoding="utf-8")
    evaluate.redraw_figures(reports)
    assert not (reports / "figures").exists()


def test_figures_only_flag_logs_no_test_run(tmp_path: Path) -> None:
    reports = _copy_metrics(tmp_path)
    code = evaluate.main(["--figures-only", "--reports-dir", str(reports)])
    assert code == 0
    assert (reports / "figures" / evaluate.FIGURE_NAME).exists()
    assert not (reports / "test_runs.csv").exists()
