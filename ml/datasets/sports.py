"""Build and record the local SofaScore reconstruction from migrated snapshots."""

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
import pyarrow

from ml.datasets.identity import (
    DEFAULT_HISTORICAL_RESULT_DELAY_HOURS,
    MATCH_KEY,
    historical_result_delay,
    latest_observations,
    sofascore_observations,
)
from ml.datasets.splits import (
    BLOCKS,
    DEFAULT_BOUNDARIES,
    OBJECTIVES,
    attach_blocks,
    chronological_targets,
    fit_cohort,
    history_counts,
)
from ml.datasets.zeros import prepare_result_stats


CANONICAL_RUNS = {
    "historical": "2026-11-28_19-40-24_993014",
    "daily": "2026-11-29_01-02-52_038114",
}


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _json(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode()


def _version(value):
    return hashlib.sha256(_json(value)).hexdigest()


def load_observations(root: Path, runs=None) -> tuple[pd.DataFrame, dict]:
    """Read only the runs' migrated files, pinning bytes to migration manifests."""
    runs = CANONICAL_RUNS if runs is None else runs
    migration_manifests, files, copies, frames = [], [], [], []
    seen = {}
    for role, run in sorted(runs.items()):
        directory = root / "data" / "reprocessed" / run
        manifest_path = directory / "manifest.json"
        migration = json.loads(manifest_path.read_bytes())
        if migration["run_id"] != run:
            raise ValueError(f"migration manifest has a different run: {manifest_path}")
        migration_manifests.append({
            "role": role, "run_id": run, "path": manifest_path.relative_to(root).as_posix(),
            "sha256": _sha256(manifest_path),
        })
        for entry in sorted(migration["files"], key=lambda entry: entry["file"]):
            name = entry["file"]
            if Path(name).name != name:
                raise ValueError(f"invalid manifest filename: {name}")
            path = directory / name
            relative = path.relative_to(root).as_posix()
            digest = _sha256(path)
            if digest != entry["output_sha256"]:
                raise ValueError(f"SHA-256 mismatch: {relative}")
            kind = {"fixtures": "fixture", "results": "result"}[entry["dataset"]]
            rows = entry["rows"]
            scope = (run, kind, entry["league_id"], tuple(sorted(entry["season_ids"])))
            # An empty historical file does not encode season/league in its rows.
            copy_key = (scope, digest, None if rows else relative)
            if copy_key in seen:
                copies.append({"path": relative, "canonical": seen[copy_key], "sha256": digest})
                continue
            seen[copy_key] = relative
            frame = pd.read_parquet(path)
            if (
                len(frame) != rows
                or not frame["run_id"].eq(run).fillna(False).all()
                or not frame["league_id"].eq(entry["league_id"]).fillna(False).all()
                or set(frame["season_id"]) != set(entry["season_ids"])
            ):
                raise ValueError(f"metadata mismatch: {relative}")
            files.append({
                "path": relative, "sha256": digest, "rows": rows, "run_id": run,
                "kind": kind, "league_id": entry["league_id"],
                "season_ids": sorted(entry["season_ids"]), "role": role,
            })
            if rows:
                frames.append(sofascore_observations(
                    frame, kind=kind, provenance=relative, data_version=digest,
                ).assign(snapshot_role=role))
    backfill = {"migration_manifests": migration_manifests, "files": files, "copies": copies}
    backfill["backfill_version"] = _version(backfill)
    observations = pd.concat(frames, ignore_index=True)
    if observations.duplicated([*MATCH_KEY, "run_id"]).any():
        raise ValueError("multiple observations for one match in the same migrated run")
    return observations.assign(backfill_version=backfill["backfill_version"]), backfill


def _coverage(results):
    return {
        "matches": len(results),
        **{
            objective: int(results[list(columns)].notna().all(axis=1).sum())
            for objective, columns in OBJECTIVES.items()
        },
    }


def _summarize(targets, results, boundaries, horizon, delays):
    sensitivity = {}
    targets_in_scope = targets.loc[targets["block"].notna()]
    for hours in delays:
        prior = history_counts(
            targets_in_scope, results, historical_result_delay_hours=hours,
        )
        at_fit = {}
        for block, next_block in zip(BLOCKS, BLOCKS[1:]):
            fit_at = pd.Timestamp(boundaries[next_block]) - pd.Timedelta(hours=horizon)
            cohort = fit_cohort(
                targets, block=block, fit_at_utc=fit_at, historical_result_delay_hours=hours,
            )
            at_fit[block] = {
                "fit_at_utc": fit_at.isoformat(), "matches": len(cohort),
                "excluded_by_delay": int(targets["block"].eq(block).sum()) - len(cohort),
                **{objective: int(cohort[f"eligible_{objective}"].sum()) for objective in OBJECTIVES},
            }
        sensitivity[str(hours)] = {
            "targets": len(prior),
            "total_target_history_pairs": {key: int(value) for key, value in prior.sum().items()},
            "targets_with_history": {key: int(value) for key, value in prior.gt(0).sum().items()},
            "at_fit": at_fit,
        }
    return {
        "overall": _coverage(results),
        "leagues": results["league_id"].nunique(),
        "seasons": sorted(results["season_name"].unique()),
        "kickoff_min": results["kickoff_at_utc"].min().isoformat(),
        "kickoff_max": results["kickoff_at_utc"].max().isoformat(),
        "by_league_season": [
            {"league_id": int(league), "season": str(season), **_coverage(group)}
            for (league, season), group in results.groupby(["league_id", "season_name"])
        ],
        "by_block": {
            block: _coverage(results.loc[targets["block"].eq(block)]) for block in BLOCKS
        },
        "sensitivity": sensitivity,
    }


def prepare_dataset(
    root: Path, *, boundaries=None, historical_result_delay_hours=DEFAULT_HISTORICAL_RESULT_DELAY_HOURS,
    horizon_hours=6,
) -> tuple[dict[str, pd.DataFrame], dict]:
    """Build the versioned archive, canonical match results, and fixed split targets."""
    historical_result_delay(historical_result_delay_hours)
    boundaries = dict(DEFAULT_BOUNDARIES if boundaries is None else boundaries)
    observations, backfill = load_observations(root)
    canonical = latest_observations(observations)
    results = canonical.loc[canonical["kind"].eq("result")].sort_values(
        ["kickoff_at_utc", *MATCH_KEY],
    ).reset_index(drop=True)
    results, zero_audit = prepare_result_stats(results)
    targets = chronological_targets(results, boundaries, horizon_hours=horizon_hours)
    targets["mode"] = "reconstructed"
    targets["backfill_version"] = backfill["backfill_version"]
    baseline_ids = set(observations.loc[
        observations["snapshot_role"].eq("historical") & observations["kind"].eq("result"),
        "match_id",
    ])
    targets["historical_result_delay_hours"] = historical_result_delay_hours
    delays = sorted({24, 48, 72, historical_result_delay_hours})
    config = {
        "mode": "reconstructed", "boundaries": boundaries, "horizon_hours": horizon_hours,
        "historical_result_delay_hours": historical_result_delay_hours,
        "sensitivity_hours": delays,
        "test_policy": "reserved; exclude from fitting and selection",
    }
    # Content identifies the implementation even while changes are uncommitted.
    package = Path(__file__).resolve().parent
    code_paths = [
        *(package / name for name in ("identity.py", "sports.py", "splits.py", "zeros.py")),
        package.parents[1] / "pipe" / "cleaning.py",
    ]
    code = {path.relative_to(package.parents[1]).as_posix(): _sha256(path) for path in code_paths}
    runtime = {"pandas": pd.__version__, "pyarrow": pyarrow.__version__}
    dataset_version = _version({
        "backfill_version": backfill["backfill_version"], "config": config, "code": code,
        "runtime": runtime,
    })
    summary = _summarize(targets, results, boundaries, horizon_hours, delays)
    manifest = {
        **backfill, "dataset_version": dataset_version, "config": config, "code_sha256": code,
        "runtime": runtime, "observation_rows": len(observations),
        "canonical_matches": len(canonical),
        "daily_added_results": sorted(set(results["match_id"]) - baseline_ids),
        "zero_preparation": zero_audit,
        "exclusions": {
            "copy_files": len(backfill["copies"]),
            "older_or_repeated_observations": len(observations) - len(canonical),
            "fixtures_without_finished_result": len(canonical) - len(results),
            "results_outside_boundaries": int(targets["block"].isna().sum()),
            "missing_bilateral_inputs": {
                objective: len(results) - summary["overall"][objective] for objective in OBJECTIVES
            },
        },
        "coverage": summary,
    }
    return {
        "observations": attach_blocks(observations, targets),
        "results": results,
        "targets": targets,
    }, manifest


def write_dataset(output: Path, tables: dict, manifest: dict) -> Path:
    """Publish a complete local directory without replacing an existing version."""
    output.mkdir(parents=True, exist_ok=True)
    destination = output / manifest["dataset_version"]
    with TemporaryDirectory(dir=output) as temporary:
        staged = Path(temporary) / "dataset"
        staged.mkdir()
        artifacts = {}
        for name, table in tables.items():
            path = staged / f"{name}.parquet"
            table.to_parquet(path, index=False)
            artifacts[path.name] = {"rows": len(table), "sha256": _sha256(path)}
        body = _json({**manifest, "artifacts": artifacts})
        (staged / "manifest.json").write_bytes(body)
        if destination.exists():
            if (destination / "manifest.json").read_bytes() != body or any(
                _sha256(destination / name) != entry["sha256"] for name, entry in artifacts.items()
            ):
                raise ValueError(f"existing dataset version differs: {destination}")
        else:
            staged.rename(destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--historical-result-delay-hours", type=int, default=DEFAULT_HISTORICAL_RESULT_DELAY_HOURS,
    )
    options = parser.parse_args()
    tables, manifest = prepare_dataset(
        options.root, historical_result_delay_hours=options.historical_result_delay_hours,
    )
    print(write_dataset(options.root / "data" / "ml" / "datasets", tables, manifest))


if __name__ == "__main__":
    main()
