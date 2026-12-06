"""Reconstructed, pre-match Elo from canonical SofaScore results."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from itertools import groupby
from math import exp, isfinite, log
from numbers import Integral, Real
from statistics import mean

import pandas as pd

from ml.datasets.identity import (
    DEFAULT_HISTORICAL_RESULT_DELAY_HOURS, MATCH_KEY, _timestamps, _utc,
    historical_result_delay,
)
from ml.form import DEFAULT_LEAGUES, TARGET_CONTEXT


PREMIER, CHAMPIONSHIP = 17, 18
ELO_PREDICTORS = ("elo_difference", "elo_expected_score")


@dataclass(frozen=True)
class EloConfig:
    variant: str = "traditional"
    initial_rating: float = 1500
    rating_scale: float = 400
    k_factor: float = 14
    home_advantage: float = 80
    season_retention: float = 0.8

    def __post_init__(self):
        if (
            self.variant not in {"traditional", "goal_margin"}
            or not all(isinstance(x, Real) and not isinstance(x, bool) and isfinite(x)
                       for k, x in asdict(self).items() if k != "variant")
            or self.rating_scale <= 0 or self.k_factor <= 0
            or not 0 <= self.season_retention <= 1
        ):
            raise ValueError("invalid Elo configuration")


@dataclass(frozen=True)
class SeasonChange:
    """Dated evidence for a complete group of departures from one league.

    Supply promoted only for Championship. An empty tuple declares a known
    empty group. None denotes an unknown group.
    """
    league_id: int
    previous_season_id: int
    season_id: int
    known_at_utc: object
    evidence: str
    relegated: tuple | None = None
    promoted: tuple | None = None


def expected_home(home_rating, away_rating, config):
    exponent = log(10) * (away_rating - home_rating - config.home_advantage) / config.rating_scale
    factor = exp(-abs(exponent))
    return factor / (1 + factor) if exponent > 0 else 1 / (1 + factor)


def _score(home, away):
    return 1.0 if home > away else 0.0 if home < away else 0.5


def _delta(home, away, home_goals, away_goals, config):
    weight = (1 + abs(home_goals - away_goals)) / 2 if config.variant == "goal_margin" else 1
    return config.k_factor * weight * (_score(home_goals, away_goals) - expected_home(home, away, config))


@dataclass(frozen=True)
class _Rating:
    value: float
    matches: int
    last_kickoff: object
    season_matches: int
    policy: str
    reason: str | None = None
    evidence: str | None = None


@dataclass
class _UnpairedTransfer:
    teams: tuple
    evidence: str
    known_at: pd.Timestamp
    observed_seasons: frozenset
    destination_season: int | None = None

    def applies_to(self, season):
        if self.destination_season is not None:
            return season == self.destination_season
        return season not in self.observed_seasons


class _Replay:
    def __init__(self, config):
        self.config = config
        self.seasons = defaultdict(dict)
        self.references = {}
        self.transfers = {}
        self.transfer_failures = {}
        self.unpaired = {}
        self.english = {}
        self.priors = {}

    def register(self, change, known_at):
        league, season = change.league_id, change.season_id
        key = league, season
        if self.seasons.get(league, {}).get(season):
            raise ValueError("season evidence must precede the first eligible result of that season")
        previous = self.seasons.get(league, {}).get(change.previous_season_id, {})
        self.priors[key] = change.previous_season_id
        self.references[key] = (self.group_mean(previous, change.relegated), change.evidence)
        if league in (PREMIER, CHAMPIONSHIP):
            # Pair only an explicitly shared, dated boundary for the English scales.
            entries = self.english.setdefault(known_at, {})
            if league in entries:
                raise ValueError("multiple English transitions for one league at the same boundary")
            entries[league] = change, previous.copy()
            if len(entries) == 2:
                unpaired = self.unpaired.get(league)
                if unpaired is not None and unpaired.known_at == known_at:
                    del self.unpaired[league]
                self.register_transfer(entries)
            else:
                destination, teams = (
                    (PREMIER, change.promoted) if league == CHAMPIONSHIP
                    else (CHAMPIONSHIP, change.relegated)
                )
                if teams:
                    self.unpaired[destination] = _UnpairedTransfer(
                        teams, change.evidence, known_at, frozenset(self.seasons.get(destination, {})),
                    )

    @staticmethod
    def group_mean(previous, group):
        if group and all(team in previous for team in group):
            return mean(previous[team].value for team in group)
        return None

    def register_transfer(self, entries):
        pl, pl_ratings = entries[PREMIER]
        ch, ch_ratings = entries[CHAMPIONSHIP]
        promoted = self.group_mean(ch_ratings, ch.promoted)
        relegated = self.group_mean(pl_ratings, pl.relegated)
        evidence = f"{pl.evidence} | {ch.evidence}"
        for destination, teams, ratings, policy in (
            (pl, ch.promoted, ch_ratings, "promoted"), (ch, pl.relegated, pl_ratings, "relegated"),
        ):
            key = destination.league_id, destination.season_id
            for team in teams or ():
                if promoted is None or relegated is None:
                    self.transfer_failures[*key, team] = evidence
                    continue
                correction = promoted - relegated
                old = ratings[team]
                value = old.value + (correction if policy == "relegated" else -correction)
                self.transfers[*key, team] = _Rating(value, old.matches, old.last_kickoff,
                                                      0, policy, evidence=evidence)

    def prior(self, league, season):
        key = league, season
        if key in self.priors:
            return self.priors[key]
        seasons = self.seasons.get(league, {})
        return next(reversed(seasons), None)

    def rating(self, league, season, team):
        seasons = self.seasons.get(league, {})
        current = seasons.get(season, {})
        if team in current:
            return current[team]
        key = league, season, team
        if key in self.transfers:
            return self.transfers[key]
        initial = self.config.initial_rating
        if key in self.transfer_failures:
            return _Rating(initial, 0, None, 0, "neutral",
                           "incomplete_transfer_ratings", self.transfer_failures[key])
        unpaired = self.unpaired.get(league)
        if unpaired is not None and unpaired.applies_to(season) and team in unpaired.teams:
            return _Rating(initial, 0, None, 0, "neutral",
                           "missing_counterpart_season_change", unpaired.evidence)
        prior = self.prior(league, season)
        previous = seasons.get(prior, {})
        if team in previous:
            old = previous[team]
            center = mean(r.value for r in previous.values())
            value = center + self.config.season_retention * (old.value - center)
            return _Rating(value, old.matches, old.last_kickoff, 0, "retained")
        # A returning club's last observation is always in the destination scale.
        old = next((ratings[team] for s, ratings in reversed(seasons.items())
                    if s != season and team in ratings), None)
        if old is not None:
            return _Rating(old.value, old.matches, old.last_kickoff, 0, "returned")
        reference, evidence = self.references.get((league, season), (None, None))
        if prior is None:
            return _Rating(initial, 0, None, 0, "initial")
        if reference is not None:
            return _Rating(reference, 0, None, 0, "relegated_mean", evidence=evidence)
        return _Rating(initial, 0, None, 0, "neutral", "no_complete_departure_reference", evidence)

    def update(self, games):
        changes = {}
        updates = []
        for row in games:
            league, season = row.league_id, row.season_id
            unpaired = self.unpaired.get(league)
            if unpaired is not None and unpaired.applies_to(season):
                unpaired.destination_season = season
            if (league, season) not in self.priors:
                self.priors[league, season] = self.prior(league, season)
            home = self.rating(league, season, row.home_id)
            away = self.rating(league, season, row.away_id)
            delta = _delta(home.value, away.value, row.home_score, row.away_score, self.config)
            updates.append((row.source, row.match_id, delta))
            for team, prior, change in ((row.home_id, home, delta), (row.away_id, away, -delta)):
                key = league, season, team
                start, accumulated, count = changes.get(key, (prior, 0.0, 0))
                changes[key] = start, accumulated + change, count + 1
        for (league, season, team), (start, delta, count) in changes.items():
            self.seasons[league].setdefault(season, {})[team] = _Rating(
                start.value + delta, start.matches + count, games[0].kickoff_at_utc,
                start.season_matches + count, start.policy, start.reason, start.evidence,
            )
        return updates


def _matches(frame):
    rows = frame.copy()
    if (rows[[*MATCH_KEY, *TARGET_CONTEXT]].isna().any().any()
            or not rows["source"].eq("sofascore").all()
            or not rows["league_id"].isin(DEFAULT_LEAGUES).all()
            or rows["home_id"].eq(rows["away_id"]).any()):
        raise ValueError("Elo requires valid SofaScore matches in the eight supported leagues")
    for column in ("match_id", "season_id", "home_id", "away_id"):
        if not rows[column].map(lambda x: isinstance(x, Integral) and not isinstance(x, bool) and x > 0).all():
            raise ValueError(f"invalid Elo identity: {column}")
    rows["kickoff_at_utc"] = _timestamps(rows["kickoff_at_utc"], "kickoff_at_utc")
    return rows


def _season_events(changes):
    events = {}
    for change in changes:
        key = change.league_id, change.season_id
        if (key in events or change.league_id not in DEFAULT_LEAGUES
                or change.season_id == change.previous_season_id
                or not change.evidence.strip()
                or (change.promoted is not None and change.league_id != CHAMPIONSHIP)):
            raise ValueError("invalid or duplicate season evidence")
        for group in (change.promoted, change.relegated):
            if group is not None and (len(set(group)) != len(group) or any(
                not isinstance(team, Integral) or isinstance(team, bool) or team <= 0 for team in group
            )):
                raise ValueError("invalid season movement team identities")
        if set(change.promoted or ()) & set(change.relegated or ()):
            raise ValueError("a team cannot be promoted and relegated at the same boundary")
        events[key] = _utc(change.known_at_utc, "known_at_utc"), change
    return sorted(events.values(), key=lambda event: (event[0], event[1].league_id))


def replay_elo(
    targets, results, *, dataset_version, backfill_version, config=EloConfig(),
    historical_result_delay_hours=DEFAULT_HISTORICAL_RESULT_DELAY_HOURS, season_changes=(),
):
    """Return team-match features and a separate result-update audit table.

    Input follows F1: reconstructed targets with explicit cuts, and one
    canonical finished result per match in the pinned backfill. Evidence for
    an English transfer must certify both groups at the same UTC boundary.
    """
    if not all(isinstance(x, str) and x.strip() for x in (dataset_version, backfill_version)):
        raise ValueError("Elo requires dataset and backfill versions")
    if "mode" not in targets or not targets["mode"].eq("reconstructed").fillna(False).all():
        raise ValueError("Elo requires reconstructed targets")
    delay = historical_result_delay(historical_result_delay_hours)
    targets = _matches(targets)
    history = _matches(results)
    if (targets.duplicated(MATCH_KEY).any() or history.duplicated(MATCH_KEY).any()
            or not history["kind"].eq("result").fillna(False).all()
            or not history["backfill_version"].eq(backfill_version).fillna(False).all()):
        raise ValueError("Elo requires unique targets and canonical results in the pinned backfill")
    for column in ("home_score", "away_score"):
        if not history[column].map(
            lambda x: isinstance(x, Real) and not isinstance(x, bool) and isfinite(x) and int(x) == x >= 0
        ).all():
            raise ValueError("Elo requires nonnegative integer scores")
        history[column] = history[column].astype("int64")
    targets["cutoff_at_utc"] = _timestamps(targets["cutoff_at_utc"], "cutoff_at_utc")
    if targets["cutoff_at_utc"].ge(targets["kickoff_at_utc"]).any():
        raise ValueError("Elo requires a pre-match cutoff")
    context = list(TARGET_CONTEXT)
    overlap = targets[MATCH_KEY + context].merge(history[MATCH_KEY + context], on=MATCH_KEY)
    if any(overlap[f"{field}_x"].ne(overlap[f"{field}_y"]).any() for field in context):
        raise ValueError("target context conflicts with its canonical result")

    state = _Replay(config)
    ordered = history.sort_values(["kickoff_at_utc", "match_id"]).itertuples(index=False)
    batches = [(kickoff + delay, 0, list(group))
               for kickoff, group in groupby(ordered, key=lambda row: row.kickoff_at_utc)]
    evidence = [(at, 1, change) for at, change in _season_events(season_changes)]
    events = iter(sorted(batches + evidence, key=lambda event: event[:2]))
    event = next(events, None)
    output, updates = [], []
    for target in targets.sort_values(["cutoff_at_utc", "match_id"]).itertuples(index=False):
        cut = target.cutoff_at_utc
        while event is not None and event[0] < cut:
            at, kind, payload = event
            if kind == 0:
                updates.extend(state.update(payload))
            else:
                state.register(payload, at)
            event = next(events, None)
        home = state.rating(target.league_id, target.season_id, target.home_id)
        away = state.rating(target.league_id, target.season_id, target.away_id)
        expected = expected_home(home.value, away.value, config)
        for team, rival, own, other, is_home in (
            (target.home_id, target.away_id, home, away, True),
            (target.away_id, target.home_id, away, home, False),
        ):
            age = (cut - own.last_kickoff).total_seconds() / 3600 if own.last_kickoff is not None else None
            output.append((
                target.source, target.match_id, team, rival, is_home, target.league_id,
                target.season_id, getattr(target, "block", None), target.kickoff_at_utc, cut,
                own.value, other.value, own.value - other.value, expected if is_home else 1 - expected,
                own.matches, age, own.season_matches, own.matches == 0,
                own.policy, own.reason, own.evidence,
            ))
    features = pd.DataFrame(output, columns=[
        *MATCH_KEY, "team_id", "rival_id", "is_home", "league_id", "season_id", "block",
        "kickoff_at_utc", "cutoff_at_utc", "elo_team", "elo_rival", *ELO_PREDICTORS,
        "elo_matches", "elo_age_hours", "elo_season_matches", "elo_no_history",
        "elo_policy", "elo_fallback_reason", "elo_transition_evidence",
    ]).astype({"elo_policy": "string", "elo_fallback_reason": "string",
               "elo_transition_evidence": "string"})
    metadata = dict(mode="reconstructed", dataset_version=dataset_version,
                    backfill_version=backfill_version,
                    historical_result_delay_hours=historical_result_delay_hours)
    return features.assign(**metadata, **{f"elo_{k}": v for k, v in asdict(config).items()}), pd.DataFrame(
        updates, columns=[*MATCH_KEY, "elo_home_delta"],
    )
