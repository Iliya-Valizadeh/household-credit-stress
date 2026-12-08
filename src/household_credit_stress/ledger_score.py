"""Audit and score the live forecast ledger (docs/eval_plan.md, "Live forecast ledger").

Run with `python -m household_credit_stress.ledger_score`. It reads `ledger/forecasts.csv`
and `ledger/outcomes.csv`, checks that they follow the rules in the evaluation plan, and
writes `reports/ledger_score.json`: for each horizon, how many forecasts are scored, how
many origins they cover, and the mean absolute error of the model and of both baselines.
Nobody types a score by hand (docs/eval_plan.md).

Two things are checked, apart from the score:

- `audit` looks at the rows themselves: the target month is the origin plus the horizon,
  no input runs past what was known at the origin, every graded outcome has a forecast,
  and every `actual_bp` can be rebuilt from the CBA numbers file it names.
- `append_only_violations` walks the git history of a ledger file and fails if any
  version does not start with the version before it ("A check fails if a new version of
  the file does not start with the old version").

A forecast counts as scored only if it was written before the outcome was first seen.
The plan's proof is commit order; `written_at` is machine time kept "for reading only".
So this module uses it as a stand-in, and a row that fails it is reported as late and
never scored. The score makes no claim about beating a baseline before
`MIN_ORIGINS_FOR_CLAIM` scored origins at a horizon (docs/eval_plan.md, "Reporting the
live record").
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pandas as pd

from . import features, forecast

DATA_DIR = forecast.DATA_DIR
LEDGER_DIR = forecast.LEDGER_DIR
REPORTS_DIR = Path("reports")
SCORE_FILE = "ledger_score.json"

# From docs/eval_plan.md, "Reporting the live record".
MIN_ORIGINS_FOR_CLAIM = 12

# Forecast columns that hold a point forecast, by model name.
MODEL_COLUMNS = {"arx": "forecast_bp", "persistence": "persistence_bp", "ar1": "ar1_bp"}
NUMBER_COLUMNS = ["forecast_bp", "lo80_bp", "hi80_bp", "persistence_bp", "ar1_bp"]


def _read(path: Path, columns: list[str]) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame(columns=columns)
    return pd.read_csv(path, dtype=str)


def read_ledger(ledger_dir: Path = LEDGER_DIR) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The forecasts and outcomes files as text columns, empty if a file is missing."""
    return (
        _read(ledger_dir / "forecasts.csv", forecast.FORECASTS_COLUMNS),
        _read(ledger_dir / "outcomes.csv", forecast.OUTCOMES_COLUMNS),
    )


def _cba_actual_bp(cba_file: Path, target_month: str, region: str) -> float | None:
    """The arrears rate in bp that one CBA numbers file gives for a month and region."""
    frame = pd.read_csv(cba_file, comment="#")
    month = pd.Timestamp(f"{target_month}-01")
    hit = frame[(pd.to_datetime(frame["month"]) == month) & (frame["region"] == region)]
    if hit.empty or float(hit.iloc[0]["mortgages"]) == 0:
        return None
    rate = features.BP_PER_UNIT * float(hit.iloc[0]["arrears"]) / float(hit.iloc[0]["mortgages"])
    return round(rate, forecast.DECIMALS)


def _audit_forecasts(forecasts: pd.DataFrame) -> list[str]:
    problems: list[str] = []
    if list(forecasts.columns) != forecast.FORECASTS_COLUMNS:
        return [f"forecasts.csv columns are {list(forecasts.columns)}"]
    duplicated = forecasts.duplicated(list(forecast.FORECASTS_KEY), keep=False)
    if duplicated.any():
        problems.append(f"forecasts.csv has {int(duplicated.sum())} rows sharing an origin key")
    for index, row in forecasts.iterrows():
        where = f"forecasts.csv row {int(str(index)) + 2} ({row['origin_month']} {row['region']})"
        if row["region"] not in features.REGIONS:
            problems.append(f"{where}: unknown region")
        if row["horizon"] not in {str(h) for h in forecast.HORIZONS}:
            problems.append(f"{where}: horizon {row['horizon']} is not one of the ledger horizons")
            continue
        origin = pd.Period(row["origin_month"], freq="M")
        if pd.Period(row["target_month"], freq="M") != origin + int(row["horizon"]):
            problems.append(f"{where}: target month is not origin plus horizon")
        if row["arrears_through"] != row["origin_month"]:
            problems.append(f"{where}: arrears_through is not the origin month")
        known_limit = str(origin + 1)
        for column in ("unemployment_through", "rate_through"):
            if row[column] > known_limit:
                problems.append(f"{where}: {column} {row[column]} is after {known_limit}")
        numbers = pd.to_numeric(row[NUMBER_COLUMNS], errors="coerce")
        if numbers.isna().any():
            problems.append(f"{where}: a forecast column is not a number")
        elif not numbers["lo80_bp"] <= numbers["forecast_bp"] <= numbers["hi80_bp"]:
            problems.append(f"{where}: forecast lies outside its own 80% interval")
    return problems


def _audit_outcomes(forecasts: pd.DataFrame, outcomes: pd.DataFrame, data_dir: Path) -> list[str]:
    problems: list[str] = []
    if list(outcomes.columns) != forecast.OUTCOMES_COLUMNS:
        return [f"outcomes.csv columns are {list(outcomes.columns)}"]
    duplicated = outcomes.duplicated(list(forecast.OUTCOMES_KEY), keep=False)
    if duplicated.any():
        problems.append(f"outcomes.csv has {int(duplicated.sum())} rows sharing a target key")
    forecast_targets = set(zip(forecasts["target_month"], forecasts["region"], strict=True))
    root = data_dir.parent
    for index, row in outcomes.iterrows():
        where = f"outcomes.csv row {int(str(index)) + 2} ({row['target_month']} {row['region']})"
        if (row["target_month"], row["region"]) not in forecast_targets:
            problems.append(f"{where}: no forecast has this target")
        cba_file = root / row["cba_file"]
        if row["cba_file"] != f"data/raw/cba/{row['target_month']}.csv":
            problems.append(f"{where}: cba_file is not the file named for the target month")
        elif not cba_file.exists():
            problems.append(f"{where}: {row['cba_file']} is not in the archive")
        else:
            rebuilt = _cba_actual_bp(cba_file, row["target_month"], row["region"])
            if rebuilt is None or abs(rebuilt - float(row["actual_bp"])) > 1e-6:
                problems.append(f"{where}: actual_bp {row['actual_bp']} does not match the file")
    return problems


def audit(forecasts: pd.DataFrame, outcomes: pd.DataFrame, data_dir: Path = DATA_DIR) -> list[str]:
    """Every way the two ledger files break the evaluation plan. Empty means clean."""
    problems = _audit_forecasts(forecasts)
    if list(forecasts.columns) != forecast.FORECASTS_COLUMNS:
        return problems  # the outcome checks need the forecast columns
    return problems + _audit_outcomes(forecasts, outcomes, data_dir)


def classify(forecasts: pd.DataFrame, outcomes: pd.DataFrame) -> pd.DataFrame:
    """The forecasts with a `status`: `scored`, `late` or `pending`.

    `pending` has no outcome yet. `late` has one, but the forecast was written at or after
    the time the outcome was first seen, so it is never scored.
    """
    merged = forecasts.merge(
        outcomes[["target_month", "region", "actual_bp", "first_seen_at"]],
        on=["target_month", "region"],
        how="left",
    )
    written = pd.to_datetime(merged["written_at"], utc=True)
    seen = pd.to_datetime(merged["first_seen_at"], utc=True)
    status = pd.Series("pending", index=merged.index)
    status[seen.notna() & (written < seen)] = "scored"
    status[seen.notna() & (written >= seen)] = "late"
    merged["status"] = status
    return merged


def score(forecasts: pd.DataFrame, outcomes: pd.DataFrame) -> dict[str, Any]:
    """The live record: counts and MAE per horizon, pooled over regions and origins."""
    rows = classify(forecasts, outcomes)
    by_horizon: dict[str, Any] = {}
    for horizon in forecast.HORIZONS:
        part = rows[rows["horizon"] == str(horizon)]
        scored = part[part["status"] == "scored"]
        actual = pd.to_numeric(scored["actual_bp"])
        exact = {
            model: float((pd.to_numeric(scored[column]) - actual).abs().mean())
            for model, column in MODEL_COLUMNS.items()
        }
        mae: dict[str, float | None] = {m: None for m in MODEL_COLUMNS}
        gap = None
        if len(scored):
            mae = {m: round(v, forecast.DECIMALS) for m, v in exact.items()}
            gap = round(exact["arx"] - exact["ar1"], forecast.DECIMALS)
        n_origins = int(scored["origin_month"].nunique())
        by_horizon[f"h{horizon}"] = {
            "scored_rows": len(scored),
            "scored_origins": n_origins,
            "late_rows": int((part["status"] == "late").sum()),
            "pending_rows": int((part["status"] == "pending").sum()),
            "mae_bp": mae,
            "arx_minus_ar1_bp": gap,
            "verdict": (
                "too_few_origins" if n_origins < MIN_ORIGINS_FOR_CLAIM else "enough_to_assess"
            ),
        }
    graded = rows[rows["status"] != "pending"]
    return {
        "about": (
            "Live record of ledger/forecasts.csv scored against ledger/outcomes.csv "
            "(docs/eval_plan.md, 'Live forecast ledger'). MAE is pooled over regions and "
            "origins. No interval is given and no claim about beating a baseline is made "
            "until a horizon has min_origins_for_claim scored origins."
        ),
        "generated_by": "python -m household_credit_stress.ledger_score",
        "min_origins_for_claim": MIN_ORIGINS_FOR_CLAIM,
        "forecast_rows": len(forecasts),
        "outcome_rows": len(outcomes),
        "latest_scored_target": (str(graded["target_month"].max()) if len(graded) else None),
        "by_horizon": by_horizon,
    }


def write_score(ledger_dir: Path = LEDGER_DIR, reports_dir: Path = REPORTS_DIR) -> dict[str, Any]:
    """Score the ledger and write `ledger_score.json` under `reports_dir`."""
    result = score(*read_ledger(ledger_dir))
    reports_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, indent=2) + "\n"
    # Always LF, so a run on Windows writes the same bytes as a run on Linux.
    (reports_dir / SCORE_FILE).write_text(text, encoding="utf-8", newline="\n")
    return result


def is_append_only(old: bytes, new: bytes) -> bool:
    """True if `new` starts with every byte of `old`, so no earlier row was changed."""
    return new.startswith(old)


def _git(repo: Path, *args: str) -> bytes | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout


def append_only_violations(repo: Path, path: str) -> list[str] | None:
    """Commits whose version of `path` does not start with the version before it.

    Walks the first-parent history, oldest first. Returns `None` when this cannot be
    checked: no git, or a shallow clone that lacks the older versions.
    """
    shallow = _git(repo, "rev-parse", "--is-shallow-repository")
    if shallow is None or shallow.strip() != b"false":
        return None
    listing = _git(repo, "log", "--first-parent", "--reverse", "--format=%H", "--", path)
    if listing is None:
        return None
    problems: list[str] = []
    previous: bytes | None = None
    for sha in listing.decode().split():
        content = _git(repo, "show", f"{sha}:{path}")
        if content is None:
            content = b""  # the file was deleted in this commit
        if previous is not None and not is_append_only(previous, content):
            problems.append(f"{path}: commit {sha[:7]} changed or removed earlier content")
        previous = content
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--ledger-dir", type=Path, default=LEDGER_DIR)
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--reports-dir", type=Path, default=REPORTS_DIR)
    parser.add_argument(
        "--check",
        action="store_true",
        help="audit the ledger files and their git history; write nothing; exit 1 on problems",
    )
    args = parser.parse_args(argv)

    forecasts, outcomes = read_ledger(args.ledger_dir)
    problems = audit(forecasts, outcomes, args.data_dir)
    if args.check:
        repo = args.ledger_dir.resolve().parent
        for name in ("forecasts.csv", "outcomes.csv"):
            found = append_only_violations(repo, f"{args.ledger_dir.name}/{name}")
            if found is None:
                print(f"history of {name} not checked (no git, or a shallow clone)")
            else:
                problems += found
        for problem in problems:
            print(problem)
        print("ledger check: " + ("failed" if problems else "clean"))
        return 1 if problems else 0

    if problems:
        for problem in problems:
            print(problem)
        print("ledger audit failed; score not written")
        return 1
    result = write_score(args.ledger_dir, args.reports_dir)
    for key, part in result["by_horizon"].items():
        print(
            f"{key}: {part['scored_rows']} scored rows over {part['scored_origins']} origins, "
            f"MAE {part['mae_bp']}, verdict {part['verdict']}"
        )
    print(f"Wrote {args.reports_dir / SCORE_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
