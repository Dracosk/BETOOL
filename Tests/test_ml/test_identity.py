import unittest
from datetime import date
from pathlib import Path

import pandas as pd

from ml.datasets.identity import (
    betano_timestamps,
    integration_history,
    kickoff_from_unix,
    resolve_as_of,
    schedule_change,
    sofascore_observations,
)
from pipe.cleaning import clean_fixtures


def raw_match(kickoff, *, extracted="2026-11-28T20:00Z", match_id=16462517):
    return pd.DataFrame([{
        "match_id": match_id,
        "league_id": 8,
        "season_id": 100,
        "season_name": "26/27",
        "home_id": 2836,
        "away_id": 2828,
        "home_team": "Atlético Madrid",
        "away_team": "Valencia",
        "start_time": int(pd.Timestamp(kickoff).timestamp()),
        "run_id": extracted,
        "extracted_at_utc": pd.Timestamp(extracted),
    }])


def observation(kickoff, *, extracted="2026-11-28T20:00Z", available=None, kind="fixture"):
    processed = clean_fixtures(raw_match(kickoff, extracted=extracted))
    if kind == "result":
        processed = processed.assign(home_score=0, away_score=0)
    if available is not None:
        processed = processed.assign(
            available_at_utc=available, availability_evidence="local publication receipt",
        )
    return sofascore_observations(
        processed, kind=kind, provenance=f"{extracted}/{kind}", data_version="backfill-a",
    )


class IdentityTests(unittest.TestCase):
    def test_date_change_preserves_identity_and_both_aliases(self):
        first = observation("2026-12-12T19:00Z")
        later = observation("2026-12-13T19:00Z", extracted="2026-11-29T20:00Z")
        links = integration_history(pd.concat([first, later]))
        self.assertEqual(links[["source", "match_id"]].drop_duplicates().shape[0], 1)
        self.assertEqual(links["game_id"].nunique(), 2)
        self.assertEqual(schedule_change(first.iloc[0], later.iloc[0]), "date")

    def test_hour_change_keeps_hash(self):
        first = observation("2026-12-13T19:00Z")
        later = observation("2026-12-13T13:00Z", extracted="2026-11-29T20:00Z")
        self.assertEqual(first.iloc[0]["game_id"], later.iloc[0]["game_id"])
        self.assertEqual(schedule_change(first.iloc[0], later.iloc[0]), "time")

    def test_utc_midnight_is_not_santiago_matching_day(self):
        item = observation("2026-11-29T00:15Z").iloc[0]
        self.assertEqual(item["matching_date"], date(2026, 11, 29))
        self.assertEqual(
            item["kickoff_at_utc"].tz_convert("America/Santiago").date(), date(2026, 11, 28),
        )
        processed = clean_fixtures(raw_match("2026-11-29T00:15Z"))
        with self.assertRaisesRegex(ValueError, "UTC kickoff date"):
            sofascore_observations(
                processed.assign(start_time=date(2026, 11, 28)), kind="fixture",
                provenance="fixture", data_version="v1",
            )

    def test_epoch_units(self):
        stamp = pd.Timestamp("2026-11-29T00:15:00.123Z")
        self.assertEqual(kickoff_from_unix(1795911300, source="sofascore"), stamp.floor("s"))
        self.assertEqual(kickoff_from_unix(1795911300123, source="betano"), stamp)

    def test_legacy_one_to_one(self):
        raw = raw_match("2026-12-13T19:00Z")
        processed = clean_fixtures(raw).drop(columns=["match_id", "kickoff_at_utc"])
        recovered = sofascore_observations(
            processed, kind="fixture", provenance="processed", data_version="v1",
            raw=raw, raw_provenance="raw",
        ).iloc[0]
        self.assertEqual(recovered["match_id"], 16462517)
        self.assertEqual(recovered["raw_provenance"], "raw")
        self.assertEqual(recovered["kickoff_at_utc"], pd.Timestamp("2026-12-13T19:00Z"))

    def test_legacy_rejects_ambiguity_and_wrong_run(self):
        raw = raw_match("2026-12-13T19:00Z")
        processed = clean_fixtures(raw).drop(columns="match_id")
        for bad_raw, message in [
            (pd.concat([raw, raw.assign(match_id=4)]), "ambiguous raw"),
            (raw.assign(run_id="other"), "same single run"),
        ]:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                sofascore_observations(
                    processed, kind="fixture", provenance="processed", data_version="v1",
                    raw=bad_raw, raw_provenance="raw",
                )

    def test_verifiable_cutoff_rejects_later_correction(self):
        first = observation("2026-11-01T19:00Z", available="2026-11-28T22:00Z", kind="result")
        later = observation(
            "2026-11-01T19:00Z", kind="result",
            extracted="2026-11-29T20:00Z", available="2026-11-30T00:00Z",
        ).assign(home_score=1)
        snapshots = pd.concat([first, later])
        before = resolve_as_of(snapshots, mode="verifiable", cutoff_at_utc="2026-11-29T23:00Z")
        at = resolve_as_of(snapshots, mode="verifiable", cutoff_at_utc="2026-11-30T00:00Z")
        self.assertEqual(before.iloc[0]["home_score"], 0)
        self.assertEqual(at.iloc[0]["home_score"], 1)

    def test_latest_expired_fixture_does_not_fall_back(self):
        first = observation("2026-12-13T19:00Z", available="2026-11-28T22:00Z")
        later = observation(
            "2026-12-13T13:00Z", extracted="2026-11-29T20:00Z", available="2026-11-29T22:00Z",
        )
        selected = resolve_as_of(pd.concat([first, later]), mode="verifiable",
                                 cutoff_at_utc="2026-12-13T13:00Z")
        self.assertTrue(selected.empty)

    def test_unknown_availability_is_excluded_in_verifiable_mode(self):
        fixture = observation("2026-12-13T19:00Z")
        self.assertTrue(resolve_as_of(
            fixture, mode="verifiable", cutoff_at_utc="2026-11-30T00:00Z",
        ).empty)

    def test_delay_exact_boundary_and_named_backfill(self):
        result = observation("2026-11-01T19:00Z", kind="result")
        snapshots = pd.concat([result, result.assign(data_version="other", home_score=9)])
        options = {"mode": "reconstructed", "backfill_version": "backfill-a"}
        default = resolve_as_of(snapshots, cutoff_at_utc="2026-11-03T19:00Z", **options)
        self.assertTrue(default.empty)
        for hours in (24, 48, 72):
            with self.subTest(hours=hours):
                boundary = pd.Timestamp("2026-11-01T19:00Z") + pd.Timedelta(hours=hours)
                for offset in (-1, 0, 1):
                    rows = resolve_as_of(
                        snapshots, cutoff_at_utc=boundary + pd.Timedelta(microseconds=offset),
                        historical_result_delay_hours=hours, **options,
                    )
                    self.assertEqual(len(rows), int(offset > 0))
                    if offset > 0:
                        self.assertEqual(rows.iloc[0]["home_score"], 0)
                        self.assertTrue(pd.isna(rows.iloc[0]["available_at_utc"]))
                        self.assertEqual(rows.iloc[0]["historical_result_delay_hours"], hours)

    def test_result_closes_fixture_with_other_hash(self):
        first = observation("2026-12-13T19:00Z", available="2026-11-28T22:00Z")
        later = observation(
            "2026-12-11T19:00Z", kind="result",
            extracted="2026-12-11T22:00Z", available="2026-12-11T22:30Z",
        )
        stale = observation(
            "2026-12-13T19:00Z", extracted="2026-12-11T23:00Z", available="2026-12-11T23:30Z",
        )
        snapshots = pd.concat([first, later, stale])
        self.assertEqual(integration_history(snapshots)["game_id"].nunique(), 2)
        resolved = resolve_as_of(snapshots, mode="verifiable", cutoff_at_utc="2026-12-12T00:00Z")
        self.assertEqual(resolved["kind"].tolist(), ["result"])

    def test_legacy_imports(self):
        from ml.features import create_feature, load_results
        from ml.predict import prediction_run
        from ml.train import train_models

        self.assertTrue(all(map(callable, (create_feature, load_results, prediction_run, train_models))))

    def test_conflicting_aliases_and_tied_versions(self):
        start = observation("2026-12-13T19:00Z", available="2026-11-28T22:00Z")
        with self.assertRaisesRegex(ValueError, "collision"):
            integration_history(pd.concat([start, start.assign(match_id=99)]))
        tied = start.assign(kickoff_at_utc=start["kickoff_at_utc"] + pd.Timedelta(hours=1))
        with self.assertRaisesRegex(ValueError, "same extraction time"):
            resolve_as_of(pd.concat([start, tied]), mode="verifiable",
                          cutoff_at_utc="2026-11-30T00:00Z")

    def test_betano_preserves_legacy_clock(self):
        original = pd.DataFrame({"Timestamp": [pd.Timestamp("2026-11-24 02:30")]})
        adapted = betano_timestamps(original)
        pd.testing.assert_series_equal(adapted["Timestamp"], original["Timestamp"])
        self.assertTrue(adapted["available_at_utc"].isna().all())

    def test_availability_requires_evidence_and_correct_order(self):
        processed = clean_fixtures(raw_match("2026-12-13T19:00Z"))
        invalid = [
            (None, "2026-11-28T22:00Z", "availability_evidence"),
            ("receipt", "2026-11-28T19:59Z", "cannot precede extraction"),
            ("receipt", "2026-11-28T22:00", "explicit zone"),
        ]
        for receipt, available, message in invalid:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                sofascore_observations(
                    processed.assign(available_at_utc=available, availability_evidence=receipt),
                    kind="fixture", provenance="processed", data_version="v1",
                )


class LocalParquetTests(unittest.TestCase):
    def test_migrated_daily_and_matching_legacy_raw(self):
        root = Path(__file__).resolve().parents[2]
        run = "2026-11-29_01-02-52_038114"
        file = f"cleaned_results_17_{run}.parquet"
        migrated = root / "data" / "reprocessed" / run / file
        daily = root / "data" / "daily_check"
        original = daily / "processed" / run / file
        raw_file = daily / run / f"results_17_{run}.parquet"
        if not all(path.is_file() for path in (migrated, original, raw_file)):
            self.skipTest("local audit Parquet files aren't present")
        version = f"reprocessed/{run}"
        actual = sofascore_observations(
            pd.read_parquet(migrated), kind="result", provenance=str(migrated), data_version=version,
        )
        recovered = sofascore_observations(
            pd.read_parquet(original), kind="result", provenance=str(original), data_version="original",
            raw=pd.read_parquet(raw_file), raw_provenance=str(raw_file),
        )
        columns = ["match_id", "kickoff_at_utc", "game_id"]
        pd.testing.assert_frame_equal(
            actual[columns].sort_values("match_id").reset_index(drop=True),
            recovered[columns].sort_values("match_id").reset_index(drop=True),
        )
        reconstructed = resolve_as_of(
            actual, mode="reconstructed", backfill_version=version,
            cutoff_at_utc="2026-11-29T01:02:52Z",
        )
        strict = resolve_as_of(actual, mode="verifiable", cutoff_at_utc="2026-11-30T00:00Z")
        self.assertGreater(len(reconstructed), 0)
        self.assertTrue(strict.empty)
        print(f"PL integration: {len(actual)} matched, {len(reconstructed)} reconstructed, {len(strict)} verified.")
