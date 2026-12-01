from pathlib import Path
import unittest
import numpy as np
import pandas as pd
from ml.datasets.identity import resolve_as_of, sofascore_observations
from ml.datasets.zeros import prepare_result_stats
from ml.form import METRICS, SCORE_PAIRS, build_form, form_columns
from pipe.cleaning import COUNT_STATS, clean_fixtures
from Tests.test_ml.check_form import DATASET, inspect_dataset


BASE = pd.Timestamp("2025-07-01T00:00Z")
RECONSTRUCTED = {"dataset_version": "dataset", "backfill_version": "backfill"}


def match(match_id, day, *, home=1, away=3, league=17, season=10,
          goals=(2, 0), xg=(1.5, 0.4), fixture=False, token="",
          extracted=None, available=None):
    kickoff = BASE + pd.Timedelta(days=day)
    if extracted is None:
        extracted = kickoff + pd.Timedelta(hours=-30 if fixture else 3)
    raw = pd.DataFrame([{
        "match_id": match_id, "league_id": league, "season_id": season, "season_name": "season",
        "home_id": home, "away_id": away, "home_team": f"team {home}", "away_team": f"team {away}",
        "start_time": int(kickoff.timestamp()), "run_id": str(extracted), "extracted_at_utc": extracted,
    }])
    frame = clean_fixtures(raw)
    if not fixture:
        counts = [f"{metric}_{side}" for metric in COUNT_STATS for side in ("home", "away")]
        frame = frame.reindex(columns=[*frame.columns, *counts]).astype(
            {column: "Int64" for column in counts},
        )
        frame = frame.assign(
            home_score=goals[0], away_score=goals[1], expected_goals_home=xg[0],
            expected_goals_away=xg[1], total_shots_home=8, total_shots_away=4,
            shots_on_target_home=3, shots_on_target_away=1, corner_kicks_home=6,
            corner_kicks_away=2, red_cards_home=0, red_cards_away=0,
            stat_status="ok", imputed_zero_stats=token,
        )
        frame = frame.astype({column: "Int64" for column in counts})
    if available is not None:
        frame = frame.assign(available_at_utc=available, availability_evidence="receipt")
    result = sofascore_observations(
        frame, kind="fixture" if fixture else "result",
        provenance=f"{match_id}/{extracted}", data_version="file",
    )
    return result.assign(backfill_version="backfill")


def prepared(*observations):
    return prepare_result_stats(pd.concat(observations, ignore_index=True))[0]


def reference(target, result_rows, window, delay):
    """Filter and calculate one matchup from scratch, with pandas means."""
    limit = target.kickoff_at_utc - pd.Timedelta(hours=6 + delay)
    eligible = result_rows.loc[
        result_rows["kickoff_at_utc"].lt(limit)
        & result_rows["match_id"].ne(target.match_id)
        & result_rows["source"].eq(target.source)
    ].sort_values(["kickoff_at_utc", "match_id"])
    expected = {}
    for role, team_id in (("team", target.home_id), ("rival", target.away_id)):
        team_matches = eligible.loc[eligible["home_id"].eq(team_id) | eligible["away_id"].eq(team_id)]
        expected[f"{role}_season_matches"] = (
            team_matches["season_id"].eq(target.season_id)
            & team_matches["league_id"].eq(target.league_id)
        ).sum()
        perspective = []
        for row in team_matches.tail(window).itertuples():
            art = {}
            for metric, home, away in SCORE_PAIRS:
                own, conceded = (home, away) if row.home_id == team_id else (away, home)
                art[f"{metric}_for"], art[f"{metric}_against"] = getattr(row, own), getattr(row, conceded)
            own, conceded = art["goals_for"], art["goals_against"]
            art["points"] = 3 if own > conceded else int(own == conceded)
            perspective.append(art)
        values = pd.DataFrame(perspective, columns=METRICS, dtype=float)
        expected[f"{role}_last_{window}_matches"] = len(values)
        for metric in METRICS:
            prefix = f"{role}_last_{window}_{metric}"
            expected[f"{prefix}_mean"] = values[metric].mean()
            expected[f"{prefix}_valid"] = values[metric].count()
    return expected


class FormTests(unittest.TestCase):
    def test_manual_windows_points_and_partial_counts(self):
        history = prepared(*(match(i, i, goals=(i, 5)) for i in range(1, 12)))
        target = match(30, 20, away=3)
        home, away = [row for _, row in build_form(target, history, **RECONSTRUCTED).iterrows()]
        self.assertEqual(home["team_last_5_goals_for_mean"], 9)
        self.assertEqual(home["team_last_10_goals_for_mean"], 6.5)
        self.assertEqual(home["team_last_5_points_mean"], 3)
        self.assertEqual(home["team_last_10_points_mean"], 1.9)
        self.assertEqual(home["team_last_5_goals_for_valid"], 5)
        self.assertEqual(home["team_last_10_goals_for_valid"], 10)
        self.assertEqual(home["team_last_5_goals_against_mean"], 5)
        self.assertEqual(away["team_last_5_goals_against_mean"], 9)
        for suffix in form_columns()["team"]:
            rival = suffix.replace("team_", "rival_", 1)
            self.assertEqual(home[suffix], away[rival])
        for metric, own, conceded in (
            ("xg", 1.5, 0.4), ("shots", 8, 4), ("shots_on_target", 3, 1), ("corners", 6, 2),
        ):
            self.assertAlmostEqual(home[f"team_last_5_{metric}_for_mean"], own)
            self.assertAlmostEqual(away[f"team_last_5_{metric}_against_mean"], own)
            self.assertAlmostEqual(home[f"team_last_5_{metric}_against_mean"], conceded)

    def test_windows_keep_missing_xg_and_observed_zero(self):
        history = prepared(match(1, 1, xg=(4, 4)), match(2, 2, xg=(None, 0)),
                           match(3, 3, xg=(0, None)))
        form = build_form(match(10, 9, away=2), history, windows=(2, 5), **RECONSTRUCTED)
        home = form.iloc[0]
        self.assertEqual(home["team_last_2_xg_for_mean"], 0)
        self.assertEqual(home["team_last_2_xg_for_valid"], 1)
        self.assertEqual(home["team_last_5_matches"], 3)
        self.assertEqual(home["team_last_5_xg_for_mean"], 2)
        self.assertEqual(home["rival_last_5_matches"], 0)
        self.assertEqual(home["rival_last_5_xg_for_valid"], 0)
        self.assertTrue(np.isnan(home["rival_last_5_xg_for_mean"]))

    def test_excluding_target_future_and_retrospective_coverage(self):
        early = match(3, 1)
        future = match(90, 22, goals=(50, 0))
        target = match(10, 10, away=2)
        own_old_version = match(10, 2, away=2, goals=(99, 0))
        original = build_form(target, prepared(early), **RECONSTRUCTED)
        updated = build_form(
            target, prepared(early.assign(imputed_zero_stats="red_cards"), future, own_old_version),
            **RECONSTRUCTED,
        )
        pd.testing.assert_frame_equal(original, updated)

    def test_simultaneous_cut_and_continuity_across_season_and_league(self):
        history = prepared(
            match(1, 0, league=18, season=1),
            match(2, 4, league=17, season=2),
            match(3, 10, league=17, season=2),
        )
        targets = pd.concat([
            match(10, 10, league=17, season=2).assign(block="validation"),
            match(11, 10, away=2, league=17, season=2).assign(block="validation"),
        ])
        form = build_form(targets, history, **RECONSTRUCTED)
        homes = form.loc[form["is_home"]]
        self.assertEqual(homes["team_last_5_matches"].tolist(), [2, 2])
        self.assertEqual(homes["team_season_matches"].tolist(), [1, 1])
        self.assertEqual(form["match_id"].tolist(), [10, 10, 11, 11])
        self.assertEqual(form["block"].tolist(), ["validation"] * 4)

    def test_strict_delay_boundary_24_48_72_hours(self):
        target = match(90, 10)
        for hours in (24, 48, 72):
            with self.subTest(hours=hours):
                boundary = 10 - (hours + 6) / 24
                history = prepared(match(1, boundary - 1/1440), match(2, boundary),
                                   match(3, boundary + 1/1440))
                row = build_form(target, history, historical_result_delay_hours=hours,
                                 **RECONSTRUCTED).iloc[0]
                self.assertEqual(row["team_last_5_matches"], 1)

    def test_verifiable_updates_only_at_receipt_and_ignores_unknown(self):
        early = match(1, 1, available=BASE + pd.Timedelta(days=1, hours=7))
        revised = match(1, 1, goals=(9, 0), extracted=BASE + pd.Timedelta(days=2),
                        available=BASE + pd.Timedelta(days=3))
        unknown = match(2, 1, goals=(100, 0))
        targets = pd.concat([
            match(30, 2, fixture=True, available=BASE + pd.Timedelta(days=1)),
            match(31, 3.25, fixture=True, available=BASE + pd.Timedelta(days=2)),
        ])
        history = pd.concat([early, revised, unknown, targets], ignore_index=True)
        options = {"mode": "verifiable", "dataset_version": "receipts"}
        form = build_form(targets, history, **options)
        self.assertEqual(form.loc[form["is_home"], "team_last_5_goals_for_mean"].tolist(), [2, 9])
        self.assertTrue(form["historical_result_delay_hours"].isna().all())
        for target in targets.itertuples(index=False):
            cut = target.kickoff_at_utc - pd.Timedelta(hours=6)
            resolved = resolve_as_of(history, cutoff_at_utc=cut, mode="verifiable")
            finished = resolved.loc[resolved["kind"].eq("result")]
            row = form.loc[form["is_home"] & form["match_id"].eq(target.match_id)].iloc[0]
            self.assertEqual(row["team_last_5_goals_for_mean"], finished["home_score"].mean())
        earlier = build_form(targets.iloc[:1], history, **options)
        original = build_form(targets.iloc[:1], history.loc[history["provenance"].ne(
            revised.iloc[0]["provenance"],
        )], **options)
        pd.testing.assert_frame_equal(earlier, original)
        with self.assertRaisesRegex(ValueError, "fixture not verified"):
            build_form(targets.iloc[:1], history.loc[history["match_id"].ne(30)], **options)

    def test_same_api_preserves_exact_schema_and_values_for_equivalent_inputs(self):
        history = prepared(match(1, 1, away=2))
        training = match(10, 10, away=2).assign(
            block="train", cutoff_at_utc=BASE + pd.Timedelta(days=10, hours=-6),
        )
        fixture = match(10, 10, away=2, fixture=True).assign(block="train")
        left = build_form(training, history, **RECONSTRUCTED)
        right = build_form(fixture, history, **RECONSTRUCTED)
        pd.testing.assert_frame_equal(left, right, check_exact=True)
        self.assertEqual(tuple(left), tuple(name for group in form_columns().values() for name in group))
        self.assertEqual(str(left["league"].dtype), "category")
        self.assertNotIn("home_score", left)
        self.assertNotIn("imputed_zero_stats", left)

    def test_verifiable_fixture_with_no_available_result(self):
        fixture = match(10, 10, fixture=True, available=BASE + pd.Timedelta(days=9))
        options = {"mode": "verifiable", "dataset_version": "receipts"}
        form = build_form(fixture, fixture, **options)
        self.assertTrue(form["team_last_5_points_mean"].isna().all())
        self.assertEqual(form["team_last_10_matches"].tolist(), [0, 0])
        stale = fixture.assign(kickoff_at_utc=fixture["kickoff_at_utc"] + pd.Timedelta(hours=1))
        with self.assertRaisesRegex(ValueError, "fixture not verified"):
            build_form(stale, fixture, **options)

    def test_matches_reference_with_unsorted_inputs_and_missing_values(self):
        history = prepared(*(
            match(i + 1, i // 2 + 1, home=i % 3 + 1, away=(i + 1) % 3 + 1,
                  goals=(i % 4, i % 2), xg=(None if i % 5 == 0 else 0.5 * i, 0.0),
                  league=18 if i < 7 else 17, season=1 if i < 7 else 2)
            for i in range(20)
        )).sample(frac=1, random_state=4)
        targets = pd.concat([match(50 + i, i, away=2, season=2) for i in (15, 1, 8, 9, 10)])
        for hours in (24, 48, 72):
            form = build_form(targets, history, historical_result_delay_hours=hours, **RECONSTRUCTED)
            for row, target in zip(form.loc[form["is_home"]].itertuples(), targets.itertuples()):
                for size in (5, 10):
                    expected = reference(target, history, size, hours)
                    for column, value in expected.items():
                        actual = getattr(row, column)
                        if pd.isna(value):
                            self.assertTrue(np.isnan(actual))
                        else:
                            self.assertEqual(actual, value)

    @unittest.skipUnless((DATASET / "manifest.json").is_file(), "pinned dataset unavailable")
    def test_development_dataset_integration(self):
        report = inspect_dataset()
        self.assertEqual(report["dimensions"], [29540, 111])
        self.assertEqual(report["block_rows"], {"train": 17856, "validation": 5842, "calibration": 5842})
        self.assertEqual(len(report["coverage_by_block_league_season"]), 40)
        self.assertEqual(len(report["example"]), 2)
