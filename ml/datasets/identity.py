"""Identity and observation times for local v2 sports data."""

from datetime import date, datetime
from numbers import Integral
from re import fullmatch

import pandas as pd

from pipe.cleaning import clean_fixtures


MATCH_KEY = ["source", "match_id"]
CONTEXT = ["league_id", "season_id", "home_id", "away_id"]
LEGACY_KEY = ["run_id", "game_id", "matching_date", *CONTEXT]
DEFAULT_HISTORICAL_RESULT_DELAY_HOURS = 48


def kickoff_from_unix(value: int, *, source: str) -> pd.Timestamp:
    """Convert the provider's integer epoch to a UTC kickoff."""
    if not isinstance(value, Integral) or isinstance(value, bool):
        raise ValueError("kickoff epoch must be an integer")
    units = {"sofascore": "s", "betano": "ms"}
    if source not in units:
        raise ValueError("unknown kickoff source")
    return pd.to_datetime(value, unit=units[source], utc=True)


def _utc(value, field: str, *, nullable: bool = False):
    if pd.isna(value) and nullable:
        return pd.NaT
    if not isinstance(value, (str, datetime)):
        raise ValueError(f"{field} requires a timestamp with an explicit zone")
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tz is None:
        raise ValueError(f"{field} requires a timestamp with an explicit zone")
    return stamp.tz_convert("UTC")


def _timestamps(values, field: str, *, nullable: bool = False):
    stamps = [_utc(value, field, nullable=nullable) for value in values]
    if any(not pd.isna(stamp) and stamp.nanosecond for stamp in stamps):
        raise ValueError(f"{field} exceeds microsecond precision")
    return pd.array(
        stamps, dtype="datetime64[us, UTC]",
    )


def _text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} requires nonempty text")
    return value


def _ids(frame: pd.DataFrame, columns: list[str]) -> None:
    for column in columns:
        values = frame[column]
        if not values.map(
            lambda value: (
                isinstance(value, Integral) and not isinstance(value, bool)
            ) or (isinstance(value, str) and fullmatch(r"[0-9]+", value) is not None)
        ).all():
            raise ValueError(f"{column} requires integral IDs")
        frame[column] = values.astype("int64")
        if frame[column].le(0).any():
            raise ValueError(f"{column} requires positive IDs")


def _recover_legacy(processed: pd.DataFrame, raw: pd.DataFrame) -> pd.DataFrame:
    if len(processed["run_id"].unique()) != 1 or set(raw["run_id"]) != set(processed["run_id"]):
        raise ValueError("legacy recovery requires raw from the same single run")
    raw = raw.copy()
    _ids(raw, ["match_id", *CONTEXT])
    raw["extracted_at_utc"] = _timestamps(raw["extracted_at_utc"], "raw extracted_at_utc")
    raw = clean_fixtures(raw).rename(columns={
        "start_time": "matching_date",
        "kickoff_at_utc": "_raw_kickoff",
        "extracted_at_utc": "_raw_extracted",
    })
    if raw["match_id"].duplicated().any() or raw.duplicated(LEGACY_KEY).any():
        raise ValueError("ambiguous raw identity in legacy recovery")
    joined = processed.merge(
        raw[[*LEGACY_KEY, "match_id", "_raw_kickoff", "_raw_extracted"]],
        on=LEGACY_KEY, how="left", validate="one_to_one",
    )
    if joined["match_id"].isna().any():
        raise ValueError("missing raw correspondence in legacy recovery")
    for field in ("kickoff", "extracted"):
        column = f"{field}_at_utc"
        expected = joined.pop(f"_raw_{field}")
        if column in joined:
            actual = _timestamps(joined[column], column)
            if (actual != expected).any():
                raise ValueError(f"legacy {column} disagrees with raw")
        joined[column] = expected
    return joined


def sofascore_observations(
    frame: pd.DataFrame, *, kind: str, provenance: str, data_version: str,
    raw: pd.DataFrame | None = None, raw_provenance: str | None = None,
) -> pd.DataFrame:
    """Adapt one processed file. A results input represents finished matches."""
    if kind not in {"fixture", "result"}:
        raise ValueError("kind must be fixture or result")
    _text(provenance, "provenance")
    _text(data_version, "data_version")
    observations = frame.copy()
    observations["matching_date"] = observations["start_time"]
    if not observations["matching_date"].map(lambda value: type(value) is date).all():
        raise ValueError("start_time must be the processed UTC calendar date")
    for column in ("run_id", "game_id"):
        observations[column].map(lambda value: _text(value, column))
    if not observations["game_id"].str.fullmatch(r"[0-9a-f]{12}").all():
        raise ValueError("game_id must be the archived 12-character hex hash")
    _ids(observations, CONTEXT)
    needs_recovery = "match_id" not in observations or observations["match_id"].isna().all()
    if needs_recovery:
        observations = observations.drop(columns="match_id", errors="ignore")
        if observations.empty:
            observations["match_id"] = pd.Series(dtype="int64")
        else:
            if raw is None:
                raise ValueError("legacy recovery requires the matching raw file")
            _text(raw_provenance, "raw_provenance")
            observations = _recover_legacy(observations, raw)
    _ids(observations, ["match_id"])
    for field in ("kickoff_at_utc", "extracted_at_utc"):
        observations[field] = _timestamps(observations[field], field)
    if not observations["matching_date"].eq(observations["kickoff_at_utc"].dt.date).all():
        raise ValueError("matching_date disagrees with UTC kickoff date")
    if observations["home_id"].eq(observations["away_id"]).any():
        raise ValueError("home and away IDs must differ")
    if kind == "result" and (
        observations[["home_score", "away_score"]].isna().any().any()
        or observations["kickoff_at_utc"].ge(observations["extracted_at_utc"]).any()
    ):
        raise ValueError("results require a finished score and extraction after kickoff")
    observations["source"] = "sofascore"
    observations["kind"] = kind
    observations["provenance"] = provenance
    observations["data_version"] = data_version
    observations["raw_provenance"] = raw_provenance
    return _validate_availability(observations)


def _validate_availability(frame: pd.DataFrame) -> pd.DataFrame:
    field = "available_at_utc"
    frame[field] = _timestamps(frame.get(field, [pd.NaT] * len(frame)), field, nullable=True)
    if "availability_evidence" not in frame:
        frame["availability_evidence"] = None
    observed = frame[field].notna()
    frame.loc[observed, "availability_evidence"].map(
        lambda value: _text(value, "availability_evidence")
    )
    if frame[field].lt(frame["extracted_at_utc"]).any():
        raise ValueError("availability cannot precede extraction")
    return frame


def betano_timestamps(frame: pd.DataFrame) -> pd.DataFrame:
    """Validate optional UTC fields and preserve the archived naive Timestamp."""
    result = frame.copy()
    for value in result["Timestamp"]:
        if not pd.isna(value) and (
            not isinstance(value, datetime) or pd.Timestamp(value).tz is not None
        ):
            raise ValueError("Betano Timestamp must be a naive timestamp")
    for field in ("kickoff_at_utc", "extracted_at_utc"):
        result[field] = _timestamps(
            result.get(field, [pd.NaT] * len(result)), field, nullable=True,
        )
    result = _validate_availability(result)
    if (result["available_at_utc"].notna() & result["extracted_at_utc"].isna()).any():
        raise ValueError("verified Betano availability requires UTC extraction")
    return result


def integration_history(observations: pd.DataFrame) -> pd.DataFrame:
    """Retain every identity/schedule observation and reject conflicting aliases."""
    links = observations[[
        *MATCH_KEY, *CONTEXT, "game_id", "matching_date", "kickoff_at_utc",
        "kind", "run_id", "extracted_at_utc", "available_at_utc",
        "availability_evidence", "provenance", "raw_provenance", "data_version",
    ]].drop_duplicates()
    if links[[*MATCH_KEY, *CONTEXT]].drop_duplicates().duplicated(MATCH_KEY).any():
        raise ValueError("conflicting league, season or teams for stable match identity")
    aliases = links[[*MATCH_KEY, "game_id", "matching_date"]].drop_duplicates()
    if aliases.duplicated(["source", "game_id"]).any():
        raise ValueError("game_id collision or ambiguous matching day")
    return links


def schedule_change(previous: pd.Series, current: pd.Series) -> str:
    """Compare two observations of a match, independently of the hash."""
    if tuple(previous[MATCH_KEY]) != tuple(current[MATCH_KEY]):
        raise ValueError("schedule comparison requires the same stable match")
    if previous["matching_date"] != current["matching_date"]:
        return "date"
    if previous["kickoff_at_utc"] != current["kickoff_at_utc"]:
        return "time"
    return "unchanged"


def historical_result_delay(hours: int) -> pd.Timedelta:
    """Validate the reconstruction assumption shared by all temporal filters."""
    if not isinstance(hours, Integral) or isinstance(hours, bool) or hours < 0:
        raise ValueError("historical_result_delay_hours must be a nonnegative integer")
    return pd.Timedelta(hours=int(hours))


def latest_observations(candidates: pd.DataFrame) -> pd.DataFrame:
    """Resolve a preselected set of versions, without asserting availability."""
    integration_history(candidates)
    candidates = candidates.drop_duplicates()
    version_key = [*MATCH_KEY, "kind"]
    if candidates.duplicated([*version_key, "extracted_at_utc"]).any():
        raise ValueError("incompatible or indistinguishable versions at the same extraction time")
    if candidates.duplicated([*version_key, "run_id", "data_version", "provenance"]).any():
        raise ValueError("incompatible observations for one file version")
    if candidates.duplicated([*MATCH_KEY, "run_id", "extracted_at_utc"]).any():
        raise ValueError("fixture and result coexist in the same source snapshot")
    # A finished result closes every fixture alias, including newer stale fixtures.
    return candidates.sort_values(
        ["kind", "extracted_at_utc"],
        key=lambda values: values.eq("result") if values.name == "kind" else values,
    ).drop_duplicates(MATCH_KEY, keep="last")


def resolve_as_of(
    observations: pd.DataFrame, *, cutoff_at_utc, mode: str,
    backfill_version: str | None = None,
    historical_result_delay_hours: int = DEFAULT_HISTORICAL_RESULT_DELAY_HOURS,
) -> pd.DataFrame:
    """Resolve eligible sports observations. Supply frames from the adapter."""
    cutoff = _utc(cutoff_at_utc, "cutoff_at_utc")
    if mode == "verifiable":
        if backfill_version is not None:
            raise ValueError("backfill_version applies only to reconstructed mode")
        candidates = observations.loc[observations["available_at_utc"].le(cutoff)]
    elif mode == "reconstructed":
        _text(backfill_version, "backfill_version")
        delay = historical_result_delay(historical_result_delay_hours)
        snapshot_ids = observations.get("backfill_version", observations["data_version"])
        snapshot = snapshot_ids.eq(backfill_version)
        if not snapshot.any() and not observations.empty:
            raise ValueError("backfill_version was not found in observations")
        candidates = observations.loc[snapshot & observations["kind"].eq("result")]
    else:
        raise ValueError("mode must be reconstructed or verifiable")

    selected = latest_observations(candidates)
    if mode == "reconstructed":
        limit = cutoff - delay
        selected = selected.loc[selected["kickoff_at_utc"].lt(limit)]
    else:
        selected = selected.loc[
            selected["kind"].eq("result") | selected["kickoff_at_utc"].gt(cutoff)
        ]
    return selected.assign(
        mode=mode, cutoff_at_utc=cutoff, backfill_version=backfill_version,
        historical_result_delay_hours=(
            historical_result_delay_hours if mode == "reconstructed" else None
        ),
    ).reset_index(drop=True)
