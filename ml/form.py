from bisect import insort
from collections import Counter, defaultdict
from numbers import Integral
import numpy as np
import pandas as pd
from ml.datasets.identity import (
    DEFAULT_HISTORICAL_RESULT_DELAY_HOURS,
    MATCH_KEY,
    _timestamps,
    historical_result_delay,
    latest_observations,
)
from ml.datasets.zeros import prepare_result_stats


DEFAULT_WINDOWS = (5, 10)
DEFAULT_LEAGUES = (8, 17, 18, 23, 34, 35, 37, 38)
TARGET_CONTEXT = ("home_id", "away_id", "league_id", "season_id", "kickoff_at_utc")
SCORE_PAIRS = (
    ("goals", "home_score", "away_score"),
    ("xg", "expected_goals_home", "expected_goals_away"),
    ("shots", "total_shots_home", "total_shots_away"),
    ("shots_on_target", "shots_on_target_home", "shots_on_target_away"),
    ("corners", "corner_kicks_home", "corner_kicks_away"),
)
METRICS = ("points", *(f"{metric}_{direction}" for metric, _, _ in SCORE_PAIRS
                       for direction in ("for", "against")))
METADATA = (
    "source", "match_id", "team_id", "rival_id", "season_id", "block", "kickoff_at_utc",
    "cutoff_at_utc", "mode", "dataset_version", "backfill_version", "horizon_hours",
    "historical_result_delay_hours", "windows", "form_schema_version",
)
FORM_SCHEMA_VERSION = "team-form-v1"


def _window_sizes(windows):
    sizes = tuple(windows)
    if (
        not sizes or len(set(sizes)) != len(sizes)
        or any(not isinstance(size, Integral) or isinstance(size, bool) or size < 1 for size in sizes)
    ):
        raise ValueError("windows must be distinct positive integers")
    return tuple(int(size) for size in sizes)


def form_columns(windows=DEFAULT_WINDOWS):
    """Column roles and deterministic schema order for both uses of the engine."""
    windows = _window_sizes(windows)
    groups = {"metadata": METADATA, "context": ("is_home", "league")}
    for side in ("team", "rival"):
        groups[side] = (
            f"{side}_season_matches",
            *(name for size in windows
              for name in (f"{side}_last_{size}_matches", *(
                  f"{side}_last_{size}_{metric}_{stat}"
                  for metric in METRICS for stat in ("mean", "valid")
              ))),
        )
    return groups


def _events(history, mode, backfill_version, delay, last_cut):
    if mode == "reconstructed":
        if not isinstance(backfill_version, str) or not backfill_version.strip():
            raise ValueError("reconstructed form requires a pinned backfill_version")
        if "imputed_zero_stats" in history:
            raise ValueError("reconstructed form requires the prepared results of the backfill")
        rows = history.loc[history["backfill_version"].eq(backfill_version)].copy()
        if (rows.empty and not history.empty) or rows.duplicated(MATCH_KEY).any():
            raise ValueError("expected one prepared result per match in the pinned backfill")
        if not rows["kind"].eq("result").all():
            raise ValueError("reconstructed history must contain finished results")
        rows["usable_at"] = rows["kickoff_at_utc"] + delay
        return rows.loc[rows["usable_at"].lt(last_cut)].sort_values("usable_at")

    if backfill_version is not None:
        raise ValueError("verifiable form requires unprepared, availability-stamped versions")
    rows = history.loc[history["available_at_utc"].le(last_cut)].drop_duplicates().reset_index(drop=True)
    # Validate the observed versions once. The sweep still resolves each cut separately.
    latest_observations(rows)
    results = rows["kind"].eq("result")
    if (
        not rows["kind"].isin(["fixture", "result"]).all()
        or rows["availability_evidence"].fillna("").str.strip().eq("").any()
        or rows["extracted_at_utc"].isna().any()
        or rows["extracted_at_utc"].gt(rows["available_at_utc"]).any()
        or rows.loc[results, "kickoff_at_utc"].ge(rows.loc[results, "extracted_at_utc"]).any()
    ):
        raise ValueError("incompatible extraction, kickoff or availability evidence")
    if results.any():
        if "imputed_zero_stats" not in rows:
            raise ValueError("verifiable results require zero provenance from the original version")
        prepared, _ = prepare_result_stats(rows.loc[results])
        metrics = [column for _, home, away in SCORE_PAIRS for column in (home, away)]
        rows.loc[results, metrics] = prepared[metrics]
    return rows.assign(usable_at=rows["available_at_utc"]).sort_values("usable_at")


def _perspective_values(row):
    home = np.array([getattr(row, field) for _, field, _ in SCORE_PAIRS], dtype=float)
    away = np.array([getattr(row, field) for _, _, field in SCORE_PAIRS], dtype=float)
    goals_home, goals_away = home[0], away[0]
    if np.isnan(goals_home) or np.isnan(goals_away):
        points_home = points_away = np.nan
    elif goals_home == goals_away:
        points_home = points_away = 1
    else:
        points_home, points_away = (3, 0) if goals_home > goals_away else (0, 3)
    return (
        np.r_[points_home, np.column_stack((home, away)).ravel()],
        np.r_[points_away, np.column_stack((away, home)).ravel()],
    )


class _TeamHistory:
    """Maintain active results in kickoff order while availability advances."""

    def __init__(self):
        self.order = defaultdict(list)
        self.values = {}
        self.season_counts = Counter()

    def update(self, row, *, remove=False):
        entry = (row.kickoff_at_utc, row.match_id)
        sides = ((None, None) if remove else _perspective_values(row))
        for team_id, values in zip((row.home_id, row.away_id), sides):
            team = (row.source, team_id)
            season = (*team, row.league_id, row.season_id)
            if remove:
                self.order[team].remove(entry)
                del self.values[team, entry]
                self.season_counts[season] -= 1
            else:
                insort(self.order[team], entry)
                self.values[team, entry] = values
                self.season_counts[season] += 1

    def summarize(self, target, team_id, windows, excluded):
        team = (target.source, team_id)
        season = (*team, target.league_id, target.season_id)
        season_count = self.season_counts[season]
        if (excluded is not None and excluded.kind == "result"
                and team_id in (excluded.home_id, excluded.away_id)
                and (excluded.league_id, excluded.season_id) == (target.league_id, target.season_id)):
            season_count -= 1
        recent = [
            self.values[team, entry] for entry in self.order[team][-(max(windows) + 1):]
            if entry[1] != target.match_id
        ]
        values = np.asarray(recent, dtype=float).reshape(-1, len(METRICS))
        stats = [season_count]
        for size in windows:
            window = values[-size:]
            valid = np.isfinite(window)
            counts = valid.sum(axis=0)
            sums = np.where(valid, window, 0).sum(axis=0)
            means = np.divide(sums, counts, out=np.full(len(METRICS), np.nan), where=counts > 0)
            stats.extend((len(window), *(item for pair in zip(means, counts) for item in pair)))
        return stats


def build_form(
    targets: pd.DataFrame, history: pd.DataFrame, *, dataset_version: str,
    mode="reconstructed", backfill_version=None, windows=DEFAULT_WINDOWS, horizon_hours=6,
    historical_result_delay_hours=DEFAULT_HISTORICAL_RESULT_DELAY_HOURS, leagues=DEFAULT_LEAGUES,
) -> pd.DataFrame:
    """Generate home then away rows per target, preserving the original target order.

    Reconstructed runs use prepared results. Verifiable runs use versioned observations
    and require a matching fixture available at the cut for every target.
    """
    windows = _window_sizes(windows)
    groups = form_columns(windows)
    leagues = tuple(leagues)
    if (mode not in {"reconstructed", "verifiable"} or not isinstance(dataset_version, str)
            or not dataset_version.strip()):
        raise ValueError("a supported mode and dataset_version are required")
    horizon = historical_result_delay(horizon_hours)
    if horizon == pd.Timedelta(0):
        raise ValueError("horizon_hours must be positive")
    strict = mode == "reconstructed"
    delay = historical_result_delay(historical_result_delay_hours) if strict else None
    targets = targets.reset_index(drop=True)
    if (
        targets.duplicated(MATCH_KEY).any()
        or targets[[*MATCH_KEY, *TARGET_CONTEXT]].isna().any().any()
        or targets["home_id"].eq(targets["away_id"]).any()
        or not targets["league_id"].isin(leagues).all()
    ):
        raise ValueError("targets require unique match identities and valid teams, season and league")
    targets["block"] = targets.get("block", pd.Series(pd.NA, index=targets.index)).astype("string")
    targets["kickoff_at_utc"] = _timestamps(targets["kickoff_at_utc"], "kickoff_at_utc")
    configured_cut = targets["kickoff_at_utc"] - horizon
    targets["cutoff_at_utc"] = _timestamps(
        targets.get("cutoff_at_utc", configured_cut), "cutoff_at_utc",
    )
    if targets["cutoff_at_utc"].ge(targets["kickoff_at_utc"]).any() or (
        strict and not targets["cutoff_at_utc"].eq(configured_cut).all()
    ):
        raise ValueError("a pre-match cut consistent with the configured reconstruction is required")

    event_rows = _events(history, mode, backfill_version, delay, targets["cutoff_at_utc"].max())
    score_fields = [field for _, home, away in SCORE_PAIRS for field in (home, away)]
    if not event_rows["kind"].eq("result").any():
        event_rows = event_rows.reindex(columns=[
            *event_rows.columns, *(field for field in score_fields if field not in event_rows),
        ])
    event_rows[score_fields] = event_rows[score_fields].astype("Float64").astype("float64")
    events = iter(event_rows.itertuples(index=False))
    event = next(events, None)
    active = {}
    teams = _TeamHistory()
    rows = []
    for target in targets.assign(input_order=targets.index).sort_values(
        ["cutoff_at_utc", "input_order"],
    ).itertuples(index=False):
        cut = target.cutoff_at_utc
        while event is not None and (event.usable_at < cut or (not strict and event.usable_at == cut)):
            key = (event.source, event.match_id)
            previous = active.get(key)
            rank = (event.kind == "result", event.extracted_at_utc)
            if previous is None or rank > (previous.kind == "result", previous.extracted_at_utc):
                if previous is not None and previous.kind == "result":
                    teams.update(previous, remove=True)
                active[key] = event
                if event.kind == "result":
                    teams.update(event)
            event = next(events, None)

        own_match = active.get((target.source, target.match_id))
        if not strict and (
            own_match is None or own_match.kind != "fixture"
            or any(getattr(own_match, field) != getattr(target, field) for field in TARGET_CONTEXT)
        ):
            raise ValueError(f"target fixture not verified at cutoff: {target.source}/{target.match_id}")
        home, away = (
            teams.summarize(target, team, windows, own_match)
            for team in (target.home_id, target.away_id)
        )
        for is_home, team_id, rival_id, own, rival in (
            (True, target.home_id, target.away_id, home, away),
            (False, target.away_id, target.home_id, away, home),
        ):
            metadata = (
                target.source, target.match_id, team_id, rival_id, target.season_id, target.block,
                target.kickoff_at_utc, cut, mode, dataset_version, backfill_version, horizon_hours,
                historical_result_delay_hours if strict else None, ",".join(map(str, windows)),
                FORM_SCHEMA_VERSION,
            )
            rows.append((target.input_order, *metadata, is_home, target.league_id, *own, *rival))
    columns = [name for group in groups.values() for name in group]
    form = pd.DataFrame(rows, columns=["input_order", *columns])
    form = form.sort_values("input_order", kind="stable").drop(columns="input_order").reset_index(drop=True)
    form["league"] = pd.Categorical(form["league"], categories=leagues)
    return form.astype({
        **{name: "string" for name in (
            "source", "block", "mode", "dataset_version", "backfill_version", "windows",
            "form_schema_version",
        )},
        **{name: "int64" for name in ("match_id", "team_id", "rival_id", "season_id", "horizon_hours")},
        "historical_result_delay_hours": "Int64",
        "kickoff_at_utc": "datetime64[us, UTC]",
        "cutoff_at_utc": "datetime64[us, UTC]",
        "is_home": "bool",
        **{name: "float64" if name.endswith("_mean") else "int64"
           for role in ("team", "rival") for name in groups[role]},
    })
