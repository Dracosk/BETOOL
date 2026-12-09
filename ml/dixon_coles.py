from dataclasses import dataclass
from time import perf_counter
import numpy as np
import pandas as pd
from scipy.optimize import brentq, minimize, nnls
from scipy.sparse import csr_matrix
from scipy.special import gammaln
from scipy.stats import poisson, skellam
from ml.goal_baselines import PoissonFit, _rates, _validate_goals, poisson_log_score, score_matrix
from ml.targets import DEFAULT_GOAL_LINES, DOUBLE_CHANCE, goal_line_column, normalize_goal_lines


EPSILON_TAU = 1e-8
OPTIMALITY_TOLERANCE = 1e-2
OBJECTIVE_TOLERANCE = 1e-7


def _margin(epsilon_tau):
    if not 0 < epsilon_tau < 1:
        raise ValueError("epsilon_tau must lie strictly between zero and one")
    return 1 - epsilon_tau


def rho_bounds(home, away, epsilon_tau=EPSILON_TAU):
    home, away = np.broadcast_arrays(*_rates(home, away))
    margin = _margin(epsilon_tau)
    return -margin / np.maximum(home, away), margin / np.maximum(home * away, 1)


def tau_factors(home, away, rho):
    home, away = np.broadcast_arrays(*_rates(home, away))
    rho = np.broadcast_to(rho, home.shape)
    if not np.isfinite(rho).all():
        raise ValueError("rho must be finite")
    return np.stack((1 - home * away * rho, 1 + home * rho, 1 + away * rho, 1 - rho), axis=0)


def _valid_factors(home, away, rho, epsilon_tau):
    _margin(epsilon_tau)
    factors = tau_factors(home, away, rho)
    if not np.isfinite(factors).all() or (factors < epsilon_tau).any():
        raise ValueError("rho violates the minimum tau across the four cells")
    return factors


def effective_rho(home, away, rho, epsilon_tau=EPSILON_TAU):
    """Return prediction-only fallback mask and rho, keeping the original rates."""
    _margin(epsilon_tau)
    factors = tau_factors(home, away, rho)
    invalid = (~np.isfinite(factors) | (factors < epsilon_tau)).any(axis=0)
    return np.where(invalid, 0., rho), invalid


def covariance(home, away, rho):
    home, away = _rates(home, away)
    rho = np.asarray(rho, dtype=float)
    with np.errstate(divide="ignore"):
        log_magnitude = np.log(np.abs(rho)) + np.log(home) + np.log(away) - home - away
    return -np.sign(rho) * np.exp(log_magnitude)


def _corrected_cells(home, away, tau):
    log_base = -home-away
    log_home, log_away = np.log(home), np.log(away)
    log_mass = np.stack((log_base, log_base+log_away, log_base+log_home, log_base+log_home+log_away))
    return np.exp(log_mass + np.log(tau))


def _complements(first, second):
    """Keep the directly calculated smaller event and complement it for the larger."""
    small = first <= second
    return np.where(small, first, 1-second), np.where(small, 1-first, second)


def _score_remainder(base, removed, home, away, *, draw=False):
    """Mass for H >= 2 in a win or draw, using a relative tail bound if subtraction is ill-conditioned."""
    remainder = np.asarray(base - removed).copy()
    for index in zip(*np.nonzero(np.atleast_1d(~np.isfinite(base) | (remainder <= removed / 4)))):
        index = index if remainder.ndim else ()
        h, a = float(home[index]), float(away[index])
        k = 2
        accumulated = -np.inf
        while True:
            term = poisson.logpmf(k, h) + (poisson.logpmf(k, a) if draw else poisson.logcdf(k-1, a))
            accumulated = np.logaddexp(accumulated, term)
            # Bounds on all subsequent term ratios, decreasing with k.
            ratio = (h / (k+1)) * (a / (k+1) if draw else 1 + a/k)
            if ratio < 1 and (ratio == 0 or not np.isfinite(accumulated) or
                              term + np.log(ratio) - np.log1p(-ratio) <= accumulated + np.log(2e-15)):
                break
            k += 1
        remainder[index] = np.exp(accumulated)
    return remainder


def dc_events(home, away, rho, lines=DEFAULT_GOAL_LINES, *, epsilon_tau=EPSILON_TAU):
    home, away = np.broadcast_arrays(*_rates(home, away))
    tau = _valid_factors(home, away, rho, epsilon_tau)
    h0, a0 = np.exp(-home), np.exp(-away)
    h1, a1 = poisson.pmf(1, home), poisson.pmf(1, away)
    p00, p01, p10, p11 = h0*a0, h0*a1, h1*a0, h1*a1
    c00, c01, c10, c11 = _corrected_cells(home, away, tau)
    win = c10 + _score_remainder(skellam.cdf(-1, away, home), p10, home, away)
    loss = c01 + _score_remainder(skellam.cdf(-1, home, away), p01, away, home)
    draw = c00 + c11 + _score_remainder(skellam.pmf(0, home, away), p00+p11, home, away, draw=True)
    raw = {"1": win, "x": draw, "2": loss}
    events = {}
    for outcome, probability in raw.items():
        opposite = sum(p for name, p in raw.items() if name != outcome)
        events[f"result_{outcome}"], complement = _complements(probability, opposite)
        for label, outcomes in DOUBLE_CHANCE.items():
            if outcome not in outcomes:
                events[f"double_chance_{label}"] = complement
    h2, a2 = poisson.sf(1, home), poisson.sf(1, away)
    btts = c11 + h1*a2 + h2*(-np.expm1(-away))
    events["btts_yes"], events["btts_no"] = _complements(btts, c00+c10+c01+h2*a0+h0*a2)
    total = home + away
    over_1_5 = poisson.sf(2, total) + poisson.pmf(2, home)*a0 + c11 + h0*poisson.pmf(2, away)
    for line in normalize_goal_lines(lines):
        k = int(line)
        for side, mean in (("match", total), ("home", home), ("away", away)):
            under, over = poisson.cdf(k, mean), poisson.sf(k, mean)
            if side == "match" and k == 0:
                under, over = c00, c10+c01+over_1_5
            elif side == "match" and k == 1:
                under, over = c00+c10+c01, over_1_5
            under, over = _complements(under, over)
            events[goal_line_column(side, "under", line)] = under
            events[goal_line_column(side, "over", line)] = over
    return events


def _low_cell(goals_home, goals_away):
    return np.select(
        [(goals_home == 0) & (goals_away == 0), (goals_home == 0) & (goals_away == 1),
         (goals_home == 1) & (goals_away == 0), (goals_home == 1) & (goals_away == 1)],
        [0, 1, 2, 3], default=4,
    )


def dc_log_score(goals_home, goals_away, home, away, rho, *, epsilon_tau=EPSILON_TAU):
    home, away, goals_home, goals_away, rho = np.broadcast_arrays(home, away, goals_home, goals_away, rho)
    factors = _valid_factors(home, away, rho, epsilon_tau)
    factors = np.concatenate((factors, np.ones_like(factors[:1])), axis=0)
    cell = _low_cell(goals_home, goals_away)
    exact = np.take_along_axis(factors, cell[None, ...], axis=0)[0]
    return poisson_log_score(goals_home, goals_away, home, away) + np.log(exact)


def dc_score_probability(goals_home, goals_away, home, away, rho, *, epsilon_tau=EPSILON_TAU):
    return np.exp(dc_log_score(goals_home, goals_away, home, away, rho, epsilon_tau=epsilon_tau))


def dc_score_matrix(home, away, rho, tolerance=1e-10, *, epsilon_tau=EPSILON_TAU):
    factors = _valid_factors(home, away, rho, epsilon_tau)
    matrix, tail = score_matrix(home, away, tolerance)
    if min(matrix.shape) < 2:
        hp, ap = (np.arange(max(n, 2)) for n in matrix.shape)
        matrix = np.outer(poisson.pmf(hp, home), poisson.pmf(ap, away))
        ht, at = poisson.sf(hp[-1], home), poisson.sf(ap[-1], away)
        tail = ht + at - ht * at
    if rho != 0:
        matrix[:2, :2] = _corrected_cells(home, away, factors).reshape(2, 2)
    return matrix, tail


@dataclass(frozen=True)
class DixonColesFit:
    poisson: PoissonFit
    rho: float
    diagnostics: dict


class _Likelihood:
    """Joint loss in the coordinates beta and a fraction of the current rho interval."""

    def __init__(self, scores, baseline, kappa, epsilon_tau):
        scores = scores.sort_values(["home_id", "away_id", "goals_home", "goals_away"])
        self.baseline = baseline
        self.kappa = kappa
        self.epsilon_tau = epsilon_tau
        # A roundoff allowance keeps the internal boundary inside the requested one.
        self.margin = _margin(epsilon_tau + 64 * np.finfo(float).eps)
        self.n = n = len(scores)
        self.t = t = len(baseline.teams)
        home, away = (baseline.teams.index.get_indexer(scores[k]) for k in ("home_id", "away_id"))
        if n == 0 or (home < 0).any() or (away < 0).any():
            raise ValueError("the Poisson reference must cover every training team")
        self.y = y = scores[["goals_home", "goals_away"]].to_numpy(dtype=float, na_value=np.nan).T.ravel()
        _validate_goals(y)
        self.constant = gammaln(y + 1).sum()
        self.cell = _low_cell(y[:n], y[n:])
        row = np.r_[np.arange(2*n), np.arange(n), np.arange(2*n), np.arange(2*n)]
        col = np.r_[np.zeros(2*n, dtype=int), np.ones(n, dtype=int),
                    2 + np.r_[home, away], 2 + t + np.r_[away, home]]
        self.design = csr_matrix((np.ones(len(row)), (row, col)), shape=(2*n, 2 + 2*t))
        self.start = np.r_[baseline.mu, baseline.gamma, baseline.teams.attack, baseline.teams.defense]
        counts = np.bincount(np.r_[home, away], minlength=t)
        if not np.array_equal(counts, baseline.teams.matches):
            raise ValueError("the Poisson reference was fitted on a different team sample")

    def bounds(self, eta):
        sums = eta[:self.n] + eta[self.n:]
        lower_index = int(np.argmax(eta))
        upper_index = int(np.argmax(sums))
        lower = -self.margin * np.exp(-eta[lower_index])
        upper = self.margin * np.exp(-max(0., sums[upper_index]))
        return lower, upper, lower_index, upper_index if sums[upper_index] > 0 else None

    def components(self, eta):
        with np.errstate(over="raise", invalid="raise"):
            rates = np.exp(eta)
        home, away = rates[:self.n], rates[self.n:]
        _rates(home, away)
        coefficients = np.select(
            [self.cell == 0, self.cell == 1, self.cell == 2, self.cell == 3],
            [-home*away, home, away, -1.],
        )
        return rates, coefficients

    def loss(self, beta, eta, rates, coefficients, rho):
        effects = beta[2:]
        value = (rates - self.y*eta).sum() + self.constant + self.kappa / 2 * (effects @ effects)
        return float(value - np.log1p(rho * coefficients).sum())

    def evaluate(self, params):
        beta, fraction = params[:-1], params[-1]
        eta = self.design @ beta
        lower, upper, lower_index, upper_index = self.bounds(eta)
        rho = lower + fraction * (upper - lower)
        rates, coefficients = self.components(eta)
        tau = 1 + rho * coefficients
        if not np.isfinite(tau).all() or (tau < self.epsilon_tau).any():
            raise ValueError("invalid transformed Dixon–Coles iterate")

        correction = -rho * coefficients / tau
        drho = -(coefficients / tau).sum()
        eta_gradient = rates - self.y
        eta_gradient[:self.n] += correction * ((self.cell == 0) | (self.cell == 1))
        eta_gradient[self.n:] += correction * ((self.cell == 0) | (self.cell == 2))
        # Subgradient of the active extrema when one match supplies the bound.
        eta_gradient[lower_index] -= drho * (1 - fraction) * lower
        if upper_index is not None:
            eta_gradient[upper_index] -= drho * fraction * upper
            eta_gradient[upper_index + self.n] -= drho * fraction * upper
        gradient = self.design.T @ eta_gradient
        gradient[2:] += self.kappa * beta[2:]
        return self.loss(beta, eta, rates, coefficients, rho), np.r_[gradient, drho * (upper - lower)]

    def explicit_loss(self, params):
        beta, rho = params[:-1], params[-1]
        eta = self.design @ beta
        rates, coef = self.components(eta)
        tau = 1 + rho*coef
        # Continue -log below the feasible region for SLSQP's infeasible trial steps.
        # The continuation matches value and derivative at the join.
        join = self.epsilon_tau
        safe = np.maximum(tau, join)
        penalty = -np.log(safe) + np.maximum(join-tau, 0) / join
        correction = -rho*coef / safe
        gradient = rates - self.y
        gradient[:self.n] += correction * ((self.cell == 0) | (self.cell == 1))
        gradient[self.n:] += correction * ((self.cell == 0) | (self.cell == 2))
        gradient = self.design.T @ gradient
        gradient[2:] += self.kappa * beta[2:]
        value = ((rates - self.y*eta).sum() + self.constant + penalty.sum()
                 + self.kappa/2 * (beta[2:] @ beta[2:]))
        return value, np.r_[gradient, -(coef/safe).sum()]

    def explicit_constraints(self, params, *, jacobian=False):
        # One representative per distinct ordered team pair imposes exactly
        # the same constraints as repeating them for each of its matches.
        rows = self.constraint_rows
        dh, da = self.design[rows], self.design[rows+self.n]
        beta, rho = params[:-1], params[-1]
        home, away = np.exp(dh @ beta), np.exp(da @ beta)
        coef = np.r_[-home*away, home, away, -1.]
        if not jacobian:
            return 1 + rho*coef - (self.epsilon_tau + 1e-10)
        h, a = dh.toarray(), da.toarray()
        design = np.vstack((h+a, h, a, np.zeros(len(beta))))
        return np.column_stack((rho*coef[:, None]*design, coef))

    def recover_joint(self, maxiter):
        pair_columns = self.design[:self.n, 2:].nonzero()[1].reshape(self.n, 2)
        self.constraint_rows = np.unique(pair_columns, axis=0, return_index=True)[1]
        constraint = self.explicit_constraints
        result = minimize(self.explicit_loss, np.r_[self.start, 0.], jac=True, method="SLSQP",
                          constraints=[{"type": "ineq", "fun": constraint,
                                        "jac": lambda x: constraint(x, jacobian=True)}],
                          options={"maxiter": maxiter, "ftol": 1e-12})
        if not result.success or not np.isfinite(result.x).all():
            raise RuntimeError(f"SLSQP Dixon–Coles did not converge: {result.message}")
        slack = constraint(result.x)
        gradient = self.explicit_loss(result.x)[1]
        active = slack <= 1e-7
        multipliers = np.zeros_like(slack)
        if active.any():
            multipliers[active] = nnls(constraint(result.x, jacobian=True)[active].T, gradient)[0]
        stationarity = np.linalg.norm(gradient - constraint(result.x, jacobian=True).T @ multipliers, np.inf)
        complementarity = np.max(np.abs(multipliers*slack))
        if (not np.isfinite([stationarity, complementarity, slack.min()]).all()
                or slack.min() < -5e-11 or max(stationarity, complementarity) > 1e-5):
            raise RuntimeError("SLSQP Dixon–Coles failed the feasibility or KKT check")
        return result, float(stationarity), float(complementarity)


def fit_dixon_coles(scores, baseline, kappa=5, *, joint=False, epsilon_tau=EPSILON_TAU, maxiter=500):
    """Fit one competition on the eligible sample matching the Poisson baseline."""
    if not np.isfinite(kappa) or kappa <= 0 or maxiter < 1:
        raise ValueError("positive kappa and iteration budget required")
    likelihood = _Likelihood(scores, baseline, kappa, epsilon_tau)
    beta = likelihood.start
    eta = likelihood.design @ beta
    rates, coef = likelihood.components(eta)
    initial = likelihood.loss(beta, eta, rates, coef, 0.)
    likelihood_reference = baseline.diagnostics.get("objective")
    if likelihood_reference is not None and abs(initial - likelihood_reference) > OBJECTIVE_TOLERANCE:
        raise ValueError("rho=0 objective disagrees with the Poisson reference")
    lower, upper, *_ = likelihood.bounds(eta)
    iterations = 0
    gradient_max = None
    method = "sequential"
    recovery_reason = None
    primary_iterations = None
    primary_seconds = None
    recovery_seconds = None
    stationarity = complementarity = None
    if joint:
        method = "L-BFGS-B"
        start = np.r_[beta, -lower / (upper - lower)]
        started = perf_counter()
        try:
            result = minimize(likelihood.evaluate, start, jac=True, method="L-BFGS-B",
                              bounds=[(None, None)] * len(beta) + [(0., 1.)],
                              options={"maxiter": maxiter, "ftol": 1e-13, "gtol": 1e-7})
        except FloatingPointError as exc:
            raise RuntimeError("non-finite trial in joint Dixon–Coles fit") from exc
        primary_seconds = perf_counter() - started
        primary_iterations = int(result.nit)
        beta, fraction = result.x[:-1], float(result.x[-1])
        projected = result.jac.copy()
        if (fraction == 0 and projected[-1] > 0) or (fraction == 1 and projected[-1] < 0):
            projected[-1] = 0
        gradient_max = float(np.max(np.abs(projected)))
        if result.success and np.isfinite(gradient_max) and gradient_max <= OPTIMALITY_TOLERANCE:
            lower, upper, *_ = likelihood.bounds(likelihood.design @ beta)
            rho = lower + fraction * (upper - lower)
        else:
            message = f"joint Dixon–Coles did not converge: {result.message}, gradient={gradient_max:.5g}"
            if result.status not in (0, 2) or result.nit >= maxiter or not np.isfinite(gradient_max):
                raise RuntimeError(message)
            started = perf_counter()
            try:
                result, stationarity, complementarity = likelihood.recover_joint(maxiter)
            except (RuntimeError, FloatingPointError) as exc:
                raise RuntimeError(f"{message}; recovery failed: {exc}") from exc
            recovery_seconds = perf_counter() - started
            method, recovery_reason = "SLSQP", message
            beta, rho = result.x[:-1], result.x[-1]
        attack, defense = np.split(beta[2:], 2)
        mu = beta[0] + attack.mean() + defense.mean()
        effects = baseline.teams.assign(attack=attack-attack.mean(), defense=defense-defense.mean())
        poisson_fit = PoissonFit(float(mu), float(beta[1]), effects, {})
        beta = np.r_[mu, beta[1], effects.attack, effects.defense]
        iterations = int(result.nit)
    else:
        poisson_fit = baseline

        def derivative(rho):
            return (coef / (1 + rho * coef)).sum()

        if not np.any(coef):
            rho = 0.
        elif derivative(lower) <= 0:
            rho = lower
        elif derivative(upper) >= 0:
            rho = upper
        else:
            rho, root = brentq(derivative, lower, upper, xtol=1e-13, maxiter=maxiter, full_output=True)
            iterations = root.iterations
    eta = likelihood.design @ beta
    rates, coef = likelihood.components(eta)
    home, away = rates[:likelihood.n], rates[likelihood.n:]
    factors = _valid_factors(home, away, rho, epsilon_tau)
    final = likelihood.loss(beta, eta, rates, coef, rho)
    if not np.isfinite(final) or final > initial + OBJECTIVE_TOLERANCE:
        raise RuntimeError("Dixon–Coles objective is worse than the feasible Poisson initialization")
    limits = rho_bounds(home, away, epsilon_tau)
    lower, upper = float(limits[0].max()), float(limits[1].min())
    return DixonColesFit(poisson_fit, float(rho), {
        "converged": True, "iterations": int(iterations), "initial_objective": initial,
        "objective": final, "max_abs_projected_gradient": gradient_max,
        "lower_rho": lower, "upper_rho": upper, "min_tau": float(factors.min()),
        "distance_to_lower": float(rho - lower), "distance_to_upper": float(upper - rho),
        "sample": likelihood.n, "low_scores": int((likelihood.cell < 4).sum()),
        "method": method, "recovery_reason": recovery_reason, "primary_iterations": primary_iterations,
        "primary_seconds": primary_seconds, "recovery_seconds": recovery_seconds,
        "kkt_stationarity": stationarity, "kkt_complementarity": complementarity,
    })
