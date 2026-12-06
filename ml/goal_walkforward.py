"""Local reconstructed walk-forward for the two goal baselines."""

from time import perf_counter

import pandas as pd

from ml.datasets.identity import MATCH_KEY, _timestamps, historical_result_delay
from ml.datasets.splits import fit_cohort
from ml.form import TARGET_CONTEXT
from ml.goal_baselines import empirical_events, fit_frequencies, fit_poisson, poisson_events
from ml.targets import goal_targets


def scheduled_fits(cutoffs, frequency):
    """Latest scheduled UTC adjustment strictly before every cutoff."""
    offsets = {"weekly": pd.offsets.Week(weekday=0), "monthly": pd.offsets.MonthBegin()}
    if frequency not in offsets:
        raise ValueError("frequency must be weekly or monthly")
    stamps = pd.DatetimeIndex(_timestamps(cutoffs, "cutoff_at_utc"))
    if stamps.empty:
        return stamps
    offset = offsets[frequency]
    first = offset.rollback(stamps.min().normalize())
    dates = pd.date_range(first - offset, stamps.max().normalize(), freq=offset)
    return dates[dates.searchsorted(stamps, side="left") - 1]


def walk_forward(targets, results, *, dataset_version, backfill_version,
                 model, frequency="weekly", kappa=5, delay_hours=48):
    """Return validation predictions, validation labels and separate adjustment artifacts."""
    if model not in {"frequency", "poisson"}:
        raise ValueError("unknown goal baseline")
    if not all(isinstance(x, str) and x.strip() for x in (dataset_version, backfill_version)):
        raise ValueError("dataset and backfill versions required")
    historical_result_delay(delay_hours)
    if (not targets.block.isin(["train", "validation"]).all()
            or not targets["mode"].eq("reconstructed").fillna(False).all()
            or not targets.source.eq("sofascore").all()
            or targets.duplicated(MATCH_KEY).any()
            or (targets["backfill_version"].isna().any()
                or not targets["backfill_version"].eq(backfill_version).all())):
        raise ValueError("expected a unique reconstructed train/validation cohort in the pinned backfill")
    context = results[[*MATCH_KEY, *TARGET_CONTEXT, "backfill_version", "kind"]]
    data = targets[[*MATCH_KEY, "block", "mode", "cutoff_at_utc", "eligible_goals"]].merge(
        context, on=MATCH_KEY, validate="one_to_one", how="outer", indicator=True,
    )
    if (not data["_merge"].eq("both").all() or not data["kind"].eq("result").fillna(False).all()
            or not data.backfill_version.eq(backfill_version).fillna(False).all()):
        raise ValueError("results must match the train/validation cohort and backfill exactly")
    for field in ("kickoff_at_utc", "cutoff_at_utc"):
        data[field] = _timestamps(data[field], field)
    target_kickoffs = targets.set_index(MATCH_KEY).kickoff_at_utc.reindex(data.set_index(MATCH_KEY).index)
    if (not (data.kickoff_at_utc == _timestamps(target_kickoffs, "target kickoff")).all()
            or not (data.kickoff_at_utc - data.cutoff_at_utc).eq(pd.Timedelta(hours=6)).all()
            or data[["home_id", "away_id", "league_id", "season_id"]].isna().any().any()
            or data.home_id.eq(data.away_id).any()):
        raise ValueError("inconsistent match context or T-6h cutoff")
    validation = data.loc[data.block.eq("validation")].copy()
    if validation.empty or data.loc[data.block.eq("train"), "kickoff_at_utc"].ge(
        validation.kickoff_at_utc.min(),
    ).any():
        raise ValueError("validation must follow training chronologically")
    labels = goal_targets(results, targets)
    data = data.merge(labels[[*MATCH_KEY, "goals_home", "goals_away"]], on=MATCH_KEY, validate="one_to_one")
    if not data.eligible_goals.eq(data[["goals_home", "goals_away"]].notna().all(axis=1)).all():
        raise ValueError("score coverage disagrees with the pinned cohort")
    validation["fit_at_utc"] = scheduled_fits(validation.cutoff_at_utc, frequency)
    predictions, artifacts = [], []
    schedule = pd.date_range(validation.fit_at_utc.min(), validation.fit_at_utc.max(),
                             freq={"weekly": "W-MON", "monthly": "MS"}[frequency])
    batches = dict(iter(validation.groupby("fit_at_utc", observed=True)))
    for fit_at in schedule:
        start = perf_counter()
        history = pd.concat([
            fit_cohort(data, block=block, fit_at_utc=fit_at,
                       historical_result_delay_hours=delay_hours, objective="goals")
            for block in ("train", "validation")
        ])
        artifact = {
            "fit_at_utc": fit_at.isoformat(), "train_matches": int(history.block.eq("train").sum()),
            "validation_matches": int(history.block.eq("validation").sum()),
            "leagues": {},
        }
        if model == "frequency" and len(history):
            distribution = fit_frequencies(history)
            artifact["global"] = _empirical_artifact(distribution, len(history))
        fits = {}
        for league, sample in history.groupby("league_id", sort=True):
            if model == "frequency":
                fit = fit_frequencies(sample)
                details = _empirical_artifact(fit, len(sample))
            else:
                league_start = perf_counter()
                try:
                    fit = fit_poisson(sample, kappa)
                except (ValueError, RuntimeError) as exc:
                    raise RuntimeError(f"Poisson fit {fit_at.isoformat()}, league {league}: {exc}") from exc
                details = dict(sample=len(sample), mu=fit.mu, gamma=fit.gamma,
                               teams=fit.teams.reset_index().to_dict("records"),
                               seconds=perf_counter() - league_start, **fit.diagnostics)
            fits[league] = fit
            artifact["leagues"][int(league)] = details
        artifact["seconds"] = perf_counter() - start
        artifacts.append(artifact)
        games = batches.get(fit_at, validation.iloc[0:0])
        for league, group in games.groupby("league_id", sort=True):
            fit = fits.get(league)
            base = group[[*MATCH_KEY, *TARGET_CONTEXT, "cutoff_at_utc", "fit_at_utc"]].copy()
            reference, sample_size = "uncovered", 0
            events = {}
            if model == "frequency":
                if fit is not None:
                    reference, sample_size = "league", artifact["leagues"][league]["sample"]
                elif "global" in artifact:
                    fit = distribution
                    reference, sample_size = "global", len(history)
                if fit is not None:
                    events = empirical_events(fit)
                    base["mean_home"] = fit.index.get_level_values(0).to_numpy() @ fit.to_numpy()
                    base["mean_away"] = fit.index.get_level_values(1).to_numpy() @ fit.to_numpy()
            elif fit is not None:
                reference, sample_size = "league", artifact["leagues"][league]["sample"]
                home, away, _, _ = fit.intensities(group.home_id, group.away_id)
                base = base.assign(lambda_home=home, lambda_away=away, mean_home=home, mean_away=away)
                events = poisson_events(home, away)
            counts = history.loc[history.league_id.eq(league), ["home_id", "away_id"]].stack().value_counts()
            base["home_history"] = group.home_id.map(counts).fillna(0).astype(int)
            base["away_history"] = group.away_id.map(counts).fillna(0).astype(int)
            seasons = history.loc[history.league_id.eq(league), ["season_id", "home_id", "away_id"]]
            season_counts = pd.concat([
                seasons[["season_id", side]].rename(columns={side: "team_id"})
                for side in ("home_id", "away_id")
            ]).value_counts()
            for side in ("home", "away"):
                pairs = pd.MultiIndex.from_frame(group[["season_id", f"{side}_id"]])
                base[f"{side}_season_history"] = season_counts.reindex(pairs, fill_value=0).to_numpy()
            base["home_neutral"] = (model == "poisson") & base.home_history.eq(0) & (reference == "league")
            base["away_neutral"] = (model == "poisson") & base.away_history.eq(0) & (reference == "league")
            predictions.append(base.assign(reference=reference, sample_size=sample_size, **events))
    output = pd.concat(predictions, ignore_index=True).sort_values(["cutoff_at_utc", *MATCH_KEY])
    configuration = dict(model=model, frequency=frequency, kappa=kappa if model == "poisson" else None,
                         historical_result_delay_hours=delay_hours, dataset_version=dataset_version,
                         backfill_version=backfill_version, mode="reconstructed", horizon_hours=6)
    return (output.assign(**configuration).reset_index(drop=True),
            labels.loc[labels.block.eq("validation")].sort_values(MATCH_KEY).reset_index(drop=True),
            {"configuration": configuration, "fits": artifacts})


def _empirical_artifact(distribution, sample_size):
    return {"sample": sample_size, "scores": distribution.reset_index().to_dict("records")}
