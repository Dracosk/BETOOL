import pandas as pd
from pipe.cleaning import SIDES, ZERO_IF_BOTH_MISSING


CHANCES = ("big_chances", "big_chances_scored", "big_chances_missed")
IMPUTABLE = (*ZERO_IF_BOTH_MISSING, "blocked_shots", *CHANCES, "errors_lead_to_a_goal")


def prepare_result_stats(results: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Mask retrospective or ambiguous zeros using only independent match evidence."""
    original_index = results.index
    # The exploded token index must identify one row, even with duplicate input labels.
    results = results.reset_index(drop=True)
    prepared = results.drop(columns="imputed_zero_stats").copy()
    tokens = results["imputed_zero_stats"].astype("string")
    unknown = tokens.isna()
    exploded = tokens.fillna("").str.split(",").explode()
    known = {"", *IMPUTABLE, *(f"{stat}_{side}" for stat in IMPUTABLE for side in SIDES)}
    unexpected = set(exploded) - known
    if unexpected:
        raise ValueError(f"unrecognized zero provenance tokens: {sorted(unexpected)}")
    locations = {
        token: exploded.index[exploded.eq(token)] for token in set(exploded) - {""}
    }

    def marked(stat, side):
        return (
            results.index.isin(locations.get(stat, ()))
            | results.index.isin(locations.get(f"{stat}_{side}", ()))
        )

    def observed(stat, side):
        return results[f"{stat}_{side}"].mask(unknown | marked(stat, side))

    stats_ok = results["stat_status"].eq("ok").fillna(False)
    blocked_ok = stats_ok.copy()
    for side in SIDES:
        accounted = observed("shots_on_target", side) + observed("shots_off_target", side)
        blocked_ok &= observed("total_shots", side).eq(accounted).fillna(False)

    chance_ok = {}
    for missing, reported in (
        ("big_chances_scored", "big_chances_missed"),
        ("big_chances_missed", "big_chances_scored"),
    ):
        supported = stats_ok.copy()
        for side in SIDES:
            supported &= observed("big_chances", side).eq(observed(reported, side)).fillna(False)
        chance_ok[missing] = supported

    masked, supported = {}, {}
    for stat in IMPUTABLE:
        for side, opponent in zip(SIDES, reversed(SIDES)):
            column = f"{stat}_{side}"
            marked_zero = marked(stat, side) & results[column].eq(0).fillna(False)
            proof = chance_ok.get(stat, False)
            if stat == "blocked_shots":
                proof = blocked_ok
            elif stat == "errors_lead_to_a_goal":
                proof = stats_ok & results[f"{opponent}_score"].eq(0).fillna(False)
            keep = marked_zero & proof
            hide = (marked_zero & ~keep) | (unknown & results[column].eq(0).fillna(False))
            prepared[column] = prepared[column].mask(hide)
            if hide.any():
                masked[column] = int(hide.sum())
            if keep.any():
                supported[column] = int(keep.sum())
    prepared.index = original_index
    return prepared, {"masked_by_column": masked, "supported_by_column": supported}
