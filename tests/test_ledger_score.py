"""Tests for the ledger audit and live score (docs/eval_plan.md, "Live forecast ledger").

Checks: the audit catches look-ahead, a wrong target month, duplicate keys, an outcome
that does not match its CBA file; a forecast written after its outcome is late and never
scored; the MAE is hand-checkable; no claim is allowed before twelve scored origins; and
a ledger file is append-only, in the data as committed and in the repo's git history.
No test touches the network.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from household_credit_stress import forecast, ledger_score

ROOT = Path(__file__).resolve().parents[1]

CBA_HEADER = "# Source: test file\nmonth,region,mortgages,arrears\n"


def _forecast_row(origin: str, horizon: int = 1, region: str = "ON", **over: str) -> dict[str, str]:
    target = str(pd.Period(origin, freq="M") + horizon)
    row = {
        "origin_month": origin,
        "target_month": target,
        "horizon": str(horizon),
        "region": region,
        "forecast_bp": "30.00",
        "lo80_bp": "29.00",
        "hi80_bp": "31.00",
        "persistence_bp": "28.00",
        "ar1_bp": "29.00",
        "arrears_through": origin,
        "unemployment_through": str(pd.Period(origin, freq="M") + 1),
        "rate_through": str(pd.Period(origin, freq="M") + 1),
        "model_version": "0.1.0",
        "written_at": "2026-01-01T00:00:00+00:00",
    }
    row.update(over)
    return row


def _outcome_row(
    target: str, region: str = "ON", actual: str = "32.00", **over: str
) -> dict[str, str]:
    row = {
        "target_month": target,
        "region": region,
        "actual_bp": actual,
        "cba_file": f"data/raw/cba/{target}.csv",
        "first_seen_at": "2026-02-01T00:00:00+00:00",
    }
    row.update(over)
    return row


def _frames(
    forecasts: list[dict[str, str]], outcomes: list[dict[str, str]]
) -> tuple[pd.DataFrame, pd.DataFrame]:
    return (
        pd.DataFrame(forecasts, columns=forecast.FORECASTS_COLUMNS),
        pd.DataFrame(outcomes, columns=forecast.OUTCOMES_COLUMNS),
    )


def _data_dir(tmp_path: Path, target: str = "2026-02", region: str = "ON") -> Path:
    """A data dir whose CBA file for `target` gives 32.00 bp for `region`."""
    cba = tmp_path / "data" / "raw" / "cba"
    cba.mkdir(parents=True)
    (cba / f"{target}.csv").write_text(
        CBA_HEADER + f"{target}-01,{region},1000000,3200\n", encoding="utf-8"
    )
    return tmp_path / "data"


# Audit -------------------------------------------------------------------------------


def test_audit_is_clean_for_a_well_formed_ledger(tmp_path: Path) -> None:
    forecasts, outcomes = _frames([_forecast_row("2026-01")], [_outcome_row("2026-02")])
    assert ledger_score.audit(forecasts, outcomes, _data_dir(tmp_path)) == []


def test_audit_catches_an_arrears_input_after_the_origin() -> None:
    forecasts, outcomes = _frames([_forecast_row("2026-01", arrears_through="2026-02")], [])
    problems = ledger_score.audit(forecasts, outcomes)
    assert any("arrears_through" in p for p in problems)


def test_audit_catches_a_driver_more_than_a_month_past_the_origin() -> None:
    forecasts, outcomes = _frames([_forecast_row("2026-01", rate_through="2026-03")], [])
    assert any("rate_through" in p for p in ledger_score.audit(forecasts, outcomes))


def test_audit_catches_a_wrong_target_month() -> None:
    forecasts, outcomes = _frames([_forecast_row("2026-01", target_month="2026-04")], [])
    assert any("origin plus horizon" in p for p in ledger_score.audit(forecasts, outcomes))


def test_audit_catches_a_forecast_outside_its_interval() -> None:
    forecasts, outcomes = _frames([_forecast_row("2026-01", forecast_bp="35.00")], [])
    assert any("80% interval" in p for p in ledger_score.audit(forecasts, outcomes))


def test_audit_catches_a_duplicate_origin_key() -> None:
    forecasts, outcomes = _frames([_forecast_row("2026-01"), _forecast_row("2026-01")], [])
    assert any("sharing an origin key" in p for p in ledger_score.audit(forecasts, outcomes))


def test_audit_catches_an_outcome_with_no_forecast(tmp_path: Path) -> None:
    forecasts, outcomes = _frames(
        [_forecast_row("2026-01", region="CA")], [_outcome_row("2026-02")]
    )
    problems = ledger_score.audit(forecasts, outcomes, _data_dir(tmp_path))
    assert any("no forecast has this target" in p for p in problems)


def test_audit_catches_an_outcome_that_does_not_match_its_cba_file(tmp_path: Path) -> None:
    forecasts, outcomes = _frames(
        [_forecast_row("2026-01")], [_outcome_row("2026-02", actual="40.00")]
    )
    problems = ledger_score.audit(forecasts, outcomes, _data_dir(tmp_path))
    assert any("does not match the file" in p for p in problems)


def test_audit_catches_an_outcome_whose_cba_file_is_missing(tmp_path: Path) -> None:
    forecasts, outcomes = _frames([_forecast_row("2026-01")], [_outcome_row("2026-02")])
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    assert any("not in the archive" in p for p in ledger_score.audit(forecasts, outcomes, data_dir))


def test_audit_catches_wrong_columns() -> None:
    forecasts = pd.DataFrame({"origin_month": ["2026-01"]})
    _, outcomes = _frames([], [])
    assert any("columns" in p for p in ledger_score.audit(forecasts, outcomes))


# Score -------------------------------------------------------------------------------


def test_score_mae_matches_a_hand_calculation() -> None:
    # Two scored rows at h1. Actual 32 and 34; arx 30 and 31; persistence 28 and 28;
    # AR(1) 29 and 29. MAE: arx (2 + 3) / 2, persistence (4 + 6) / 2, AR(1) (3 + 5) / 2.
    forecasts, outcomes = _frames(
        [
            _forecast_row("2026-01", forecast_bp="30.00"),
            _forecast_row("2026-02", forecast_bp="31.00"),
        ],
        [_outcome_row("2026-02", actual="32.00"), _outcome_row("2026-03", actual="34.00")],
    )
    h1 = ledger_score.score(forecasts, outcomes)["by_horizon"]["h1"]
    assert h1["scored_rows"] == 2
    assert h1["scored_origins"] == 2
    assert h1["mae_bp"] == {"arx": 2.5, "persistence": 5.0, "ar1": 4.0}
    assert h1["arx_minus_ar1_bp"] == -1.5


def test_score_counts_pending_rows_and_leaves_a_horizon_without_scores_empty() -> None:
    forecasts, outcomes = _frames(
        [_forecast_row("2026-01"), _forecast_row("2026-01", horizon=3)],
        [_outcome_row("2026-02")],
    )
    result = ledger_score.score(forecasts, outcomes)
    assert result["by_horizon"]["h1"]["scored_rows"] == 1
    h3 = result["by_horizon"]["h3"]
    assert (h3["scored_rows"], h3["pending_rows"]) == (0, 1)
    assert h3["mae_bp"] == {"arx": None, "persistence": None, "ar1": None}
    assert h3["arx_minus_ar1_bp"] is None
    assert result["latest_scored_target"] == "2026-02"


def test_a_forecast_written_after_its_outcome_is_late_and_never_scored() -> None:
    forecasts, outcomes = _frames(
        [_forecast_row("2026-01", written_at="2026-03-01T00:00:00+00:00")],
        [_outcome_row("2026-02", first_seen_at="2026-02-01T00:00:00+00:00")],
    )
    h1 = ledger_score.score(forecasts, outcomes)["by_horizon"]["h1"]
    assert (h1["scored_rows"], h1["late_rows"]) == (0, 1)
    assert h1["mae_bp"]["arx"] is None


def test_no_claim_is_allowed_before_twelve_scored_origins() -> None:
    def build(n_origins: int) -> dict[str, Any]:
        origins = [str(pd.Period("2025-01", freq="M") + i) for i in range(n_origins)]
        forecasts, outcomes = _frames(
            [_forecast_row(o) for o in origins],
            [_outcome_row(str(pd.Period(o, freq="M") + 1)) for o in origins],
        )
        h1: dict[str, Any] = ledger_score.score(forecasts, outcomes)["by_horizon"]["h1"]
        return h1

    assert ledger_score.MIN_ORIGINS_FOR_CLAIM == 12
    assert build(11)["verdict"] == "too_few_origins"
    assert build(12)["verdict"] == "enough_to_assess"


def test_write_score_writes_lf_json_that_matches_the_score(tmp_path: Path) -> None:
    ledger_dir = tmp_path / "ledger"
    ledger_dir.mkdir()
    forecasts, outcomes = _frames([_forecast_row("2026-01")], [_outcome_row("2026-02")])
    forecasts.to_csv(ledger_dir / "forecasts.csv", index=False)
    outcomes.to_csv(ledger_dir / "outcomes.csv", index=False)
    result = ledger_score.write_score(ledger_dir, tmp_path / "reports")
    raw = (tmp_path / "reports" / ledger_score.SCORE_FILE).read_bytes()
    assert b"\r" not in raw
    assert json.loads(raw) == result


def test_score_of_an_empty_ledger_has_no_rows_and_no_latest_target(tmp_path: Path) -> None:
    result = ledger_score.score(*ledger_score.read_ledger(tmp_path / "missing"))
    assert result["forecast_rows"] == 0
    assert result["latest_scored_target"] is None


def test_main_refuses_to_write_a_score_for_a_ledger_that_fails_the_audit(
    tmp_path: Path,
) -> None:
    ledger_dir = tmp_path / "ledger"
    ledger_dir.mkdir()
    forecasts, outcomes = _frames([_forecast_row("2026-01", arrears_through="2026-03")], [])
    forecasts.to_csv(ledger_dir / "forecasts.csv", index=False)
    outcomes.to_csv(ledger_dir / "outcomes.csv", index=False)
    code = ledger_score.main(
        [
            "--ledger-dir",
            str(ledger_dir),
            "--data-dir",
            str(tmp_path / "data"),
            "--reports-dir",
            str(tmp_path / "reports"),
        ]
    )
    assert code == 1
    assert not (tmp_path / "reports" / ledger_score.SCORE_FILE).exists()


# Append-only -------------------------------------------------------------------------


def test_is_append_only() -> None:
    assert ledger_score.is_append_only(b"a\nb\n", b"a\nb\nc\n")
    assert ledger_score.is_append_only(b"a\n", b"a\n")
    assert not ledger_score.is_append_only(b"a\nb\n", b"a\nB\nc\n")
    assert not ledger_score.is_append_only(b"a\nb\n", b"a\n")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_append_only_violations_finds_the_commit_that_rewrote_a_row(tmp_path: Path) -> None:
    (tmp_path / "ledger").mkdir()
    path = tmp_path / "ledger" / "forecasts.csv"
    _git(tmp_path, "init", "-q")
    for text in ("h\n1\n", "h\n1\n2\n", "h\n9\n2\n3\n"):
        path.write_bytes(text.encode())
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-q", "-m", "step")
    problems = ledger_score.append_only_violations(tmp_path, "ledger/forecasts.csv")
    assert problems is not None
    assert len(problems) == 1


def test_append_only_violations_is_empty_for_a_growing_file(tmp_path: Path) -> None:
    (tmp_path / "ledger").mkdir()
    path = tmp_path / "ledger" / "forecasts.csv"
    _git(tmp_path, "init", "-q")
    for text in ("h\n", "h\n1\n", "h\n1\n2\n"):
        path.write_bytes(text.encode())
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-q", "-m", "step")
    assert ledger_score.append_only_violations(tmp_path, "ledger/forecasts.csv") == []


def test_append_only_violations_is_none_outside_a_git_repo(tmp_path: Path) -> None:
    assert ledger_score.append_only_violations(tmp_path, "ledger/forecasts.csv") is None


# The committed ledger ----------------------------------------------------------------


def test_the_committed_ledger_passes_the_audit() -> None:
    forecasts, outcomes = ledger_score.read_ledger(ROOT / "ledger")
    assert len(forecasts) > 0
    assert ledger_score.audit(forecasts, outcomes, ROOT / "data") == []


@pytest.mark.parametrize("name", ["forecasts.csv", "outcomes.csv"])
def test_the_committed_ledger_has_only_ever_been_appended_to(name: str) -> None:
    problems = ledger_score.append_only_violations(ROOT, f"ledger/{name}")
    if problems is None:
        pytest.skip("no full git history here (shallow clone or no git)")
    assert problems == []
