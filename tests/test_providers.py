import json
import tempfile
import unittest
from pathlib import Path

from ticket_plan.providers import JsonTimetableProvider, TimetableDataError


ROOT = Path(__file__).resolve().parents[1]


class JsonTimetableProviderTests(unittest.TestCase):
    def test_loads_sample_and_cross_midnight_times(self) -> None:
        services = JsonTimetableProvider(
            ROOT / "tests/fixtures/sample_timetable.json"
        ).load()
        self.assertEqual(7, len(services))
        overnight = next(item for item in services if item.train_no == "K901")
        self.assertEqual("2026-09-21T00:30:00", overnight.stops[-1].arrival.isoformat())

    def test_rejects_non_monotonic_service(self) -> None:
        document = {
            "services": [
                {
                    "train_no": "G1",
                    "service_date": "2026-09-20",
                    "stops": [
                        {"station": "A", "arrival": None, "departure": "10:00"},
                        {"station": "B", "arrival": "09:00", "departure": None},
                    ],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaisesRegex(TimetableDataError, "not monotonic"):
                JsonTimetableProvider(path).load()

    def test_rejects_duplicate_service_key(self) -> None:
        service = {
            "train_no": "G1",
            "service_date": "2026-09-20",
            "stops": [
                {"station": "A", "arrival": None, "departure": "08:00"},
                {"station": "B", "arrival": "09:00", "departure": None},
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.json"
            path.write_text(json.dumps({"services": [service, service]}), encoding="utf-8")
            with self.assertRaisesRegex(TimetableDataError, "duplicate service"):
                JsonTimetableProvider(path).load()


if __name__ == "__main__":
    unittest.main()
