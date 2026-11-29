"""Sporting labels from the two regulation-time scores of each match."""

from decimal import Decimal, InvalidOperation
from math import isfinite
from numbers import Integral, Real

import pandas as pd

from ml.datasets.identity import MATCH_KEY


DEFAULT_GOAL_LINES = (Decimal("0.5"), Decimal("1.5"), Decimal("2.5"), Decimal("3.5"))
DOUBLE_CHANCE = {"1X": ("1", "x"), "2X": ("2", "x"), "12": ("1", "2")}
GOAL_COUNTS = {"match": "goals_total", "home": "goals_home", "away": "goals_away"}


def normalize_goal_lines(lines):
    """Return unique nonnegative half-point lines in ascending order."""
    normalized = set()
    for value in lines:
        try:
            line = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"invalid goal line: {value!r}") from exc
        if (
            not line.is_finite() or not 0 < line < 2**63
            or line != Decimal(int(line)) + Decimal("0.5")
        ):
            raise ValueError(f"goal line must be a positive half-point: {value!r}")
        normalized.add(line.quantize(Decimal("0.1")))
    return tuple(sorted(normalized))


def goal_line_column(side, operator, line):
    return f"{GOAL_COUNTS[side]}_{operator}_{str(line).replace('.', '_')}"


def _goal_counts(values: pd.Series):
    # Capping each side at a signed int64 half keeps a bilateral sum representable.
    counts = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, Real):
            counts.append(pd.NA)
            continue
        if not isinstance(value, Integral) and not isfinite(value):
            counts.append(pd.NA)
            continue
        count = int(value)
        counts.append(count if count == value and 0 <= count <= (2**63 - 1) // 2 else pd.NA)
    return pd.array(counts, dtype="Int64")


def goal_targets(
    results: pd.DataFrame, cohorts: pd.DataFrame, *, lines=DEFAULT_GOAL_LINES,
) -> pd.DataFrame:
    """Join canonical scores to the existing cohort. Non-null labels are eligible."""
    normalized = normalize_goal_lines(lines)
    scores = results[[*MATCH_KEY, "home_score", "away_score"]].copy()
    membership = cohorts[[*MATCH_KEY, "block"]]
    if scores[MATCH_KEY].isna().any().any() or membership[MATCH_KEY].isna().any().any():
        raise ValueError("goal labels require non-null sporting identities")
    for column in ("home_score", "away_score"):
        scores[column] = _goal_counts(scores[column])
    # Cohorts are the requested population. An unmatched score yields null labels.
    joined = membership.merge(scores, on=MATCH_KEY, how="left", validate="one_to_one")
    home, away = joined["home_score"], joined["away_score"]
    complete = home.notna() & away.notna()

    outcomes = pd.Series(pd.NA, index=joined.index, dtype="string")
    for name, mask in (("1", home.gt(away)), ("x", home.eq(away)), ("2", home.lt(away))):
        outcomes.loc[mask.fillna(False)] = name
    btts = (home.gt(0) & away.gt(0)).where(complete, pd.NA)
    labels = {
        "goals_home": home, "goals_away": away, "goals_total": home + away,
        "result_1x2": outcomes, "btts_yes": btts, "btts_no": ~btts,
    }
    for selection, outcomes_covered in DOUBLE_CHANCE.items():
        labels[f"double_chance_{selection}"] = (
            outcomes.isin(outcomes_covered).astype("boolean").where(complete, pd.NA)
        )
    for side, column in GOAL_COUNTS.items():
        for line in normalized:
            over = labels[column].gt(int(line))
            labels[goal_line_column(side, "over", line)] = over
            labels[goal_line_column(side, "under", line)] = ~over
    return pd.concat([joined[[*MATCH_KEY, "block"]], pd.DataFrame(labels)], axis=1)
