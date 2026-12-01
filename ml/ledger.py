from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite
from numbers import Integral, Real
from pathlib import Path
import re
import sqlite3
from ml.datasets.identity import _utc


DEFAULT_LEDGER = Path("data/ml/ledger/predictions.sqlite3")
REQUIRED_VERSIONS = ("dataset", "features", "configuration", "code", "model")
OPTIONAL_VERSIONS = ("backfill", "calibrator", "market_registry")
RECORD_TYPES = ("prediction", "market", "result", "settlement")


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _time(value, field, *, nullable=False):
    if value is None and nullable:
        return None
    return _utc(value, field).as_unit("us", round_ok=False).isoformat(timespec="microseconds")


def _text(value, field, *, nullable=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} requires nonempty text")
    return value


def _id(value, field):
    if not isinstance(value, Integral) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{field} requires a positive integer")
    return int(value)


def _number(value, field, low, high=None):
    if value is None:
        return None
    if (
        not isinstance(value, Real) or isinstance(value, bool)
        or value < low or (high is not None and value > high)
    ):
        raise ValueError(f"{field} is outside its allowed finite range")
    try:
        number = float(value) if value else 0.0
    except OverflowError as exc:
        raise ValueError(f"{field} is outside its allowed finite range") from exc
    if not isfinite(number):
        raise ValueError(f"{field} is outside its allowed finite range")
    return number


def _horizon(kickoff, instant):
    if instant is None:
        return None
    remaining = datetime.fromisoformat(kickoff) - datetime.fromisoformat(instant)
    return (remaining.days * 86400 + remaining.seconds) * 1_000_000 + remaining.microseconds


def _availability(extracted_at_utc, available_at_utc, evidence):
    extracted = _time(extracted_at_utc, "extracted_at_utc", nullable=True)
    available = _time(available_at_utc, "available_at_utc", nullable=True)
    if available is not None:
        _text(evidence, "availability_evidence")
        if extracted is not None and extracted > available:
            raise ValueError("availability cannot precede extraction")
    elif evidence is not None:
        raise ValueError("availability evidence requires an availability timestamp")
    return {
        "extracted_at_utc": extracted, "available_at_utc": available, "availability_evidence": evidence,
    }


def _state(status, allowed, exclusion_reason):
    if status not in allowed:
        raise ValueError(f"unsupported status: {status!r}")
    if status == "excluded" or exclusion_reason is not None:
        _text(exclusion_reason, "exclusion_reason")


class PredictionLedger:
    """SQLite ledger with immutable logical records and serialized local writes."""

    def __init__(self, path=DEFAULT_LEDGER):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS records (
                    record_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK(kind IN ('prediction', 'market', 'result', 'settlement')),
                    prediction_id TEXT REFERENCES records(record_id),
                    content TEXT NOT NULL,
                    recorded_at_utc TEXT NOT NULL
                )
            """)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS records_kind_prediction ON records(kind, prediction_id)"
            )

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _append(self, kind, identity, content, *, prediction_id=None):
        record_id = sha256(_json([kind, identity]).encode("utf-8")).hexdigest()
        canonical = _json(content)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT content FROM records WHERE record_id = ?", (record_id,),
            ).fetchone()
            if existing is not None:
                if existing[0] != canonical:
                    raise ValueError(f"conflicting content for {kind} {record_id}")
                return record_id
            recorded = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            connection.execute(
                "INSERT INTO records VALUES (?, ?, ?, ?, ?)",
                (record_id, kind, prediction_id, canonical, recorded),
            )
        return record_id

    @staticmethod
    def _decode(row):
        record_id, kind, content, recorded = row
        return {**json.loads(content), f"{kind}_id": record_id, "recorded_at_utc": recorded}

    def get(self, kind, record_id):
        """Read one record by type and ID. Unknown IDs raise KeyError."""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT record_id, kind, content, recorded_at_utc FROM records "
                "WHERE kind = ? AND record_id = ?", (kind, record_id),
            ).fetchone()
        if row is None:
            raise KeyError(record_id)
        return self._decode(row)

    def records(self, kind, *, prediction_id=None):
        """Export one type, optionally limiting to records linked to a prediction."""
        if kind not in RECORD_TYPES:
            raise ValueError("unknown record type")
        if kind == "prediction" and prediction_id is not None:
            return [self.get("prediction", prediction_id)]
        if kind == "result" and prediction_id is not None:
            prediction = self.get("prediction", prediction_id)
            return [
                row for row in self.records("result")
                if all(row[field] == prediction[field] for field in ("source", "match_id", "is_synthetic"))
            ]
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT record_id, kind, content, recorded_at_utc FROM records "
                "WHERE kind = ? AND (? IS NULL OR prediction_id = ?) ORDER BY record_id",
                (kind, prediction_id, prediction_id),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def append_prediction(
        self, *, source, match_id, game_id, league_id, season_id, home_id, away_id,
        family, objective, period, mode, kickoff_at_utc, cutoff_at_utc, generated_at_utc,
        nominal_horizon_hours, versions, canonical_event=None, prediction_at_utc=None,
        persisted_at_utc=None, probability=None, calibrated_probability=None,
        distribution_ref=None, status="candidate", exclusion_reason=None, is_synthetic=False,
    ):
        """Write one sporting forecast. Emission and durable persistence are caller facts."""
        if mode not in {"reconstructed", "verifiable"} or type(is_synthetic) is not bool:
            raise ValueError("unsupported mode or synthetic flag")
        required, optional = set(REQUIRED_VERSIONS), set(OPTIONAL_VERSIONS)
        if (
            not isinstance(versions, Mapping) or not required.issubset(versions)
            or set(versions) - required - optional
        ):
            raise ValueError("invalid prediction version fields")
        version_data = {
            field: _text(versions.get(field), f"versions.{field}", nullable=field in optional)
            for field in (*REQUIRED_VERSIONS, *OPTIONAL_VERSIONS)
        }
        if mode == "reconstructed" and (version_data["backfill"] is None or prediction_at_utc is not None):
            raise ValueError("reconstruction requires a backfill and cannot have an emission")
        _state(status, {"candidate", "excluded"}, exclusion_reason)
        kickoff = _time(kickoff_at_utc, "kickoff_at_utc")
        cutoff = _time(cutoff_at_utc, "cutoff_at_utc")
        generated = _time(generated_at_utc, "generated_at_utc")
        emitted = _time(prediction_at_utc, "prediction_at_utc", nullable=True)
        persisted = _time(persisted_at_utc, "persisted_at_utc", nullable=True)
        if not cutoff < kickoff or generated < cutoff or (persisted is not None and persisted < generated):
            raise ValueError("invalid cutoff, generation or persistence order")
        if emitted is not None and (persisted is None or not persisted <= emitted < kickoff or status == "excluded"):
            raise ValueError("pre-match emission requires prior durable persistence and a valid candidate")
        raw = _number(probability, "probability", 0, 1)
        calibrated = _number(calibrated_probability, "calibrated_probability", 0, 1)
        if calibrated is not None and (raw is None or version_data["calibrator"] is None):
            raise ValueError("calibrated probability requires an original probability and calibrator version")
        if not isinstance(game_id, str) or not re.fullmatch("[0-9a-f]{12}", game_id):
            raise ValueError("game_id must be the archived 12-character hex hash")
        ids = {field: _id(value, field) for field, value in (
            ("match_id", match_id), ("league_id", league_id), ("season_id", season_id),
            ("home_id", home_id), ("away_id", away_id),
        )}
        if ids["home_id"] == ids["away_id"]:
            raise ValueError("home and away IDs must differ")
        identity = {
            **ids, "source": _text(source, "source"), "game_id": game_id,
            "family": _text(family, "family"), "objective": _text(objective, "objective"),
            "period": _text(period, "period"),
            "canonical_event": _text(canonical_event, "canonical_event", nullable=True),
            "mode": mode, "kickoff_at_utc": kickoff, "cutoff_at_utc": cutoff,
            "nominal_horizon_hours": _id(nominal_horizon_hours, "nominal_horizon_hours"),
            "versions": version_data, "is_synthetic": is_synthetic,
        }
        return self._append("prediction", identity, {
            **identity, "generated_at_utc": generated, "prediction_at_utc": emitted,
            "persisted_at_utc": persisted, "effective_cut_horizon_us": _horizon(kickoff, cutoff),
            "effective_emission_horizon_us": _horizon(kickoff, emitted),
            "probability": raw, "calibrated_probability": calibrated,
            "distribution_ref": _text(distribution_ref, "distribution_ref", nullable=True),
            "status": status, "exclusion_reason": exclusion_reason,
        })

    def append_market(
        self, prediction_id, *, provider, market_key, selection_key, observation_version,
        capture_ref=None, decimal_odds=None, extracted_at_utc=None, available_at_utc=None,
        availability_evidence=None, status="candidate", exclusion_reason=None,
    ):
        self.get("prediction", prediction_id)
        _state(status, {"candidate", "excluded", "pending", "missing"}, exclusion_reason)
        price = _number(decimal_odds, "decimal_odds", 1)
        if price is not None and (price <= 1 or capture_ref is None):
            raise ValueError("a decimal price requires a capture reference and odds greater than one")
        identity = {
            "prediction_id": prediction_id, "provider": _text(provider, "provider"),
            "market_key": _text(market_key, "market_key"), "selection_key": _text(selection_key, "selection_key"),
            "observation_version": _text(observation_version, "observation_version"),
            "capture_ref": _text(capture_ref, "capture_ref", nullable=True),
        }
        return self._append("market", identity, {
            **identity, **_availability(extracted_at_utc, available_at_utc, availability_evidence),
            "decimal_odds": price, "status": status, "exclusion_reason": exclusion_reason,
        }, prediction_id=prediction_id)

    def append_result(
        self, *, source, match_id, result_version, values=None, extracted_at_utc=None,
        available_at_utc=None, availability_evidence=None, status="final", is_synthetic=False,
    ):
        _state(status, {"final", "pending", "void", "missing"}, None)
        if type(is_synthetic) is not bool or (values is not None and not isinstance(values, dict)):
            raise ValueError("invalid result values or synthetic flag")
        if status == "final" and not values:
            raise ValueError("a final result requires sporting values")
        identity = {
            "source": _text(source, "source"), "match_id": _id(match_id, "match_id"),
            "result_version": _text(result_version, "result_version"), "is_synthetic": is_synthetic,
        }
        return self._append("result", identity, {
            **identity, **_availability(extracted_at_utc, available_at_utc, availability_evidence),
            "values": values, "status": status,
        })

    def append_settlement(
        self, prediction_id, *, settlement_version, status, result_id=None, market_id=None,
        outcome=None, exclusion_reason=None,
    ):
        forecast = self.get("prediction", prediction_id)
        _state(status, {"pending", "void", "missing", "excluded", "settled"}, exclusion_reason)
        if result_id is not None:
            result = self.get("result", result_id)
            if any(result[field] != forecast[field] for field in ("source", "match_id", "is_synthetic")):
                raise ValueError("settlement result belongs to a different match or provenance")
        if market_id is not None and self.get("market", market_id)["prediction_id"] != prediction_id:
            raise ValueError("settlement market belongs to a different prediction")
        if status == "settled":
            _text(outcome, "outcome")
            if result_id is None or result["status"] != "final":
                raise ValueError("a settled record requires a linked final result")
        elif outcome is not None:
            raise ValueError("only a settled record accepts an outcome")
        identity = {
            "prediction_id": prediction_id, "result_id": result_id, "market_id": market_id,
            "settlement_version": _text(settlement_version, "settlement_version"),
        }
        return self._append("settlement", identity, {
            **identity, "status": status, "outcome": outcome, "exclusion_reason": exclusion_reason,
        }, prediction_id=prediction_id)
