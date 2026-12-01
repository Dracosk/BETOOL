import hashlib
import json
from pathlib import Path
from time import perf_counter
import pandas as pd
import pyarrow.parquet as pq
from ml.datasets.identity import MATCH_KEY
from ml.datasets.splits import BLOCKS
from ml.form import DEFAULT_WINDOWS, METRICS, SCORE_PAIRS, TARGET_CONTEXT, build_form, form_columns


ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "data/ml/datasets/48e0b104b9a5e85245f9830c108c100506e808768f658dfe8ca096a1b95d1b12"


def _observations(group):
    coverage = {}
    for role in ("team", "rival"):
        for window in DEFAULT_WINDOWS:
            prefix = f"{role}_last_{window}"
            for metric in METRICS:
                counts = group[f"{prefix}_{metric}_valid"]
                coverage[f"{prefix}_{metric}"] = {
                    "rows_with_values": int(counts.gt(0).sum()),
                    "rows_with_full_window": int(counts.eq(window).sum()),
                    "valid_observations": int(counts.sum()),
                    "eligible_window_matches": int(group[f"{prefix}_matches"].sum()),
                }
    return coverage


def inspect_dataset(dataset=DATASET):
    manifest = json.loads((dataset / "manifest.json").read_bytes())
    development = list(BLOCKS[:-1])
    for filename in ("results.parquet", "targets.parquet"):
        with (dataset / filename).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != manifest["artifacts"][filename]["sha256"]:
            raise ValueError(f"SHA-256 mismatch: {filename}")
    target_rows = pd.read_parquet(
        dataset / "targets.parquet", columns=[*MATCH_KEY, "cutoff_at_utc", "block"],
        filters=[("block", "in", development)],
    )
    score_fields = [field for _, home, away in SCORE_PAIRS for field in (home, away)]
    history = pd.read_parquet(
        dataset / "results.parquet",
        columns=[*MATCH_KEY, *TARGET_CONTEXT, "season_name", *score_fields,
                 "kind", "backfill_version", "extracted_at_utc"],
        filters=[("source", "==", "sofascore"), ("match_id", "in", target_rows["match_id"].tolist())],
    )
    targets = target_rows.merge(
        history[[*MATCH_KEY, *TARGET_CONTEXT, "season_name"]], on=MATCH_KEY, validate="one_to_one",
    )
    if len(targets) != len(target_rows) or not targets["block"].isin(development).all():
        raise ValueError("lookup failed or a reserved match entered the development partition")
    start = perf_counter()
    form = build_form(
        targets, history, dataset_version=manifest["dataset_version"],
        backfill_version=manifest["backfill_version"],
    )
    elapsed = perf_counter() - start
    season_names = targets.set_index(MATCH_KEY)["season_name"]
    diagnostic = form.join(season_names, on=MATCH_KEY)
    schema = pq.read_schema(dataset / "results.parquet")
    example = form.loc[form["match_id"].eq(9576069), [
        "match_id", "team_id", "rival_id", "is_home", "block", "cutoff_at_utc",
        "team_last_5_matches", "team_last_5_goals_for_mean", "rival_last_5_goals_for_mean",
        "team_last_5_goals_for_valid",
    ]]
    return {
        "dataset_version": manifest["dataset_version"], "backfill_version": manifest["backfill_version"],
        "dimensions": list(form.shape), "input_matches": len(targets), "seconds_form": elapsed,
        "bytes_output_deep": int(form.memory_usage(deep=True).sum()),
        "bytes_inputs_deep": int(history.memory_usage(deep=True).sum() + targets.memory_usage(deep=True).sum()),
        "source_types": {field: str(schema.field(field).type) for field in score_fields},
        "column_groups": form_columns(), "output_dtypes": form.dtypes.astype(str).to_dict(),
        "block_rows": {key: int(value) for key, value in form["block"].value_counts().items()},
        "coverage": _observations(form),
        "coverage_by_block_league_season": [
            {"block": block, "league": int(league), "season": season, "rows": len(group),
             "coverage": _observations(group)}
            for (block, league, season), group in diagnostic.groupby(
                ["block", "league", "season_name"], observed=True,
            )
        ],
        "example": json.loads(example.to_json(orient="records", date_format="iso")),
    }


if __name__ == "__main__":
    report = inspect_dataset()
    output = ROOT / "data/ml" / "form" / f"{DATASET.name}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(output)
    print({key: report[key] for key in ("dimensions", "seconds_form", "bytes_output_deep", "block_rows")})
