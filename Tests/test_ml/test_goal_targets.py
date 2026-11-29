import hashlib
import json
from pathlib import Path
import unittest

import pandas as pd

from ml.datasets.identity import MATCH_KEY
from ml.datasets.splits import BLOCKS
from ml.markets import goal_market_registry
from ml.targets import goal_targets


ROOT = Path(__file__).resolve().parents[2]
DATASET_VERSION = "d5ce2b536a2affbdb7035b6a2d0e3127b0a2d450d93e2a6eb3a72b771a3d1bf9"


def make_scores(home, away):
    return pd.DataFrame({
        "source": "sofascore", "match_id": range(1, len(home) + 1),
        "home_score": pd.Series(home, dtype=object),
        "away_score": pd.Series(away, dtype=object),
    })


def labels_for(home, away):
    scores = make_scores(home, away)
    return goal_targets(scores, scores[MATCH_KEY].assign(block="train"))


class GoalTargetsTests(unittest.TestCase):
    def test_result_classes_are_exclusive_and_counts_add_up(self):
        labels = labels_for([3, 1, 0], [1, 1, 2])
        self.assertEqual(labels["result_1x2"].tolist(), ["1", "x", "2"])
        self.assertEqual(str(labels["result_1x2"].dtype), "string")
        indicators = [labels["result_1x2"].eq(s).astype("int64") for s in ("1", "x", "2")]
        self.assertEqual(sum(indicators).tolist(), [1, 1, 1])
        self.assertEqual(labels["goals_total"].tolist(), [4, 2, 2])
        self.assertEqual(str(labels["goals_total"].dtype), "Int64")

    def test_btts_and_complement(self):
        labels = labels_for([1, 0, 1, 0], [2, 3, 0, 0])
        self.assertEqual(labels["btts_yes"].tolist(), [True, False, False, False])
        self.assertEqual(labels["btts_no"].tolist(), [False, True, True, True])
        self.assertEqual(str(labels["btts_yes"].dtype), "boolean")

    def test_half_lines_are_monotone_and_complementary(self):
        labels = labels_for([0, 1, 2, 3, 4], [0] * 5)
        for scope in ("total", "home", "away"):
            previous = pd.Series(True, index=labels.index)
            for n in range(4):
                over = labels[f"goals_{scope}_over_{n}_5"]
                under = labels[f"goals_{scope}_under_{n}_5"]
                self.assertTrue(over.eq(~under).all())
                self.assertTrue(over.le(previous).all())
                previous = over
        self.assertEqual(labels["goals_total_over_2_5"].tolist(), [False, False, False, True, True])

    def test_team_lines_use_the_requested_side(self):
        labels = labels_for([2, 0], [0, 3])
        self.assertEqual(labels["goals_home_over_1_5"].tolist(), [True, False])
        self.assertEqual(labels["goals_away_over_1_5"].tolist(), [False, True])

    def test_double_chance_matches_union_of_result_classes(self):
        labels = labels_for([3, 1, 0], [1, 1, 2])
        for selection, expected in (
            ("1X", [True, True, False]), ("2X", [False, True, True]), ("12", [True, False, True]),
        ):
            self.assertEqual(labels[f"double_chance_{selection}"].tolist(), expected)

    def test_invalid_counts_and_missing_scores_remain_null(self):
        invalid = [None, float("nan"), -1, 1.5, float("inf"), True, "2", 2**62]
        labels = labels_for(invalid, [0] * len(invalid))
        self.assertTrue(labels.drop(columns=[*MATCH_KEY, "block"]).filter(regex=(
            r"^goals_(home|total)|^result_|^btts_|^double_chance_"
        )).isna().all().all())
        self.assertTrue(labels["goals_away"].eq(0).all())
        self.assertTrue(labels["goals_away_under_0_5"].all())

    def test_identity_and_block_follow_cohorts(self):
        scores = make_scores([2, 1], [0, 1])
        cohorts = pd.DataFrame({
            "source": ["sofascore", "other", "sofascore"], "match_id": [2, 1, 1],
            "block": pd.Categorical(["validation", "train", "calibration"]),
        })
        labels = goal_targets(scores, cohorts, lines=["2.50", 2.5])
        pd.testing.assert_frame_equal(labels[[*MATCH_KEY, "block"]], cohorts)
        self.assertTrue(pd.isna(labels.loc[1, "goals_home"]))
        self.assertEqual(labels.filter(like="_over_").shape[1], 3)
        with self.assertRaises(pd.errors.MergeError):
            goal_targets(pd.concat([scores, scores]), cohorts)
        with self.assertRaisesRegex(ValueError, "half-point"):
            goal_targets(scores, cohorts, lines=[2])

    def test_market_mappings_and_pending_rules(self):
        registry = {entry["selection_id"]: entry for entry in goal_market_registry()}
        self.assertEqual(len(registry), 39)
        labels = labels_for([2], [1])
        self.assertEqual(registry["goals_total_under_2_5"]["selection"], "menos 2.5")
        self.assertEqual(registry["goals_away_over_0_5"]["side"], "away")
        self.assertEqual(registry["double_chance_1X"]["outcomes_1x2"], ("1", "x"))
        for entry in registry.values():
            self.assertEqual(entry["verification"], "pending")
            self.assertFalse(entry["settlement_enabled"])
            if entry["label"] is not None:
                self.assertIn(entry["label"], labels)
        for special in ("super_odds", "asian_handicap", "whole_goal_line", "draw_no_bet",
                        "next_goal", "first_half_result", "btts_or_total"):
            self.assertIsNone(registry[special]["label"])
        self.assertIn("1X", registry["asian_handicap"]["conditional_equivalence"])


class GoalDatasetTests(unittest.TestCase):
    def test_pinned_development_cohorts(self):
        dataset = ROOT / "data" / "ml" / "datasets" / DATASET_VERSION
        if not (dataset / "manifest.json").is_file():
            self.skipTest("pinned local dataset is unavailable")
        manifest = json.loads((dataset / "manifest.json").read_bytes())
        self.assertEqual(manifest["dataset_version"], DATASET_VERSION)
        for filename in ("targets.parquet", "results.parquet"):
            with (dataset / filename).open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            self.assertEqual(digest, manifest["artifacts"][filename]["sha256"])
        permitted = list(BLOCKS[:-1])
        cohorts = pd.read_parquet(
            dataset / "targets.parquet", columns=[*MATCH_KEY, "block"],
            filters=[("block", "in", permitted)],
        )
        self.assertTrue(cohorts["block"].isin(permitted).all())
        self.assertTrue(cohorts["source"].eq("sofascore").all())
        results = pd.read_parquet(
            dataset / "results.parquet", columns=[*MATCH_KEY, "home_score", "away_score"],
            filters=[("source", "==", "sofascore"), ("match_id", "in", cohorts["match_id"].tolist())],
        )
        labels = goal_targets(results, cohorts)
        pd.testing.assert_frame_equal(labels[[*MATCH_KEY, "block"]], cohorts)
        counts = labels["block"].value_counts().to_dict()
        self.assertEqual(
            {block: counts[block] for block in permitted},
            {block: manifest["coverage"]["by_block"][block]["matches"] for block in permitted},
        )
        columns = labels.columns.difference([*MATCH_KEY, "block"])
        self.assertTrue(labels[columns].notna().all().all())
        distributions = {
            column: {str(value): int(count) for value, count in labels[column].value_counts().items()}
            for column in columns
        }
        for block in permitted:
            group = labels.loc[labels["block"].eq(block)]
            print(f"{block}: n={len(group)}, 1X2={group['result_1x2'].value_counts().to_dict()}, "
                  f"BTTS yes={group['btts_yes'].sum()}")
        print("Development label distributions:", json.dumps(distributions, sort_keys=True))
        example = labels.iloc[0][[*MATCH_KEY, "block", "goals_home", "goals_away",
                                  "result_1x2", "btts_yes", "goals_total_over_2_5"]]
        print("Example:", example.to_dict())
