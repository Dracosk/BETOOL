from collections.abc import Mapping
import pandas as pd
from ml.datasets.identity import MATCH_KEY, _utc, historical_result_delay


# Half-open kickoff intervals. July boundaries precede the new domestic seasons.
DEFAULT_BOUNDARIES = {
    "train": "2021-07-01T00:00:00Z",
    "validation": "2024-07-01T00:00:00Z",
    "calibration": "2025-07-01T00:00:00Z",
    "test": "2026-07-01T00:00:00Z",
    "end": "2026-12-01T00:00:00Z",
}
BLOCKS = ("train", "validation", "calibration", "test")
OBJECTIVES = {
    "goals": ("home_score", "away_score"),
    "corners": ("corner_kicks_home", "corner_kicks_away"),
    "shots": ("total_shots_home", "total_shots_away"),
    "shots_on_target": ("shots_on_target_home", "shots_on_target_away"),
}


def chronological_targets(
    results: pd.DataFrame, boundaries: Mapping[str, str], *, horizon_hours: int = 6,
) -> pd.DataFrame:
    """Assign each canonical result to one block using its scheduled kickoff."""
    if set(boundaries) != {*BLOCKS, "end"}:
        raise ValueError("boundaries require train, validation, calibration, test and end")
    edges = [_utc(boundaries[name], name) for name in (*BLOCKS, "end")]
    if any(left >= right for left, right in zip(edges, edges[1:])):
        raise ValueError("boundaries must be strictly increasing")
    if results.duplicated(MATCH_KEY).any() or not results["kind"].eq("result").all():
        raise ValueError("targets require one canonical finished result per match")
    horizon = pd.Timedelta(hours=horizon_hours)
    if pd.isna(horizon) or horizon <= pd.Timedelta(0):
        raise ValueError("forecast horizon must be positive")
    targets = results[[*MATCH_KEY, "kickoff_at_utc"]].copy()
    targets["cutoff_at_utc"] = targets["kickoff_at_utc"] - horizon
    targets["block"] = pd.cut(targets["kickoff_at_utc"], edges, right=False, labels=BLOCKS)
    for objective, columns in OBJECTIVES.items():
        targets[f"eligible_{objective}"] = results[list(columns)].notna().all(axis=1)
    return targets


def attach_blocks(representations: pd.DataFrame, targets: pd.DataFrame) -> pd.DataFrame:
    """Propagate the canonical assignment to every representation of a match."""
    return representations.merge(
        targets[[*MATCH_KEY, "block"]], on=MATCH_KEY, how="left", validate="many_to_one",
    )


def fit_cohort(
    targets: pd.DataFrame, *, block: str, fit_at_utc,
    historical_result_delay_hours: int, objective: str | None = None,
) -> pd.DataFrame:
    """Select reconstructed fit labels using an assumed historical delay.

    A future verifiable fit must resolve versions available at its fit cut
    before building labels.
    """
    if "mode" not in targets or not targets["mode"].eq("reconstructed").fillna(False).all():
        raise ValueError("fit labels require explicit mode=reconstructed on every row")
    if block not in BLOCKS[:-1]:
        raise ValueError("only train, validation and calibration may supply fit labels")
    limit = _utc(fit_at_utc, "fit_at_utc") - historical_result_delay(historical_result_delay_hours)
    mask = targets["block"].eq(block) & targets["kickoff_at_utc"].lt(limit)
    if objective is not None:
        mask &= targets[f"eligible_{objective}"]
    return targets.loc[mask].copy()


def history_counts(
    targets: pd.DataFrame, results: pd.DataFrame, *, historical_result_delay_hours: int,
) -> pd.DataFrame:
    """Count eligible prior results and bilateral inputs at each fixed target cut."""
    delay = historical_result_delay(historical_result_delay_hours)
    if results.duplicated(MATCH_KEY).any() or not results["kind"].eq("result").all():
        raise ValueError("history requires one canonical finished result per match")
    limits = targets["cutoff_at_utc"] - delay
    kickoff = results["kickoff_at_utc"].sort_values()
    counts = pd.DataFrame({"results": kickoff.searchsorted(limits, side="left")}, index=targets.index)
    for objective, columns in OBJECTIVES.items():
        eligible = results[list(columns)].notna().all(axis=1)
        counts[objective] = kickoff.loc[eligible].searchsorted(limits, side="left")
    return counts
