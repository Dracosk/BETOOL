from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from ml.ledger import PredictionLedger


def forecast(**overrides):
    return {
        "source": "sofascore", "match_id": 9576069, "game_id": "abc123456789",
        "league_id": 17, "season_id": 10, "home_id": 44, "away_id": 6,
        "family": "goals", "objective": "1x2", "period": "regulation",
        "canonical_event": "home_win", "mode": "verifiable",
        "kickoff_at_utc": "2025-08-21T12:00:00Z", "cutoff_at_utc": "2025-08-21T04:00:00Z",
        "generated_at_utc": "2025-08-21T04:00:09Z",
        "persisted_at_utc": "2025-08-21T04:00:10Z",
        "prediction_at_utc": "2025-08-21T04:00:11.123456Z",
        "nominal_horizon_hours": 6, "is_synthetic": True,
        "versions": {
            "dataset": "synthetic-dataset", "features": "synthetic-features",
            "configuration": "synthetic-config", "code": "synthetic-code",
            "model": "synthetic-model", "market_registry": "synthetic-registry",
        },
        "probability": 0.55, "distribution_ref": "synthetic:distribution",
        **overrides,
    }


def market(**changes):
    return {
        "provider": "betano", "market_key": "resultado del partido", "selection_key": "1",
        "observation_version": "synthetic-v1", "capture_ref": "synthetic:capture-a",
        "decimal_odds": 2.0, **changes,
    }


def result(version, **changes):
    return {
        "source": "sofascore", "match_id": 9576069, "result_version": version,
        "values": {"home_score": 2, "away_score": 0}, "is_synthetic": True,
        "available_at_utc": "2025-08-21T15:00:00Z", "availability_evidence": "synthetic:receipt",
        **changes,
    }


def synthetic_cycle(ledger):
    """Persist a simulated example with explicit fixture clocks and version names."""
    prediction_id = ledger.append_prediction(**forecast())
    first = ledger.append_market(prediction_id, **market())
    ledger.append_market(prediction_id, **market(capture_ref="synthetic:capture-b", decimal_odds=1.9))
    ledger.append_market(prediction_id, **market(
        capture_ref=None, decimal_odds=None, status="excluded", exclusion_reason="quote unavailable",
    ))
    ledger.append_result(**result("synthetic-result-v1"))
    corrected = ledger.append_result(**result(
        "synthetic-result-v2", values={"home_score": 1, "away_score": 1},
        available_at_utc="2025-08-22T08:00:00Z",
    ))
    ledger.append_settlement(prediction_id, settlement_version="synthetic-v1", status="pending")
    ledger.append_settlement(
        prediction_id, settlement_version="synthetic-v2", status="settled",
        result_id=corrected, market_id=first, outcome="synthetic illustrative outcome",
    )
    return prediction_id


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "test.sqlite3"
        self.ledger = PredictionLedger(self.path)

    def test_persist_and_read_fields_versions_and_types(self):
        prediction_id = self.ledger.append_prediction(**forecast())
        row = PredictionLedger(self.path).get("prediction", prediction_id)
        self.assertEqual(row["prediction_id"], prediction_id)
        self.assertEqual(row["game_id"], "abc123456789")
        self.assertEqual(row["versions"]["model"], "synthetic-model")
        self.assertIsNone(row["versions"]["calibrator"])
        self.assertIs(type(row["match_id"]), int)
        self.assertIs(type(row["probability"]), float)
        self.assertIs(type(row["is_synthetic"]), bool)
        self.assertIsNotNone(datetime.fromisoformat(row["recorded_at_utc"]).tzinfo)

    def test_idempotency_normalizes_order_timezones_and_retains_original_record_time(self):
        arguments = forecast()
        prediction_id = self.ledger.append_prediction(**arguments)
        before = self.ledger.get("prediction", prediction_id)
        arguments["cutoff_at_utc"] = "2025-08-21T01:00:00-03:00"
        arguments["versions"] = dict(reversed(list(arguments["versions"].items())))
        self.assertEqual(self.ledger.append_prediction(**arguments), prediction_id)
        self.assertEqual(self.ledger.records("prediction"), [before])

    def test_content_conflict_never_overwrites_forecast(self):
        prediction_id = self.ledger.append_prediction(**forecast())
        with self.assertRaisesRegex(ValueError, "conflicting content"):
            self.ledger.append_prediction(**forecast(probability=0.56))
        self.assertEqual(self.ledger.get("prediction", prediction_id)["probability"], 0.55)

    def test_new_versions_or_cut_create_new_predictions(self):
        first = self.ledger.append_prediction(**forecast())
        second = self.ledger.append_prediction(**forecast(cutoff_at_utc="2025-08-21T03:59:00Z"))
        versions = {**forecast()["versions"], "model": "synthetic-model-v2"}
        third = self.ledger.append_prediction(**forecast(versions=versions))
        self.assertEqual(len({first, second, third}), 3)

    def test_multiple_market_captures_and_result_revisions_preserve_forecast(self):
        prediction_id = self.ledger.append_prediction(**forecast())
        original = self.ledger.get("prediction", prediction_id)
        self.assertEqual(synthetic_cycle(self.ledger), prediction_id)
        self.assertEqual(synthetic_cycle(self.ledger), prediction_id)
        self.assertEqual(self.ledger.records("prediction"), [original])
        self.assertEqual(len(self.ledger.records("market", prediction_id=prediction_id)), 3)
        results = self.ledger.records("result", prediction_id=prediction_id)
        self.assertEqual({row["result_version"] for row in results},
                         {"synthetic-result-v1", "synthetic-result-v2"})
        self.assertEqual({row["values"]["home_score"] for row in results}, {1, 2})
        settlements = self.ledger.records("settlement", prediction_id=prediction_id)
        self.assertEqual({row["status"] for row in settlements}, {"pending", "settled"})
        with self.assertRaisesRegex(ValueError, "conflicting content"):
            self.ledger.append_result(**result("synthetic-result-v1", values={"home_score": 3}))

    def test_reconstructed_requires_backfill_and_keeps_emission_null(self):
        versions = {**forecast()["versions"], "backfill": "synthetic-backfill"}
        inputs = forecast(
            mode="reconstructed", versions=versions,
            generated_at_utc="2025-08-23T10:00:00Z", persisted_at_utc=None, prediction_at_utc=None,
        )
        row = self.ledger.get("prediction", self.ledger.append_prediction(**inputs))
        self.assertEqual(row["mode"], "reconstructed")
        self.assertIsNone(row["prediction_at_utc"])
        self.assertIsNone(row["effective_emission_horizon_us"])
        with self.assertRaisesRegex(ValueError, "cannot have an emission"):
            self.ledger.append_prediction(**{**inputs, "prediction_at_utc": "2025-08-23T10:00:00Z"})
        with self.assertRaisesRegex(ValueError, "requires a backfill"):
            self.ledger.append_prediction(**{**inputs, "versions": forecast()["versions"]})

    def test_invalid_emissions_and_naive_times_are_rejected(self):
        for changes in (
            {"prediction_at_utc": "2025-08-21T12:00:00Z"},
            {"prediction_at_utc": "2025-08-21T12:00:00.000001Z"},
            {"prediction_at_utc": "2025-08-21T04:00:09Z"},
            {"persisted_at_utc": None},
            {"generated_at_utc": "2025-08-21T03:59:00Z"},
            {"cutoff_at_utc": "2025-08-21T04:00:00"},
            {"status": "excluded", "exclusion_reason": "fixture not eligible"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.ledger.append_prediction(**forecast(**changes))
        self.assertFalse(self.ledger.records("prediction"))

    def test_nominal_six_hours_cut_at_eight_and_precise_emission_horizons(self):
        row = self.ledger.get("prediction", self.ledger.append_prediction(**forecast()))
        self.assertEqual(row["nominal_horizon_hours"], 6)
        self.assertEqual(row["effective_cut_horizon_us"], 8 * 3600 * 1_000_000)
        self.assertEqual(row["effective_emission_horizon_us"], 28_788_876_544)

    def test_probabilities_reject_nonfinite_out_of_range_and_unversioned_calibration(self):
        for value in (float("nan"), float("inf"), -0.1, 1.01, True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "probability"):
                self.ledger.append_prediction(**forecast(probability=value))
        with self.assertRaisesRegex(ValueError, "calibrator version"):
            self.ledger.append_prediction(**forecast(calibrated_probability=0.5))
        versions = {**forecast()["versions"], "calibrator": "synthetic-calibrator"}
        prediction_id = self.ledger.append_prediction(**forecast(
            probability=0, calibrated_probability=1, versions=versions,
        ))
        row = self.ledger.get("prediction", prediction_id)
        self.assertEqual((row["probability"], row["calibrated_probability"]), (0.0, 1.0))

    def test_pending_void_missing_and_exclusions_remain_explicit(self):
        prediction_id = self.ledger.append_prediction(**forecast(
            status="excluded", exclusion_reason="insufficient history", probability=None,
            prediction_at_utc=None, persisted_at_utc=None,
        ))
        for state in ("pending", "void", "missing"):
            result_id = self.ledger.append_result(**result(state, status=state, values=None))
            self.ledger.append_settlement(
                prediction_id, settlement_version=state, status=state, result_id=result_id,
            )
        self.assertEqual({row["status"] for row in self.ledger.records("settlement")},
                         {"pending", "void", "missing"})
        self.assertTrue(all(row["outcome"] is None for row in self.ledger.records("settlement")))
        self.assertEqual(self.ledger.get("prediction", prediction_id)["exclusion_reason"],
                         "insufficient history")
        with self.assertRaisesRegex(ValueError, "exclusion_reason"):
            self.ledger.append_market(prediction_id, **market(status="excluded"))

    def test_foreign_match_or_market_cannot_be_settled_and_availability_needs_evidence(self):
        first = self.ledger.append_prediction(**forecast())
        other = self.ledger.append_prediction(**forecast(match_id=123))
        capture = self.ledger.append_market(other, **market())
        result_id = self.ledger.append_result(**result("v1"))
        with self.assertRaisesRegex(ValueError, "different prediction"):
            self.ledger.append_settlement(first, settlement_version="v1", status="pending", market_id=capture)
        with self.assertRaisesRegex(ValueError, "different match"):
            self.ledger.append_settlement(other, settlement_version="v1", status="pending", result_id=result_id)
        with self.assertRaisesRegex(ValueError, "availability_evidence"):
            self.ledger.append_result(**result("v2", availability_evidence=None))

    def test_equivalent_concurrent_local_writes_create_one_record(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda _: self.ledger.append_prediction(**forecast()), range(12)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.ledger.records("prediction")), 1)


if __name__ == "__main__":
    ledger = PredictionLedger(Path("data/ml/ledger/synthetic_example.sqlite3"))
    prediction_id = synthetic_cycle(ledger)
    print(json.dumps({
        kind: ledger.records(kind, prediction_id=prediction_id)
        for kind in ("prediction", "market", "result", "settlement")
    }, ensure_ascii=False, indent=2))
