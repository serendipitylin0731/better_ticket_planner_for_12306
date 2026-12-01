from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
import urllib.error
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

from ticket_plan.gtfs import (
    GtfsDataError,
    GtfsTimetableProvider,
    download_latest,
    validate_gtfs_zip,
)
from ticket_plan.gtfs_cli import run
from ticket_plan.providers import JsonTimetableProvider


def _csv_text(fieldnames: list[str], rows: list[dict[str, str]]) -> str:
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def _write_fixture(path: Path) -> None:
    files = {
        "stops.txt": _csv_text(
            ["stop_id", "stop_name"],
            [
                {"stop_id": "A", "stop_name": "北京南"},
                {"stop_id": "B", "stop_name": "南京南"},
                {"stop_id": "C", "stop_name": "上海虹桥"},
            ],
        ),
        "calendar.txt": _csv_text(
            [
                "service_id",
                "monday",
                "tuesday",
                "wednesday",
                "thursday",
                "friday",
                "saturday",
                "sunday",
                "start_date",
                "end_date",
            ],
            [
                {
                    "service_id": "weekday",
                    "monday": "1",
                    "tuesday": "1",
                    "wednesday": "1",
                    "thursday": "1",
                    "friday": "1",
                    "saturday": "0",
                    "sunday": "0",
                    "start_date": "20260901",
                    "end_date": "20261031",
                },
                {
                    "service_id": "weekend",
                    "monday": "0",
                    "tuesday": "0",
                    "wednesday": "0",
                    "thursday": "0",
                    "friday": "0",
                    "saturday": "1",
                    "sunday": "1",
                    "start_date": "20260901",
                    "end_date": "20261031",
                },
            ],
        ),
        "calendar_dates.txt": _csv_text(
            ["service_id", "date", "exception_type"],
            [{"service_id": "extra", "date": "20260921", "exception_type": "1"}],
        ),
        "trips.txt": _csv_text(
            ["route_id", "service_id", "trip_id", "trip_short_name", "trip_headsign"],
            [
                {
                    "route_id": "高速",
                    "service_id": "weekday",
                    "trip_id": "trip-g1",
                    "trip_short_name": "G1",
                    "trip_headsign": "上海虹桥",
                },
                {
                    "route_id": "高速",
                    "service_id": "extra",
                    "trip_id": "trip-g1b",
                    "trip_short_name": "G1",
                    "trip_headsign": "北京南",
                },
                {
                    "route_id": "线路",
                    "service_id": "weekday",
                    "trip_id": "line-trip",
                    "trip_short_name": "京沪高速铁路 (全线)",
                    "trip_headsign": "",
                },
                {
                    "route_id": "快速",
                    "service_id": "weekend",
                    "trip_id": "trip-k2",
                    "trip_short_name": "K2",
                    "trip_headsign": "上海虹桥",
                },
            ],
        ),
        "stop_times.txt": _csv_text(
            ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"],
            [
                {
                    "trip_id": "trip-g1",
                    "arrival_time": "23:50:00",
                    "departure_time": "23:50:00",
                    "stop_id": "A",
                    "stop_sequence": "1",
                },
                {
                    "trip_id": "trip-g1",
                    "arrival_time": "24:50:00",
                    "departure_time": "24:55:00",
                    "stop_id": "B",
                    "stop_sequence": "2",
                },
                {
                    "trip_id": "trip-g1",
                    "arrival_time": "26:00:00",
                    "departure_time": "",
                    "stop_id": "C",
                    "stop_sequence": "3",
                },
                {
                    "trip_id": "trip-g1b",
                    "arrival_time": "",
                    "departure_time": "08:00:00",
                    "stop_id": "C",
                    "stop_sequence": "1",
                },
                {
                    "trip_id": "trip-g1b",
                    "arrival_time": "12:00:00",
                    "departure_time": "",
                    "stop_id": "A",
                    "stop_sequence": "2",
                },
                {
                    "trip_id": "line-trip",
                    "arrival_time": "00:00:00",
                    "departure_time": "00:00:00",
                    "stop_id": "A",
                    "stop_sequence": "1",
                },
                {
                    "trip_id": "line-trip",
                    "arrival_time": "00:01:00",
                    "departure_time": "00:01:00",
                    "stop_id": "C",
                    "stop_sequence": "2",
                },
                {
                    "trip_id": "trip-k2",
                    "arrival_time": "10:00:00",
                    "departure_time": "10:00:00",
                    "stop_id": "A",
                    "stop_sequence": "1",
                },
                {
                    "trip_id": "trip-k2",
                    "arrival_time": "11:00:00",
                    "departure_time": "11:00:00",
                    "stop_id": "C",
                    "stop_sequence": "2",
                },
            ],
        ),
    }
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename, content in files.items():
            archive.writestr(filename, content)


class GtfsProviderTests(unittest.TestCase):
    def test_filters_calendar_and_synthetic_trips_and_parses_cross_midnight(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "fixture.zip"
            _write_fixture(archive)
            provider = GtfsTimetableProvider(
                archive, service_date=date(2026, 9, 21)
            )

            services = provider.load()

        self.assertEqual([service.train_no for service in services], ["G1", "G1 [trip-g1b]"])
        self.assertEqual(services[0].stops[1].arrival.isoformat(), "2026-09-22T00:50:00")
        self.assertEqual(services[0].stops[-1].arrival.isoformat(), "2026-09-22T02:00:00")
        self.assertEqual(provider.metadata["synthetic_line_trip_count"], 1)
        self.assertEqual(provider.metadata["inactive_trip_count"], 1)
        self.assertEqual(provider.metadata["renamed_duplicate_count"], 1)

    def test_rejects_unsafe_member_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "unsafe.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("stops.txt", "stop_id,stop_name\nA,甲\n")
                archive.writestr("trips.txt", "trip_id,service_id\nT,S\n")
                archive.writestr(
                    "stop_times.txt",
                    "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n",
                )
                archive.writestr("../outside.txt", "bad")
            with self.assertRaisesRegex(GtfsDataError, "不安全路径"):
                validate_gtfs_zip(archive_path)

    def test_ignores_large_unused_shapes_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "with-shapes.zip"
            _write_fixture(archive_path)
            with zipfile.ZipFile(archive_path, "a", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("shapes.txt", b"x" * 100_001)
            with patch("ticket_plan.gtfs.MAX_MEMBER_BYTES", 100_000):
                validate_gtfs_zip(archive_path)
                services = GtfsTimetableProvider(
                    archive_path, service_date=date(2026, 9, 21)
                ).load()
            self.assertEqual(2, len(services))

    def test_skips_trip_with_reversed_stop_times(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "reversed-times.zip"
            _write_fixture(archive_path)
            with zipfile.ZipFile(archive_path) as archive:
                files = {name: archive.read(name) for name in archive.namelist()}
            files["stop_times.txt"] = files["stop_times.txt"].replace(
                b"24:50:00,24:55:00", b"47:53:00,24:55:00"
            )
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for name, content in files.items():
                    archive.writestr(name, content)

            provider = GtfsTimetableProvider(archive_path, service_date=date(2026, 9, 21))
            services = provider.load()

        self.assertEqual([service.train_no for service in services], ["G1"])
        self.assertEqual(provider.metadata["invalid_trip_count"], 1)

    def test_cli_writes_normalized_json_loadable_by_existing_provider(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "fixture.zip"
            output = root / "normalized.json"
            _write_fixture(archive)

            status = run(
                [
                    "--input",
                    str(archive),
                    "--date",
                    "2026-09-21",
                    "--output",
                    str(output),
                ]
            )
            services = JsonTimetableProvider(output).load()
            metadata = json.loads(output.read_text(encoding="utf-8"))["metadata"]

        self.assertEqual(status, 0)
        self.assertEqual(len(services), 2)
        self.assertEqual(metadata["source"], "community static GTFS")
        self.assertEqual(len(metadata["source_sha256"]), 64)
        self.assertIn("CC BY 4.0", metadata["license_notice"])

    def test_download_failure_uses_only_valid_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "cached.zip"
            _write_fixture(cache)
            with patch(
                "ticket_plan.gtfs.urllib.request.urlopen",
                side_effect=urllib.error.URLError("offline"),
            ):
                result = download_latest(cache)

        self.assertTrue(result.from_cache)
        self.assertEqual(result.path, cache)


if __name__ == "__main__":
    unittest.main()
