import pandas as pd
from ml.datasets.splits import fit_cohort
from ml.goal_walkforward import scheduled_fits


INTERNAL_BOUNDARY = pd.Timestamp("2023-07-01T00:00:00Z")


def authorized(frame):
    if (not frame.block.isin(["train", "validation"]).all()
            or not frame["mode"].eq("reconstructed").fillna(False).all()
            or not (frame.kickoff_at_utc-frame.cutoff_at_utc).eq(pd.Timedelta(hours=6)).all()):
        raise ValueError("only reconstructed train/validation at T-6h is permitted")


def weekly_cohort(frame, cut, delay=48):
    return pd.concat([fit_cohort(frame, block=block, fit_at_utc=cut,
                                historical_result_delay_hours=delay, objective="goals")
                      for block in ("train", "validation")])


def schedule(frame):
    authorized(frame)
    validation = frame.loc[frame.block.eq("validation")].copy()
    validation["fit_at_utc"] = scheduled_fits(validation.cutoff_at_utc, "weekly")
    return validation


def internal_cohorts(frame, first_week, delay=48):
    authorized(frame)
    earlier = frame.loc[frame.kickoff_at_utc.lt(INTERNAL_BOUNDARY)]
    later = frame.loc[frame.kickoff_at_utc.ge(INTERNAL_BOUNDARY)]
    train = fit_cohort(earlier, block="train", fit_at_utc=INTERNAL_BOUNDARY,
                       historical_result_delay_hours=delay, objective="goals")
    valid = fit_cohort(later, block="train", fit_at_utc=first_week,
                       historical_result_delay_hours=delay, objective="goals")
    if train.empty or valid.empty or not valid.cutoff_at_utc.gt(INTERNAL_BOUNDARY).all():
        raise ValueError("invalid internal chronological split")
    return train, valid
