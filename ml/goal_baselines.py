"""Frequency and independent Poisson baselines for regulation-time scores."""

from dataclasses import dataclass
from numbers import Integral

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.sparse import csr_matrix
from scipy.special import gammaln
from scipy.stats import poisson, skellam

from ml.targets import DEFAULT_GOAL_LINES, DOUBLE_CHANCE, goal_line_column, normalize_goal_lines


RESULT_CLASSES = ("1", "x", "2")


def _events(result, btts, under, lines):
    lines = normalize_goal_lines(lines)
    events = {f"result_{key}": value for key, value in zip(RESULT_CLASSES, result)}
    events.update({f"double_chance_{key}": sum(events[f"result_{c}"] for c in classes)
                   for key, classes in DOUBLE_CHANCE.items()})
    events.update(btts_yes=btts, btts_no=1 - btts)
    for side in ("match", "home", "away"):
        for line in lines:
            probability = under(side, int(line))
            events[goal_line_column(side, "under", line)] = probability
            events[goal_line_column(side, "over", line)] = 1 - probability
    return events


def fit_frequencies(scores):
    """Sparse joint probability mass from eligible goals_home/goals_away rows."""
    goals = scores[["goals_home", "goals_away"]].to_numpy(dtype=float, na_value=np.nan)
    _validate_goals(goals)
    counts = scores.value_counts(["goals_home", "goals_away"], sort=False)
    return (counts / len(scores)).rename("probability")


def empirical_score_probability(distribution, home, away):
    return float(distribution.get((home, away), 0.0))


def empirical_events(distribution, lines=DEFAULT_GOAL_LINES):
    if distribution.empty:
        raise ValueError("empirical probabilities require historical coverage")
    home, away = (distribution.index.get_level_values(i).to_numpy() for i in (0, 1))
    p = distribution.to_numpy()
    values = {"match": home + away, "home": home, "away": away}
    return _events([p[mask].sum() for mask in (home > away, home == away, home < away)],
                   p[(home > 0) & (away > 0)].sum(),
                   lambda side, k: p[values[side] <= k].sum(), lines)


def _rates(home, away):
    home, away = [np.asarray(x, dtype=float) for x in (home, away)]
    if any(not np.isfinite(x).all() or (x <= 0).any() for x in (home, away)):
        raise ValueError("Poisson intensities must be finite and positive")
    return home, away


def poisson_events(home, away, lines=DEFAULT_GOAL_LINES):
    home, away = _rates(home, away)
    result = [skellam.sf(0, home, away), skellam.pmf(0, home, away), skellam.cdf(-1, home, away)]
    if not np.isfinite(result).all() or not np.allclose(sum(result), 1, atol=1e-10, rtol=0):
        raise ValueError("invalid Poisson 1X2 probabilities")
    means = {"home": home, "away": away, "match": home + away}
    return _events(result, np.expm1(-home) * np.expm1(-away),
                   lambda side, k: poisson.cdf(k, means[side]), lines)


def poisson_log_score(goals_home, goals_away, home, away):
    home, away = _rates(home, away)
    return poisson.logpmf(goals_home, home) + poisson.logpmf(goals_away, away)


def poisson_score_probability(goals_home, goals_away, home, away):
    return np.exp(poisson_log_score(goals_home, goals_away, home, away))


def score_matrix(home, away, tolerance=1e-10):
    """Return the adaptive score matrix and unallocated probability mass."""
    home, away = _rates(home, away)
    if home.ndim or away.ndim or not 0 < tolerance < 1:
        raise ValueError("expected scalar intensities and tolerance between 0 and 1")

    def marginal(rate):
        top = int(rate)
        # isf at half the tolerance can lose precision when 1 - q rounds to 1.
        bound = poisson.isf(max(tolerance / 4, np.finfo(float).eps), rate)
        top = max(top, int(bound))
        while poisson.sf(top, rate) > tolerance / 2:
            top += 1
        return poisson.pmf(np.arange(top + 1), rate), float(poisson.sf(top, rate))

    hp, ht = marginal(home)
    ap, at = marginal(away)
    return np.outer(hp, ap), ht + at - ht * at


@dataclass(frozen=True)
class PoissonFit:
    mu: float
    gamma: float
    teams: pd.DataFrame
    diagnostics: dict

    def intensities(self, home_ids, away_ids):
        home, away = (self.teams.reindex(ids).fillna(0) for ids in (home_ids, away_ids))
        home_rate = np.exp(self.mu + self.gamma + home.attack.to_numpy() + away.defense.to_numpy())
        away_rate = np.exp(self.mu + away.attack.to_numpy() + home.defense.to_numpy())
        return (*_rates(home_rate, away_rate),
                home.matches.to_numpy(dtype=int), away.matches.to_numpy(dtype=int))


def _validate_goals(goals):
    if not np.isfinite(goals).all() or (goals < 0).any() or (goals != np.floor(goals)).any():
        raise ValueError("scores must be finite nonnegative integers")


def fit_poisson(scores, kappa=5, *, maxiter=500):
    """Fit one competition by summed penalized log likelihood with analytic gradient."""
    if not np.isfinite(kappa) or kappa <= 0 or not isinstance(maxiter, Integral) or maxiter < 1:
        raise ValueError("positive finite regularization and iteration budget required")
    if scores.empty:
        raise ValueError("Poisson requires historical coverage")
    # Stable accumulation independent of input order.
    scores = scores.sort_values(["home_id", "away_id", "goals_home", "goals_away"])
    teams = pd.Index(np.union1d(scores.home_id, scores.away_id), name="team_id")
    home, away = (teams.get_indexer(scores[col]) for col in ("home_id", "away_id"))
    n, t = len(scores), len(teams)
    y = scores[["goals_home", "goals_away"]].to_numpy(dtype=float, na_value=np.nan).T.ravel()
    _validate_goals(y)
    if y[:n].sum() == 0 or y[n:].sum() == 0:
        raise ValueError("Poisson has no finite unpenalized optimum with zero goals on either side")
    rows = np.r_[np.arange(2*n), np.arange(n), np.arange(2*n), np.arange(2*n)]
    cols = np.r_[np.zeros(2*n, dtype=int), np.ones(n, dtype=int),
                 2 + np.r_[home, away], 2 + t + np.r_[away, home]]
    design = csr_matrix((np.ones(len(rows)), (rows, cols)), shape=(2*n, 2 + 2*t))
    constant = gammaln(y + 1).sum()

    def objective(theta):
        eta = design @ theta
        with np.errstate(over="ignore", invalid="ignore"):
            rate = np.exp(eta)
        if not np.isfinite(rate).all():
            raise ValueError("non-finite Poisson optimizer iterate")
        effects = theta[2:]
        value = (rate - y * eta).sum() + constant + kappa / 2 * (effects @ effects)
        gradient = design.T @ (rate - y)
        gradient[2:] += kappa * effects
        return value, gradient

    start = np.zeros(2 + 2*t)
    start[:2] = np.log(y[n:].mean()), np.log(y[:n].mean() / y[n:].mean())
    result = minimize(objective, start, jac=True, method="L-BFGS-B",
                      options={"maxiter": maxiter, "ftol": 1e-13, "gtol": 1e-7})
    gradient_max = float(np.max(np.abs(result.jac)))
    if (not result.success or not np.isfinite(result.x).all() or not np.isfinite(result.fun)
            or not np.isfinite(gradient_max) or gradient_max > 1e-2):
        raise RuntimeError(f"Poisson failed to converge: {result.message}, gradient={gradient_max:g}")
    attack, defense = np.split(result.x[2:], 2)
    # Shifting both effects to zero mean and compensating mu preserves intensities.
    # L2 minimizes along these two shifts at the centered solution.
    mu = result.x[0] + attack.mean() + defense.mean()
    effects = pd.DataFrame({"attack": attack - attack.mean(), "defense": defense - defense.mean(),
                            "matches": np.bincount(np.r_[home, away], minlength=t)}, index=teams)
    return PoissonFit(float(mu), float(result.x[1]), effects, {
        "converged": True, "iterations": int(result.nit), "objective": float(result.fun),
        "max_abs_gradient": gradient_max,
    })
