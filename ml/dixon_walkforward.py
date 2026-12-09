import hashlib
import json
from time import perf_counter
import numpy as np
import pandas as pd
from ml.datasets.identity import MATCH_KEY, historical_result_delay
from ml.datasets.splits import fit_cohort
from ml.dixon_coles import EPSILON_TAU, dc_events, effective_rho, fit_dixon_coles
from ml.form import TARGET_CONTEXT
from ml.goal_baselines import PoissonFit
from ml.goal_walkforward import scheduled_fits
from ml.targets import goal_targets


def cohort_sha256(sample):
    """Hash sorted UTF-8 JSON pairs, with compact separators and no final newline."""
    pairs = sample[MATCH_KEY]
    if pairs.isna().any().any() or pairs.duplicated().any():
        raise ValueError("fit cohort requires unique non-null sporting identities")
    ordered = pairs.sort_values(MATCH_KEY).itertuples(index=False, name=None)
    payload = json.dumps([(source, int(match)) for source, match in ordered],
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def dixon_walk_forward(targets, results, predictions, reference, *, joint=False, epsilon_tau=EPSILON_TAU):
    """Reuse reference cohorts, warm starts and target context. Return predictions and fit metadata."""
    config = reference["configuration"]
    delay = config["historical_result_delay_hours"]
    historical_result_delay(delay)
    if (config["model"], config["frequency"], config["mode"], config["horizon_hours"]) != (
        "poisson", "weekly", "reconstructed", 6,
    ):
        raise ValueError("expected the reconstructed weekly Poisson protocol")
    if (not targets.block.isin(["train", "validation"]).all()
            or not targets["mode"].eq("reconstructed").fillna(False).all()
            or not targets.backfill_version.eq(config["backfill_version"]).fillna(False).all()
            or not results.backfill_version.eq(config["backfill_version"]).fillna(False).all()
            or not results.kind.eq("result").fillna(False).all()):
        raise ValueError("expected only train/validation results from the pinned reconstructed backfill")
    validation = targets.loc[targets.block.eq("validation")].set_index(MATCH_KEY)
    ids = predictions.set_index(MATCH_KEY)
    if (not ids.index.is_unique or not validation.index.is_unique
            or len(ids) != len(validation) or not ids.index.isin(validation.index).all()):
        raise ValueError("Poisson reference must cover the same validation targets")
    expected = validation.reindex(ids.index)
    if (not ids.cutoff_at_utc.eq(expected.cutoff_at_utc).all()
            or not ids.kickoff_at_utc.eq(expected.kickoff_at_utc).all()
            or not (ids.kickoff_at_utc - ids.cutoff_at_utc).eq(pd.Timedelta(hours=6)).all()
            or not (ids.fit_at_utc == scheduled_fits(ids.cutoff_at_utc, "weekly")).all()):
        raise ValueError("reference schedule differs from the weekly protocol")
    for field, value in config.items():
        if not predictions[field].eq(value).fillna(False).all():
            raise ValueError(f"reference predictions disagree with adjustment configuration: {field}")

    history_context = results.set_index(MATCH_KEY)
    if (not history_context.index.is_unique or len(results) != len(targets)
            or not targets.set_index(MATCH_KEY).index.isin(history_context.index).all()):
        raise ValueError("result keys must exactly match the development cohort")
    pd.testing.assert_frame_equal(
        ids[list(TARGET_CONTEXT)], history_context[list(TARGET_CONTEXT)].reindex(ids.index), check_dtype=False,
    )
    if not targets.set_index(MATCH_KEY).kickoff_at_utc.eq(
        history_context.kickoff_at_utc.reindex(targets.set_index(MATCH_KEY).index)
    ).all():
        raise ValueError("result and target kickoffs disagree")
    labels = goal_targets(results, targets)
    data = targets.merge(results[[*MATCH_KEY, "league_id", "home_id", "away_id"]], on=MATCH_KEY,
                         validate="one_to_one").merge(
        labels[[*MATCH_KEY, "goals_home", "goals_away"]], on=MATCH_KEY, validate="one_to_one",
    )
    fit_dates = pd.date_range(predictions.fit_at_utc.min(), predictions.fit_at_utc.max(), freq="W-MON")
    if [pd.Timestamp(fit["fit_at_utc"]) for fit in reference["fits"]] != list(fit_dates):
        raise ValueError("incompatible Poisson fit dates")
    output, artifacts = [], []
    batches = dict(iter(predictions.groupby("fit_at_utc", observed=True)))
    for fit_at, original in zip(fit_dates, reference["fits"]):
        start = perf_counter()
        history = pd.concat([
            fit_cohort(data, block=block, fit_at_utc=fit_at, historical_result_delay_hours=delay, objective="goals")
            for block in ("train", "validation")
        ])
        for block in ("train", "validation"):
            if int(history.block.eq(block).sum()) != original[f"{block}_matches"]:
                raise ValueError("reference adjustment used a different cohort")
        reference_leagues = {int(key): value for key, value in original["leagues"].items()}
        details, fits = {}, {}
        if set(history.league_id) != reference_leagues.keys():
            raise ValueError("reference league coverage differs")
        for league, sample in history.groupby("league_id", sort=True):
            league_start = perf_counter()
            source = reference_leagues[league]
            if len(sample) != source["sample"] or not source["converged"]:
                raise ValueError("incompatible league reference fit")
            baseline = PoissonFit(source["mu"], source["gamma"], pd.DataFrame(source["teams"]).set_index("team_id"),
                                  {"objective": source["objective"]})
            fingerprint = cohort_sha256(sample)
            try:
                fit = fit_dixon_coles(sample, baseline, config["kappa"], joint=joint, epsilon_tau=epsilon_tau)
            except (ValueError, RuntimeError) as exc:
                raise RuntimeError(f"Dixon–Coles fit {fit_at.isoformat()}, league {league}: {exc}") from exc
            fits[league] = fit
            details[int(league)] = dict(
                mu=fit.poisson.mu, gamma=fit.poisson.gamma, rho=fit.rho,
                teams=fit.poisson.teams.reset_index().to_dict("records"),
                cohort_sha256=fingerprint,
                seconds=perf_counter()-league_start, **fit.diagnostics,
            )
        artifacts.append({
            "fit_at_utc": fit_at.isoformat(), "train_matches": original["train_matches"],
            "validation_matches": original["validation_matches"],
            "seconds": perf_counter()-start, "leagues": details,
        })
        games = batches.get(fit_at, predictions.iloc[:0])
        for league, group in games.groupby("league_id", sort=True):
            group = group.copy()
            if league not in fits:
                if not group.reference.eq("uncovered").all():
                    raise ValueError("inconsistent uncovered Poisson reference")
                output.append(group.assign(rho_fallback_reason="no_league_history"))
                continue
            fit = fits[league]
            home, away, home_count, away_count = fit.poisson.intensities(group.home_id, group.away_id)
            if not (np.array_equal(home_count, group.home_history) and np.array_equal(away_count, group.away_history)):
                raise ValueError("reference history counts disagree")
            if not joint and not (
                np.array_equal(home, group.lambda_home) and np.array_equal(away, group.lambda_away)
            ):
                raise ValueError("DC1 intensities differ from the P2 reference")
            rho, fallback = effective_rho(home, away, fit.rho, epsilon_tau)
            events = dc_events(home, away, rho, epsilon_tau=epsilon_tau)
            output.append(group.assign(
                lambda_home=home, lambda_away=away, mean_home=home, mean_away=away,
                rho_adjusted=fit.rho, rho_effective=rho,
                rho_fallback_reason=pd.Series("tau_below_minimum", index=group.index).where(fallback),
                **events,
            ))
    configuration = {**config, "model": "dixon_coles_joint" if joint else "dixon_coles_sequential",
                     "epsilon_tau": epsilon_tau, "reference_model": f"P{2 if config['kappa'] == 5 else 3}"}
    rows = pd.concat(output, ignore_index=True).sort_values(["cutoff_at_utc", *MATCH_KEY]).reset_index(drop=True)
    return rows.assign(model=configuration["model"], epsilon_tau=epsilon_tau,
                       reference_model=configuration["reference_model"]), {
        "configuration": configuration, "fits": artifacts,
    }
