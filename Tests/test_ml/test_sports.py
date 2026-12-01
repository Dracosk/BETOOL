import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pandas as pd

from ml.datasets.identity import resolve_as_of
from ml.datasets.splits import attach_blocks, chronological_targets, fit_cohort, history_counts
from ml.datasets.sports import CANONICAL_RUNS, load_observations, prepare_dataset, write_dataset
from ml.datasets.zeros import IMPUTABLE, prepare_result_stats
from pipe.cleaning import clean_fixtures
from Tests.test_ml.test_identity import raw_match


ROOT = Path(__file__).resolve().parents[2]
BOUNDARIES = {
    "train": "2026-01-01T00:00Z",
    "validation": "2026-02-01T00:00Z",
    "calibration": "2026-03-01T00:00Z",
    "test": "2026-04-01T00:00Z",
    "end": "2026-05-01T00:00Z",
}
RECOVERED = {16285101, 16311023, 16311024, 16311026, 16311027, 16312131, 16397777, 16397778}


def finished(*kickoffs):
    rows = []
    for match_id, kickoff in enumerate(kickoffs, start=1):
        rows.append({
            "source": "sofascore", "match_id": match_id, "kind": "result",
            "kickoff_at_utc": pd.Timestamp(kickoff), "home_score": 0, "away_score": 0,
            "corner_kicks_home": 0, "corner_kicks_away": 1,
            "total_shots_home": 5, "total_shots_away": 6,
            "shots_on_target_home": 2, "shots_on_target_away": 3,
        })
    return pd.DataFrame(rows)


class SplitTests(unittest.TestCase):
    def test_chronological_half_open_intervals_and_simultaneous_matches(self):
        dates = [
            "2026-01-31T23:59Z", "2026-02-01T00:00Z", "2026-02-01T00:00Z",
            "2026-03-01T00:00Z", "2026-04-01T00:00Z", "2026-05-01T00:00Z",
        ]
        targets = chronological_targets(finished(*dates), BOUNDARIES)
        self.assertEqual(targets["block"].iloc[:-1].tolist(),
                         ["train", "validation", "validation", "calibration", "test"])
        self.assertTrue(pd.isna(targets.iloc[-1]["block"]))
        self.assertEqual(targets.iloc[1]["cutoff_at_utc"], targets.iloc[2]["cutoff_at_utc"])
        with self.assertRaisesRegex(ValueError, "increasing"):
            chronological_targets(finished(*dates), {**BOUNDARIES, "test": BOUNDARIES["train"]})

    def test_target_identity_groups_rescheduled_aliases_and_other_representations(self):
        results = finished("2026-02-01T00:00Z")
        targets = chronological_targets(results, BOUNDARIES)
        representations = pd.concat([
            results.assign(game_id="new", side="home"),
            results.assign(game_id="new", side="away"),
            results.assign(game_id="old", kickoff_at_utc=pd.Timestamp("2026-01-31T23:00Z")),
        ])
        self.assertEqual(attach_blocks(representations, targets)["block"].tolist(),
                         ["validation"] * 3)
        with self.assertRaisesRegex(ValueError, "one canonical"):
            chronological_targets(representations, BOUNDARIES)

    def test_labels_at_adjustment_exclude_boundary_and_reserved_test(self):
        fit_at = pd.Timestamp("2026-01-31T12:00Z")
        for hours in (24, 48, 72):
            with self.subTest(hours=hours):
                limit = fit_at - pd.Timedelta(hours=hours)
                tick = pd.Timedelta(microseconds=1)
                results = finished(limit, limit + tick, limit - tick, "2026-04-05T12:00Z")
                targets = chronological_targets(results, BOUNDARIES).assign(mode="reconstructed")
                options = {"fit_at_utc": fit_at, "historical_result_delay_hours": hours}
                selected = fit_cohort(targets, block="train", **options)
                pd.testing.assert_frame_equal(selected, targets.iloc[[2]])
                with self.assertRaisesRegex(ValueError, "only train, validation and calibration"):
                    fit_cohort(targets, block="test", **options)

    def test_fit_rejects_late_and_unknown_verifiable_results(self):
        fit_at = pd.Timestamp("2025-07-11T00:00Z")
        targets = finished("2025-07-02T00:00Z", "2025-07-03T00:00Z").assign(
            match_id=[80, 81], block="train", mode="verifiable",
            available_at_utc=[pd.Timestamp("2025-07-13T00:00Z"), pd.NaT],
        )
        for cohort in (targets, targets.iloc[[0]], targets.iloc[[1]]):
            with self.subTest(matches=cohort["match_id"].tolist()):
                with self.assertRaisesRegex(ValueError, "mode=reconstructed"):
                    fit_cohort(cohort, block="train", fit_at_utc=fit_at,
                               historical_result_delay_hours=48)

    def test_fit_requires_explicit_reconstructed_mode_on_every_row(self):
        targets = finished("2026-01-03T00:00Z", "2026-04-05T12:00Z")
        targets = chronological_targets(targets, BOUNDARIES)
        for modes in (None, ["reconstructed", "verifiable"], ["reconstructed", pd.NA],
                      ["reconstructed", "unknown"]):
            with self.subTest(modes=modes):
                cohort = targets if modes is None else targets.assign(mode=pd.array(modes, dtype="string"))
                with self.assertRaisesRegex(ValueError, "mode=reconstructed"):
                    fit_cohort(cohort, block="train", fit_at_utc="2026-02-01T00:00Z",
                               historical_result_delay_hours=48)

    def test_fixed_target_sensitivity_and_future_invariance(self):
        results = finished(
            "2026-02-05T00:00Z", "2026-02-06T00:00Z", "2026-02-07T00:00Z",
            "2026-02-08T06:00Z", "2026-02-09T00:00Z",
        )
        targets = chronological_targets(results, BOUNDARIES).iloc[[3]]
        for hours, expected in ((24, 2), (48, 1), (72, 0)):
            with self.subTest(hours=hours):
                counts = history_counts(targets, results, historical_result_delay_hours=hours)
                self.assertEqual(counts["results"].tolist(), [expected])
                removed_future = history_counts(
                    targets, results.iloc[:3], historical_result_delay_hours=hours,
                )
                pd.testing.assert_frame_equal(counts, removed_future)

    def test_bilateral_eligibility_is_independent(self):
        results = finished("2026-01-03T00:00Z").assign(corner_kicks_home=pd.NA)
        targets = chronological_targets(results, BOUNDARIES)
        self.assertTrue(targets.iloc[0]["eligible_goals"])
        self.assertTrue(targets.iloc[0]["eligible_shots"])
        self.assertTrue(targets.iloc[0]["eligible_shots_on_target"])
        self.assertFalse(targets.iloc[0]["eligible_corners"])
        self.assertEqual(len(fit_cohort(
            targets.assign(mode="reconstructed"), block="train", fit_at_utc="2026-02-01T00:00Z",
            historical_result_delay_hours=48, objective="goals",
        )), 1)


def zero_example(token):
    stats = {
        f"{stat}_{side}": 0
        for stat in (*IMPUTABLE, "total_shots", "shots_on_target", "shots_off_target")
        for side in ("home", "away")
    }
    return {**stats, "home_score": 0, "away_score": 1,
            "stat_status": "ok", "imputed_zero_stats": token}


class ZeroTests(unittest.TestCase):
    def test_duplicate_index_does_not_transfer_tokens_between_matches(self):
        rows = pd.DataFrame([
            zero_example("red_cards"),
            zero_example(""),
            zero_example("red_cards_away"),
            zero_example(pd.NA),
        ]).assign(match_id=[82, 83, 84, 85])
        expected, expected_report = prepare_result_stats(rows)
        duplicate_rows = rows.set_axis(pd.Index([4, 4, 2, 4], name="original"))
        original = duplicate_rows.copy(deep=True)
        actual, report = prepare_result_stats(duplicate_rows)
        self.assertEqual(actual["red_cards_home"].isna().tolist(), [True, False, False, True])
        self.assertEqual(actual["red_cards_away"].isna().tolist(), [True, False, True, True])
        pd.testing.assert_frame_equal(actual, expected.set_axis(duplicate_rows.index))
        pd.testing.assert_frame_equal(duplicate_rows, original)
        self.assertEqual(report, expected_report)

    def test_bilateral_and_side_tokens_preserve_only_independent_evidence(self):
        rows = pd.DataFrame([
            zero_example("red_cards,blocked_shots,errors_lead_to_a_goal_away"),
            zero_example("errors_lead_to_a_goal"),
            zero_example(""),
        ])
        prepared, report = prepare_result_stats(rows)
        self.assertNotIn("imputed_zero_stats", prepared)
        self.assertTrue(pd.isna(prepared.loc[0, "red_cards_home"]))
        self.assertTrue(pd.isna(prepared.loc[0, "red_cards_away"]))
        self.assertEqual(prepared.loc[0, "blocked_shots_home"], 0)
        self.assertEqual(prepared.loc[0, "blocked_shots_away"], 0)
        self.assertEqual(prepared.loc[0, "errors_lead_to_a_goal_away"], 0)
        self.assertTrue(pd.isna(prepared.loc[1, "errors_lead_to_a_goal_home"]))
        self.assertEqual(prepared.loc[1, "errors_lead_to_a_goal_away"], 0)
        self.assertEqual(prepared.loc[2, "red_cards_home"], 0)
        self.assertEqual(report["masked_by_column"]["red_cards_home"], 1)
        self.assertIn("imputed_zero_stats", rows)

    def test_chance_breakdown_rejects_circular_proof_and_missing_provenance(self):
        rows = pd.DataFrame([
            zero_example("big_chances_scored"),
            zero_example("big_chances,big_chances_scored,big_chances_missed"),
            zero_example("big_chances_missed_home,big_chances_scored"),
            zero_example(pd.NA),
        ])
        prepared, _ = prepare_result_stats(rows)
        self.assertEqual(prepared.loc[0, "big_chances_scored_home"], 0)
        self.assertTrue(pd.isna(prepared.loc[1, "big_chances_scored_home"]))
        self.assertTrue(pd.isna(prepared.loc[2, "big_chances_scored_away"]))
        self.assertTrue(pd.isna(prepared.loc[3, "red_cards_away"]))
        self.assertEqual(prepared.loc[3, "home_score"], 0)


class ManifestTests(unittest.TestCase):
    def test_pinned_files_detect_copies_conflicts_and_tampering(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            run = "2026-11-28T20:00Z"
            folder = root / "data" / "reprocessed" / "test-run"
            folder.mkdir(parents=True)
            frame = clean_fixtures(raw_match("2026-12-13T19:00Z", extracted=run))
            # Use a filesystem-safe folder while retaining a distinct extraction mark.
            frame["run_id"] = folder.name
            first = folder / "a.parquet"
            frame.to_parquet(first, index=False)
            copied = folder / "b.parquet"
            copied.write_bytes(first.read_bytes())

            def entry(path):
                return {
                    "file": path.name, "output_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "dataset": "fixtures", "rows": 1, "league_id": 8, "season_ids": [100],
                }

            def manifest():
                (folder / "manifest.json").write_text(json.dumps({
                    "run_id": folder.name, "files": [entry(copied), entry(first)],
                }), encoding="utf8")

            manifest()
            options = {"runs": {"historical": folder.name}}
            observations, first_manifest = load_observations(root, **options)
            _, second_manifest = load_observations(root, **options)
            self.assertEqual(first_manifest, second_manifest)
            self.assertEqual(len(observations), 1)
            self.assertEqual(len(first_manifest["copies"]), 1)
            updated = frame.assign(kickoff_at_utc=frame["kickoff_at_utc"] + pd.Timedelta(hours=1))
            updated.to_parquet(copied, index=False)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                load_observations(root, **options)
            manifest()
            with self.assertRaisesRegex(ValueError, "same migrated run"):
                load_observations(root, **options)


class DatasetIntegrationTests(unittest.TestCase):
    def test_migrated_historical_and_daily(self):
        if not all((ROOT / "data" / "reprocessed" / run / "manifest.json").is_file()
                   for run in CANONICAL_RUNS.values()):
            self.skipTest("local migration manifests aren't present")
        tables, manifest = prepare_dataset(ROOT)
        self.assertEqual(set(manifest["daily_added_results"]), RECOVERED | {16421129})
        observations = tables["observations"]
        self.assertFalse(
            observations.loc[observations["snapshot_role"].eq("historical"), "match_id"]
            .isin(RECOVERED).any()
        )
        transition = observations.loc[observations["match_id"].eq(16421129)]
        self.assertEqual(set(zip(transition["snapshot_role"], transition["kind"])), {
            ("historical", "fixture"), ("daily", "result"),
        })
        self.assertEqual(len(tables["results"]), 15792)
        self.assertFalse(tables["results"].duplicated(["source", "match_id"]).any())
        self.assertEqual(len(manifest["files"]), 112)
        self.assertEqual(manifest["coverage"]["leagues"], 8)
        self.assertTrue(tables["results"]["available_at_utc"].isna().all())
        result = tables["results"].iloc[:1]
        resolved = resolve_as_of(
            result, cutoff_at_utc=result.iloc[0]["kickoff_at_utc"] + pd.Timedelta(days=3),
            mode="reconstructed", backfill_version=manifest["backfill_version"],
        )
        self.assertEqual(resolved["match_id"].tolist(), result["match_id"].tolist())
        with TemporaryDirectory() as directory:
            first = write_dataset(Path(directory), tables, manifest)
            second = write_dataset(Path(directory), tables, manifest)
            self.assertEqual(first, second)
            self.assertEqual(len(pd.read_parquet(first / "targets.parquet")), 15792)
        print(f"Integration: {len(tables['observations'])} observations, "
              f"{len(tables['results'])} unique results, {len(RECOVERED)} daily recoveries.")
