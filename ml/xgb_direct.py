import numpy as np
import pandas as pd
import xgboost as xgb
from ml.datasets.identity import MATCH_KEY
from ml.elo import EloConfig, replay_elo
from ml.form import DEFAULT_LEAGUES, build_form, form_columns
from ml.targets import goal_targets


LEAGUES = DEFAULT_LEAGUES
OWN = form_columns()["team"]
FEATURES = tuple(f"{side}_{name.removeprefix('team_')}" for side in ("home", "away") for name in OWN) + (
    "elo_difference", *(f"league_{league}" for league in LEAGUES),
)
LABELS = {"1x2": "result_1x2", "btts": "btts_yes", "over25": "goals_total_over_2_5"}
CLASSES = {"1": 0, "x": 1, "2": 2}
DEPTHS = {"X1": 2, "X2": 3, "X3": 4}
MAX_ROUNDS = 600
PATIENCE = 40
CONTEXT = ["season_id", "block", "kickoff_at_utc", "cutoff_at_utc", "mode", "dataset_version",
           "backfill_version", "historical_result_delay_hours"]


def match_features(form, elo):
    def perspectives(frame):
        if (frame[MATCH_KEY].isna().any().any() or not frame.is_home.isin([True, False]).all()
                or frame.duplicated([*MATCH_KEY, "is_home"]).any()):
            raise ValueError("duplicate or invalid perspectives")
        indexed = frame.set_index(MATCH_KEY).sort_index()
        home, away = (indexed.loc[indexed.is_home.eq(side)] for side in (True, False))
        if not home.index.equals(away.index):
            raise ValueError("both perspectives are required")
        for field in CONTEXT:
            if not home[field].eq(away[field]).all():
                raise ValueError(f"inconsistent perspectives: {field}")
        if not (home.team_id.eq(away.rival_id) & away.team_id.eq(home.rival_id)
                & home.team_id.ne(away.team_id)).all():
            raise ValueError("inconsistent team identities")
        return home, away

    home, away = perspectives(form)
    eh, ea = perspectives(elo)
    for own, ratings in ((home, eh), (away, ea)):
        if not own.index.equals(ratings.index) or any(
            not own[field].eq(ratings[field]).all() for field in [*CONTEXT, "team_id", "rival_id"]
        ) or not own.league.eq(ratings.league_id).all():
            raise ValueError("Elo and form are from different matches or cuts")
    if not home.league.isin(LEAGUES).all() or not home.league.eq(away.league).all():
        raise ValueError("unknown or inconsistent competition")
    sides = [rows[list(OWN)].rename(columns=lambda c: f"{side}_{c.removeprefix('team_')}")
             for side, rows in (("home", home), ("away", away))]
    context = home[CONTEXT].assign(league_id=home.league.astype(int), home_id=home.team_id, away_id=away.team_id)
    features = pd.concat([*sides, pd.DataFrame({
        "elo_difference": eh.elo_team-ea.elo_team,
        **{f"league_{league}": home.league.eq(league) for league in LEAGUES},
    })], axis=1)
    return context.join(features[list(FEATURES)].astype("float32")).reset_index()


def prepare(targets, results, *, dataset_version, backfill_version, delay=48):
    versions = dict(dataset_version=dataset_version, backfill_version=backfill_version)
    if (not targets.block.isin(["train", "validation"]).all()
            or not targets["mode"].eq("reconstructed").fillna(False).all()
            or not targets.backfill_version.eq(backfill_version).fillna(False).all()
            or not results.backfill_version.eq(backfill_version).fillna(False).all()):
        raise ValueError("only pinned reconstructed development is permitted")
    if (targets.duplicated(MATCH_KEY).any() or results.duplicated(MATCH_KEY).any()
            or not targets.set_index(MATCH_KEY).index.sort_values().equals(
                results.set_index(MATCH_KEY).index.sort_values())):
        raise ValueError("target and result keys must match exactly")
    form = build_form(targets, results, **versions, historical_result_delay_hours=delay)
    elo, _ = replay_elo(targets, results, **versions, historical_result_delay_hours=delay,
                        config=EloConfig(variant="goal_margin", k_factor=14, home_advantage=80,
                                         season_retention=.8, rating_scale=400, initial_rating=1500))
    labels = goal_targets(results, targets)
    labels = labels[[*MATCH_KEY, "block", *LABELS.values()]].copy()
    features = match_features(form, elo)
    return (features.merge(targets[[*MATCH_KEY, "eligible_goals"]], on=MATCH_KEY, validate="one_to_one"),
            labels)


def model_input(frame):
    if tuple(frame.columns) != FEATURES:
        raise ValueError("expected the exact ordered predictor allowlist")
    values = frame.to_numpy(dtype=np.float32, na_value=np.nan)
    if np.isinf(values).any():
        raise ValueError("infinite predictor")
    return values


def encode(frame, objective):
    actual = frame[LABELS[objective]]
    encoded = actual.map(CLASSES) if objective == "1x2" else actual
    if not encoded.isin([0, 1, 2] if objective == "1x2" else [0, 1]).all():
        raise ValueError("missing or invalid label")
    return encoded.to_numpy(dtype=np.int8)


def parameters(config, objective, threads=4):
    multi = objective == "1x2"
    return dict(booster="gbtree", tree_method="hist", device="cpu", nthread=threads, seed=42,
                max_depth=DEPTHS[config], learning_rate=.05, min_child_weight=5, gamma=0,
                reg_lambda=5, reg_alpha=0, subsample=.8, colsample_bytree=.8, max_bin=256,
                objective="multi:softprob" if multi else "binary:logistic",
                eval_metric="mlogloss" if multi else "logloss", **({"num_class": 3} if multi else {}))


def fit(train, objective, params, *, rounds=MAX_ROUNDS, validation=None):
    matrix = xgb.QuantileDMatrix(model_input(train[list(FEATURES)]), label=encode(train, objective),
                                 feature_names=list(FEATURES), missing=np.nan, nthread=params["nthread"])
    watch = [(matrix, "train")]
    if validation is not None:
        valid = xgb.QuantileDMatrix(model_input(validation[list(FEATURES)]), label=encode(validation, objective),
                                   ref=matrix, feature_names=list(FEATURES), missing=np.nan,
                                   nthread=params["nthread"])
        watch.append((valid, "validation"))
    curve = {}
    booster = xgb.train(params, matrix, num_boost_round=rounds, evals=watch, evals_result=curve,
                        verbose_eval=False, early_stopping_rounds=PATIENCE if validation is not None else None)
    chosen = booster.best_iteration+1 if validation is not None else rounds
    return booster, chosen, curve


def predict(booster, frame, objective, rounds):
    if frame.empty:
        cols = {"1x2": ("result_1","result_x","result_2","double_chance_1X","double_chance_2X","double_chance_12"),
                "btts": ("btts_yes","btts_no"),
                "over25": ("goals_total_over_2_5","goals_total_under_2_5")}
        return {col: np.empty(0) for col in cols[objective]}
    matrix = xgb.DMatrix(model_input(frame[list(FEATURES)]), feature_names=list(FEATURES), missing=np.nan,
                         nthread=int(booster.attr("threads") or 4))
    p = booster.predict(matrix, iteration_range=(0, rounds)).astype("float64")
    if not np.isfinite(p).all() or (p < 0).any() or (p > 1).any():
        raise ValueError("invalid probability")
    if objective == "1x2":
        if p.shape != (len(frame), 3) or not np.allclose(p.sum(axis=1), 1, atol=2e-7, rtol=0):
            raise ValueError("invalid 1X2 class order or mass")
        h, d, a = p.T
        return dict(result_1=h, result_x=d, result_2=a, double_chance_1X=h+d,
                    double_chance_2X=d+a, double_chance_12=h+a)
    if p.shape != (len(frame),):
        raise ValueError("invalid binary output")
    yes, no = ("btts_yes", "btts_no") if objective == "btts" else ("goals_total_over_2_5", "goals_total_under_2_5")
    return {yes: p, no: 1-p}
