"""Local checks for Betano odds metadata. All provider and AWS calls are mocked."""

import hashlib
import os
import runpy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import awswrangler as wr
import boto3
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from pipe import odd_scrapper
from utils import s3_tool


class OddsMetadataTest(unittest.TestCase):
    def test_event_capture_keeps_legacy_fields_and_marks_completion(self):
        kickoff = pd.Timestamp("2026-11-29T00:15:00.123Z")
        event_id = 9007199254740993
        participants = [{"name": "Arsenal", "id": "101"}, {"name": "Chelsea", "id": "102"}]
        markets = [
            {"id": 1, "name": "Resultado del partido",
             "selections": [{"id": 11, "name": "1", "price": 1.8}]},
            {"id": 2, "name": "Goles totales más/menos",
             "selections": [{"id": 22, "name": "Más de 2.5", "price": 1.9}]},
        ]
        completed_tabs = []
        legacy_now = pd.Timestamp("2026-11-28T21:00:00").to_pydatetime()

        def fetch(url):
            second_tab = "bt=goals-tab" in url
            data = {
                "event": {
                    "id": event_id,
                    "startTime": kickoff.value // 1_000_000,
                    "participants": participants,
                    "markets": [markets[int(second_tab)]],
                },
                "nonBetBuilderTabs": [
                    {"type": "popular", "id": "popular-tab", "selected": not second_tab},
                    {"type": "goals", "id": "goals-tab", "selected": second_tab},
                ],
            }
            completed_tabs.append(pd.Timestamp.now(tz="UTC").as_unit("us"))
            return {"data": data}

        with patch.object(odd_scrapper, "betano_extract", side_effect=fetch), patch.object(odd_scrapper, "dt") as clock:
            clock.now.return_value = legacy_now
            result = odd_scrapper.bet_finder("https://example.invalid/match")

        self.assertEqual(len(completed_tabs), 2)
        self.assertEqual(result["event_id"].tolist(), [event_id, event_id])
        self.assertEqual(result["kickoff_at_utc"].tolist(), [kickoff, kickoff])
        self.assertEqual(str(result["kickoff_at_utc"].dtype), "datetime64[us, UTC]")
        self.assertEqual(str(result["extracted_at_utc"].dtype), "datetime64[us, UTC]")
        self.assertEqual(result["extracted_at_utc"].nunique(), 1)
        self.assertGreaterEqual(result["extracted_at_utc"].iloc[0], completed_tabs[-1])
        self.assertEqual(result["Timestamp"].tolist(), [legacy_now, legacy_now])
        self.assertEqual(result["date"].tolist(), [kickoff.date(), kickoff.date()])
        self.assertEqual(result[["market", "bet_name", "odd"]].values.tolist(), [
            ["resultado del partido", "1", 1.8],
            ["goles totales mas/menos", "mas de 2.5", 1.9],
        ])

    def test_parquet_keeps_columns_and_metadata_types_for_empty_leagues(self):
        kickoff = pd.Timestamp("2026-11-29T00:15:00.123Z")
        extracted = pd.Timestamp("2026-11-28T23:55:00.987654Z")
        event_id = 9007199254740993
        rows = [{
            "Home": "arsenal", "Away": "chelsea", "date": kickoff.date(),
            "market": "resultado del partido", "bet_name": "1", "odd": 2,
            "Timestamp": pd.Timestamp("2026-11-28T20:54:00"),
            "home_betano_id": "101", "away_betano_id": "102",
        }]
        populated = odd_scrapper._odds_frame(rows, event_id, kickoff, extracted)
        empty = odd_scrapper._odds_frame([])
        catalog = pd.DataFrame([
            {"league_id": league, "team_id": team_id, "team_name": name}
            for league in (17, 8, 23, 35, 34, 37, 38, 18)
            for team_id, name in ((42, "arsenal"), (38, "chelsea"))
        ])

        def scrape(url):
            return populated.copy() if "premier-league" in url else empty.copy()

        original_directory = Path.cwd()
        with TemporaryDirectory() as working_directory:
            try:
                os.chdir(working_directory)
                with patch.object(boto3, "Session"), patch.object(wr.athena, "read_sql_query", return_value=catalog), patch.object(odd_scrapper, "main", side_effect=scrape), patch.object(s3_tool, "upload_to_s3", return_value="mock-key") as upload, patch("time.sleep"):
                    runpy.run_module("pipe.odds", run_name="__main__")

                runs = list(Path("data/odds_check").iterdir())
                self.assertEqual(len(runs), 1)
                files = list(runs[0].glob("*.parquet"))
                self.assertEqual(len(files), 8)
                self.assertEqual(upload.call_count, 8)
                self.assertTrue(all(call.args[0] == "processed/betano/odds" and call.args[1].is_file()
                                    for call in upload.call_args_list))
                path = next(path for path in files if path.name.startswith("Premier League"))
                schema = pq.read_schema(path).remove_metadata()
                self.assertEqual(schema.names, [
                    "game_id", "date", "market", "bet_name", "odd", "Timestamp",
                    "home_betano_id", "away_betano_id", "event_id", "kickoff_at_utc",
                    "extracted_at_utc", "run_id",
                ])
                self.assertEqual(schema.field("Timestamp").type, pa.timestamp("us"))
                self.assertEqual(schema.field("event_id").type, pa.int64())
                for column in ("kickoff_at_utc", "extracted_at_utc"):
                    self.assertEqual(schema.field(column).type, pa.timestamp("us", tz="UTC"))
                for file in files:
                    actual_schema = pq.read_schema(file)
                    self.assertEqual(actual_schema.names, schema.names)
                    for column in ("event_id", "kickoff_at_utc", "extracted_at_utc", "run_id"):
                        self.assertEqual(actual_schema.field(column).type, schema.field(column).type)
                expected_id = hashlib.md5(b"arsenal_chelsea_2026-11-29").hexdigest()[:12]
                quote = pd.read_parquet(path).iloc[0]
                self.assertEqual(quote["game_id"], expected_id)
                self.assertEqual(quote["event_id"], event_id)
                self.assertEqual(quote["kickoff_at_utc"], kickoff)
                self.assertEqual(quote["extracted_at_utc"], extracted)
                self.assertEqual(quote["run_id"], runs[0].name)
                self.assertEqual(quote["home_betano_id"], "101")
                self.assertEqual(quote["away_betano_id"], "102")
            finally:
                os.chdir(original_directory)


if __name__ == "__main__":
    unittest.main()
