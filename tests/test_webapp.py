import json
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import date, datetime
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ticket_plan.webapp import (
    CommunityDataService,
    CommunityDataUpdater,
    DatasetRepository,
    LiveDataService,
    LivePlanningJob,
    PlanningService,
    UNSEEN_PRIORITY_STALL_SECONDS,
    WebInputError,
    _handler_class,
    build_parser,
    create_server,
)
from ticket_plan.rail12306 import parse_station_names
from ticket_plan.models import Stop, TrainService
from ticket_plan.providers import timetable_document


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "tests/fixtures"


class DatasetRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository = DatasetRepository(DATA_DIR)

    def test_lists_and_loads_sample_dataset(self) -> None:
        self.assertIn("sample_timetable.json", self.repository.names())
        snapshot = self.repository.load("sample_timetable.json")
        self.assertEqual(7, len(snapshot.services))
        self.assertEqual(("甲城东站", "甲城站"), snapshot.groups["甲城"])

    def test_rejects_path_traversal(self) -> None:
        with self.assertRaisesRegex(WebInputError, "名称无效"):
            self.repository.load("../DESIGN.md")

    def test_cache_reuses_unchanged_snapshot(self) -> None:
        first = self.repository.load("sample_timetable.json")
        second = self.repository.load("sample_timetable.json")
        self.assertIs(first, second)

    def test_runtime_data_directory_has_no_fictional_sample(self) -> None:
        self.assertNotIn(
            "sample_timetable.json", DatasetRepository(ROOT / "data").names()
        )


class PlanningServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = PlanningService(DatasetRepository(DATA_DIR))

    def test_unseen_train_priority_waits_one_minute(self) -> None:
        self.assertEqual(60, UNSEEN_PRIORITY_STALL_SECONDS)

    def payload(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "dataset": "sample_timetable.json",
            "date": "2026-09-20",
            "origins": ["甲城站", "甲城东站"],
            "destinations": ["乙城站", "乙城东站"],
            "max_transfers": 1,
            "train_types": ["G", "D", "C", "Z", "T", "K", "OTHER"],
            "min_transfer": 15,
            "max_transfer": 360,
        }
        payload.update(overrides)
        return payload

    def test_plans_and_serializes_journey_legs(self) -> None:
        result = self.service.plan(self.payload())
        self.assertGreater(result["count"], 0)
        journeys = result["journeys"]
        transferred = next(
            item
            for item in journeys
            if [leg["train_no"] for leg in item["legs"]] == ["D200", "G201"]
        )
        self.assertEqual(20, transferred["legs"][1]["wait_minutes"])
        for journey in journeys:
            for option in (*journey["origin_options"], *journey["destination_options"]):
                self.assertEqual({"station", "time"}, set(option))

    def test_live_result_filter_uses_selected_prefix_rules(self) -> None:
        stops = (
            Stop("甲城站", None, datetime(2026, 9, 20, 8)),
            Stop("乙城站", datetime(2026, 9, 20, 9), None),
        )
        services = (
            TrainService("X1", date(2026, 9, 20), stops),
            TrainService("Q1", date(2026, 9, 20), stops),
        )
        payload = self.payload(
            origins=["甲城站"], destinations=["乙城站"], max_transfers=0,
            train_types=["OTHER"], train_type_mode="new",
        )
        result = self.service._plan_services(payload, services, allow_missing=False)
        self.assertEqual(
            [["Q1"]],
            [[leg["train_no"] for leg in item["legs"]] for item in result["journeys"]],
        )
        payload["train_type_mode"] = "old"
        result = self.service._plan_services(payload, services, allow_missing=False)
        self.assertEqual({"X1", "Q1"}, {item["legs"][0]["train_no"] for item in result["journeys"]})

    def test_plans_through_unordered_origin_and_destination_groups(self) -> None:
        result = self.service.plan(
            self.payload(
                origin_groups=[["甲城东站"], ["甲城站"]],
                destination_groups=[["乙城东站"], ["中转站"]],
                max_transfers=0,
            )
        )
        self.assertEqual(
            [["G100"]],
            [[leg["train_no"] for leg in journey["legs"]] for journey in result["journeys"]],
        )
        self.assertEqual(
            ["A1", "B2"],
            [group["label"] for group in result["journeys"][0]["waypoint_groups"]],
        )
        self.assertEqual(
            ["origin", "destination"],
            [group["kind"] for group in result["journeys"][0]["waypoint_groups"]],
        )
        self.assertEqual("A2", result["journeys"][0]["origin_group_label"])
        self.assertEqual("B1", result["journeys"][0]["destination_group_label"])

    def test_explicit_single_waypoint_uses_unnumbered_a_p_b_labels(self) -> None:
        result = self.service.plan(
            self.payload(
                origin_groups=[["甲城站"]],
                waypoint_groups=[["甲城东站", "中转站"]],
                destination_groups=[["乙城东站"]],
                max_transfers=0,
            )
        )

        journey = next(
            item for item in result["journeys"]
            if [leg["train_no"] for leg in item["legs"]] == ["G100"]
        )
        self.assertEqual("A", journey["origin_group_label"])
        self.assertEqual("B", journey["destination_group_label"])
        self.assertEqual(["P"], [group["label"] for group in journey["waypoint_groups"]])
        self.assertEqual(
            {"甲城东站", "中转站"},
            set(result["waypoint_groups"][0]),
        )

    def test_serializes_all_optional_waypoints_on_the_same_train(self) -> None:
        result = self.service.plan(
            self.payload(
                origin_groups=[["甲城站"]],
                destination_groups=[
                    ["甲城东站", "中转站"],
                    ["乙城东站"],
                ],
                max_transfers=0,
            )
        )
        journey = next(
            item
            for item in result["journeys"]
            if [leg["train_no"] for leg in item["legs"]] == ["G100"]
        )
        self.assertEqual(
            ["甲城东站", "中转站"],
            [item["station"] for item in journey["waypoint_groups"][0]["options"]],
        )

    def test_rejects_when_every_selected_origin_is_unavailable(self) -> None:
        with self.assertRaisesRegex(WebInputError, "没有可用的已选出发站"):
            self.service.plan(self.payload(origins=["火星站"]))

    def test_rejects_when_every_selected_destination_is_unavailable(self) -> None:
        with self.assertRaisesRegex(WebInputError, "没有可用的已选到达站"):
            self.service.plan(self.payload(destinations=["火星站"]))

    def test_ignores_individually_unavailable_selected_endpoints(self) -> None:
        result = self.service.plan(
            self.payload(
                origins=["甲城站", "火星始发站"],
                destinations=["乙城站", "火星到达站"],
            )
        )

        self.assertGreater(result["count"], 0)

    def test_rejects_overlapping_endpoints(self) -> None:
        with self.assertRaisesRegex(WebInputError, "overlap"):
            self.service.plan(
                self.payload(origins=["甲城站"], destinations=["甲城站"])
            )

    def test_community_snapshot_is_not_shifted_to_another_date(self) -> None:
        source = DatasetRepository(DATA_DIR).load("sample_timetable.json")
        document = timetable_document(
            source.services,
            metadata={"source": "community static GTFS"},
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "community-gtfs-latest.json"
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            service = PlanningService(DatasetRepository(directory))
            with self.assertRaisesRegex(WebInputError, "所选乘车日期没有可用"):
                service.plan(
                    self.payload(
                        dataset=path.name,
                        date="2026-09-22",
                        max_transfers=0,
                    )
                )

    def test_live_job_publishes_current_best_results(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services

        class FakeLiveData:
            def sync(self, payload: object, *, progress_callback: object, should_stop: object, should_prioritize_unseen: object) -> dict[str, object]:
                for index in range(1, len(services) + 1):
                    progress_callback(services[:index])
                return {
                    "dataset": "live-result.json",
                    "service_count": len(services),
                }

        service = PlanningService(DatasetRepository(DATA_DIR), FakeLiveData())
        started = service.start_live_job(self.payload())
        deadline = time.monotonic() + 2
        job = service.live_job(started["job_id"])
        while job["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
            job = service.live_job(started["job_id"])

        self.assertEqual("complete", job["state"])
        self.assertEqual(len(services), job["service_count"])
        self.assertGreater(job["result"]["count"], 0)
        self.assertLessEqual(job["result"]["count"], 50)
        self.assertGreater(job["version"], 0)

    def test_live_job_coalesces_fast_updates_and_flushes_final_result(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services

        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                class FakeLiveData:
                    def sync(self, payload: object, *, progress_callback: object, should_stop: object, should_prioritize_unseen: object) -> dict[str, object]:
                        for index in range(1, len(services) + 1):
                            progress_callback(services[:index])
                        return {"stopped": stopped, "service_count": len(services)}

                service = PlanningService(DatasetRepository(DATA_DIR), FakeLiveData())
                job = LivePlanningJob("test", self.payload())
                with patch("ticket_plan.webapp.time_module.monotonic", return_value=100.0):
                    with patch.object(service, "_plan_services", wraps=service._plan_services) as planned:
                        service._run_live_job(job)
                self.assertEqual(2, planned.call_count)
                self.assertEqual("stopped" if stopped else "complete", job.state)
                self.assertEqual(len(services), job.service_count)
                self.assertEqual(
                    service._plan_services(self.payload(), services, allow_missing=True),
                    job.result,
                )

    def test_live_job_replans_each_slow_update(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services
        clock = [100.0]

        class FakeLiveData:
            def sync(self, payload: object, *, progress_callback: object, should_stop: object, should_prioritize_unseen: object) -> dict[str, object]:
                for index in range(1, len(services) + 1):
                    clock[0] += 1.0
                    progress_callback(services[:index])
                return {"service_count": len(services)}

        service = PlanningService(DatasetRepository(DATA_DIR), FakeLiveData())
        job = LivePlanningJob("test", self.payload())
        with patch("ticket_plan.webapp.time_module.monotonic", side_effect=lambda: clock[0]):
            with patch.object(service, "_plan_services", wraps=service._plan_services) as planned:
                service._run_live_job(job)
        self.assertEqual(len(services), planned.call_count)
        self.assertEqual("complete", job.state)

    def test_live_job_can_stop_and_keep_partial_results(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services

        class FakeLiveData:
            def sync(self, payload: object, *, progress_callback: object, should_stop: object, should_prioritize_unseen: object) -> dict[str, object]:
                progress_callback(services)
                while not should_stop():
                    time.sleep(0.005)
                return {"stopped": True, "service_count": len(services), "services": services}

        service = PlanningService(DatasetRepository(DATA_DIR), FakeLiveData())
        started = service.start_live_job(self.payload())
        deadline = time.monotonic() + 2
        job = service.live_job(started["job_id"])
        while job["version"] == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
            job = service.live_job(started["job_id"])
        service.stop_live_job(started["job_id"])
        while job["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
            job = service.live_job(started["job_id"])

        self.assertEqual("stopped", job["state"])
        self.assertGreater(job["result"]["count"], 0)


class LiveDataValidationTests(unittest.TestCase):
    def test_static_advice_reads_selected_dates_gtfs_calendar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / ".cache" / "gtfs" / "output_gtfs.zip"
            archive_path.parent.mkdir(parents=True)
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("stops.txt", "stop_id,stop_name\nA,甲站\nB,乙站\n")
                archive.writestr(
                    "trips.txt",
                    "trip_id,service_id,trip_short_name\ntrip-g,day-29,G1\ntrip-v,day-30,V1\n",
                )
                archive.writestr(
                    "calendar_dates.txt",
                    "service_id,date,exception_type\nday-29,20261129,1\nday-30,20261130,1\n",
                )
                archive.writestr(
                    "stop_times.txt",
                    "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                    "trip-g,08:00:00,08:00:00,A,1\ntrip-g,09:00:00,09:00:00,B,2\n"
                    "trip-v,10:00:00,10:00:00,A,1\ntrip-v,11:00:00,11:00:00,B,2\n",
                )
            service = LiveDataService(directory, today=lambda: date(2026, 11, 29))
            first = service._static_snapshot_for_date(date(2026, 11, 29))
            second = service._static_snapshot_for_date(date(2026, 11, 30))
            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            self.assertEqual(["G1"], [item.train_no for item in first.services])
            self.assertEqual(["V1"], [item.train_no for item in second.services])
            self.assertIs(first, service._static_snapshot_for_date(date(2026, 11, 29)))
            ranks = service._static_service_priority(
                {
                    "date": "2026-11-30",
                    "origins": ["甲站"],
                    "destinations": ["乙站"],
                    "train_types": ["G", "D", "C", "Z", "N", "V", "Y", "OTHER"],
                },
                ("甲站",),
                ("乙站",),
                max_transfers=0,
            )
            self.assertIn("V1", ranks)
            self.assertNotIn("G1", ranks)

    def test_static_advice_does_not_reuse_another_days_snapshot(self) -> None:
        source = DatasetRepository(DATA_DIR).load("sample_timetable.json")
        document = timetable_document(
            source.services, metadata={"source": "community static GTFS"}
        )
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "community-gtfs-latest.json").write_text(
                json.dumps(document, ensure_ascii=False), encoding="utf-8"
            )
            service = LiveDataService(directory)
            self.assertIsNone(service._static_snapshot_for_date(date(2026, 11, 29)))

    def test_live_estimate_uses_static_request_volume(self) -> None:
        source = DatasetRepository(DATA_DIR).load("sample_timetable.json")
        document = timetable_document(
            source.services,
            metadata={"source": "community static GTFS"},
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "community-gtfs-latest.json"
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            service = LiveDataService(
                directory, today=lambda: date(2026, 9, 20)
            )
            with patch.object(
                service,
                "_analyze_transfer_vias",
                return_value=(("中转站",), {"中转站": 0}),
            ):
                result = service.estimate({
                    "date": "2026-09-20",
                    "origins": ["甲城站"],
                    "destinations": ["乙城站"],
                    "max_transfers": 1,
                })

        self.assertEqual(5, result["pair_request_count"])
        self.assertEqual(5, result["stop_request_count"])
        self.assertEqual(22, result["estimated_seconds"])
        self.assertEqual(1, result["estimated_minutes"])
        self.assertEqual(["中转站"], result["queried_via_stations"])
        self.assertEqual(2, result["static_train_combination_count"])
        self.assertTrue(result["static_estimate_available"])

    def test_static_transfer_suggestion_returns_five_best_distinct_hubs(self) -> None:
        service_date = date(2026, 9, 20)

        def moment(hour: int, minute: int) -> datetime:
            return datetime(2026, 9, 20, hour, minute)

        services = []
        for index, (hub, destination_minute) in enumerate(
            (
                ("枢纽一", 0),
                ("枢纽二", 10),
                ("枢纽三", 20),
                ("枢纽四", 30),
                ("枢纽五", 40),
                ("枢纽六", 50),
            ),
            start=1,
        ):
            services.extend(
                (
                    TrainService(
                        f"A{index}",
                        service_date,
                        (
                            Stop("始发站", None, moment(8, 0)),
                            Stop(hub, moment(9, 0), None),
                        ),
                    ),
                    TrainService(
                        f"B{index}",
                        service_date,
                        (
                            Stop(hub, None, moment(9, 15)),
                            Stop("终到站", moment(10, destination_minute), None),
                        ),
                    ),
                )
            )
        document = timetable_document(
            services,
            metadata={"source": "community static GTFS"},
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "community-gtfs-latest.json"
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            service = LiveDataService(directory)

            result = service._suggest_transfer_vias(
                {"min_transfer": 15, "max_transfer": 360},
                ("始发站",),
                ("终到站",),
            )

        self.assertEqual(
            ("枢纽一", "枢纽二", "枢纽三", "枢纽四", "枢纽五"),
            result,
        )

    def test_static_transfer_suggestion_uses_fastest_one_transfer_hub(self) -> None:
        source = DatasetRepository(DATA_DIR).load("sample_timetable.json")
        document = timetable_document(
            source.services,
            metadata={"source": "community static GTFS"},
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "community-gtfs-latest.json"
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            service = LiveDataService(directory)
            payload = {
                "train_types": ["G", "D", "C", "Z", "T", "K", "OTHER"],
                "min_transfer": 15,
                "max_transfer": 360,
            }

            first = service._suggest_transfer_vias(
                payload,
                ("甲城站", "甲城东站"),
                ("乙城站", "乙城东站"),
            )
            cached_planner = service._transfer_planner
            second = service._suggest_transfer_vias(
                payload,
                ("甲城站", "甲城东站"),
                ("乙城站", "乙城东站"),
            )

        self.assertEqual(("中转站",), first)
        self.assertEqual(first, second)
        self.assertIs(cached_planner, service._transfer_planner)

    def test_catalog_is_hierarchical_and_sorted_by_pinyin(self) -> None:
        catalog = parse_station_names(
            (ROOT / "tests/fixtures/station_name.js").read_text(encoding="utf-8")
        )
        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory)
            service._client = Mock()
            service._client.station_catalog.return_value = catalog
            result = service.catalog()
            cached = service.catalog()
        self.assertEqual(["甲城", "乙城", "中转城"], [item["name"] for item in result["cities"]])
        self.assertEqual(["J", "Y", "Z"], [item["initial"] for item in result["cities"]])
        self.assertEqual(
            {"name", "code", "pinyin", "initials"},
            set(result["cities"][0]["stations"][0]),
        )
        self.assertIs(result, cached)
        service._client.station_catalog.assert_called_once_with()

    def test_catalog_is_reused_while_cleanup_runs_once_after_date_changes(self) -> None:
        catalog = parse_station_names(
            (ROOT / "tests/fixtures/station_name.js").read_text(encoding="utf-8")
        )
        current = [date(2026, 9, 20)]
        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: current[0])
            service._client = Mock()
            service._client.http.prune_before.return_value = 0
            service._client.station_catalog.return_value = catalog

            first = service.catalog()
            second = service.catalog()
            current[0] = date(2026, 9, 21)
            third = service.catalog()

        self.assertIs(first, second)
        self.assertIs(first, third)
        service._client.station_catalog.assert_called_once_with()
        self.assertEqual(
            [
                ((date(2026, 9, 20),), {}),
                ((date(2026, 9, 21),), {}),
            ],
            service._client.http.prune_before.call_args_list,
        )

    def test_selector_list_normalizes_and_deduplicates(self) -> None:
        self.assertEqual(
            ("北京", "北京南"),
            LiveDataService._selector_list([" 北京 ", "北京", "北京南"], "出发地"),
        )

    def test_selector_list_requires_a_value(self) -> None:
        with self.assertRaisesRegex(WebInputError, "请填写目的地"):
            LiveDataService._selector_list([], "目的地")

    def test_sync_persists_normalized_live_dataset(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services
        fake_provider = Mock()
        fake_provider.load.return_value = services
        fake_provider.metadata = SimpleNamespace(
            fetched_at=None,
            response_count=4,
            cached_count=1,
            stale=False,
        )
        fake_provider.resolved_origins = ("甲城站",)
        fake_provider.resolved_destinations = ("乙城站",)
        fake_provider.resolved_vias = ()
        fake_provider.resolved_groups = {
            "甲城": ("甲城站", "甲城东站"),
            "乙城": ("乙城站", "乙城东站"),
        }
        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(
                directory, today=lambda: date(2026, 9, 20)
            )
            service._client.http.prune_before = Mock(return_value=3)
            with patch(
                "ticket_plan.webapp.Rail12306Provider", return_value=fake_provider
            ) as provider_factory:
                result = service.sync(
                    {
                        "date": "2026-09-20",
                        "origins": ["甲城站"],
                        "destinations": ["乙城站"],
                        "vias": [],
                    }
                )
            snapshot = DatasetRepository(directory).load(result["dataset"])
        self.assertEqual(len(services), len(snapshot.services))
        self.assertEqual(("甲城东站", "甲城站"), snapshot.groups["甲城"])
        self.assertTrue(provider_factory.call_args.kwargs["exact_endpoints"])
        self.assertEqual(["甲城站"], result["origins"])
        self.assertEqual(["乙城站"], result["destinations"])
        self.assertEqual(3, result["metadata"]["expired_cache_files"])
        self.assertEqual(0, result["metadata"]["expired_snapshot_files"])
        service._client.http.prune_before.assert_called_once_with(date(2026, 9, 20))

    def test_sync_unions_ordered_waypoints_with_transfer_hubs(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services

        def provider_for(*args: object, **kwargs: object) -> Mock:
            via = kwargs["via_stations"][0]
            provider = Mock()
            provider.load.return_value = services
            provider.metadata = SimpleNamespace(
                fetched_at=None, response_count=1, cached_count=0, stale=False
            )
            provider.resolved_vias = (via,)
            provider.resolved_groups = {}
            return provider

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: date(2026, 9, 20))
            service._client.http.prune_before = Mock(return_value=0)
            with (
                patch.object(
                    service,
                    "_analyze_transfer_vias",
                    return_value=(("自动枢纽",), {"自动枢纽": 0}),
                ),
                patch(
                    "ticket_plan.webapp.Rail12306Provider", side_effect=provider_for
                ) as factory,
            ):
                result = service.sync({
                    "date": "2026-09-20",
                    "origin_groups": [["甲城站"]],
                    "waypoint_groups": [["甲城东站"], ["中转站"]],
                    "destination_groups": [["乙城东站"]],
                    "vias": ["用户枢纽"],
                    "max_transfers": 1,
                })

        self.assertEqual(
            [
                ("用户枢纽",),
                ("自动枢纽",),
                ("甲城东站",),
                ("中转站",),
            ],
            [call.kwargs["via_stations"] for call in factory.call_args_list],
        )
        self.assertTrue(all(
            call.kwargs["origins"] == ("甲城站",)
            and call.kwargs["destinations"] == ("乙城东站",)
            for call in factory.call_args_list
        ))
        self.assertEqual([["甲城站"]], result["origin_groups"])
        self.assertEqual([["甲城东站"], ["中转站"]], result["waypoint_groups"])
        self.assertEqual([["乙城东站"]], result["destination_groups"])
        self.assertEqual(
            ["甲城东站", "中转站"],
            result["metadata"]["required_via_stations"],
        )

    def test_sync_queries_each_suggested_hub_separately(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services
        hubs = ("中转站", "枢纽二", "枢纽三")

        def provider_for(*args: object, **kwargs: object) -> Mock:
            via = kwargs["via_stations"][0]
            fake_provider = Mock()
            fake_provider.load.return_value = services
            fake_provider.metadata = SimpleNamespace(
                fetched_at=None,
                response_count=6,
                cached_count=2,
                stale=False,
            )
            fake_provider.resolved_origins = ("甲城站",)
            fake_provider.resolved_destinations = ("乙城站",)
            fake_provider.resolved_vias = (via,)
            fake_provider.resolved_groups = {
                "甲城站": ("甲城站",),
                "乙城站": ("乙城站",),
                via: (via,),
            }
            return fake_provider

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(
                directory, today=lambda: date(2026, 9, 20)
            )
            service._client.http.prune_before = Mock(return_value=0)
            with (
                patch.object(
                    service,
                    "_analyze_transfer_vias",
                    return_value=(hubs, {hub: index for index, hub in enumerate(hubs)}),
                ) as suggest,
                patch(
                    "ticket_plan.webapp.Rail12306Provider",
                    side_effect=provider_for,
                ) as provider_factory,
            ):
                result = service.sync(
                    {
                        "date": "2026-09-20",
                        "origins": ["甲城站"],
                        "destinations": ["乙城站"],
                        "vias": [],
                        "max_transfers": 1,
                    }
                )

        suggest.assert_called_once()
        self.assertEqual(
            [(hub,) for hub in hubs],
            [item.kwargs["via_stations"] for item in provider_factory.call_args_list],
        )
        self.assertTrue(
            all(item.kwargs["exact_vias"] for item in provider_factory.call_args_list)
        )
        self.assertEqual(list(hubs), result["metadata"]["auto_via_stations"])
        self.assertEqual(list(hubs), result["metadata"]["via_stations"])
        self.assertEqual(18, result["metadata"]["response_count"])
        self.assertEqual(6, result["metadata"]["cached_count"])

    def test_sync_finishes_manual_hub_pairs_before_scored_hubs(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services

        def provider_for(*args: object, **kwargs: object) -> Mock:
            via = kwargs["via_stations"][0]
            provider = Mock()
            provider.load.return_value = services
            provider.metadata = SimpleNamespace(
                fetched_at=None, response_count=1, cached_count=0, stale=False
            )
            provider.resolved_vias = (via,)
            provider.resolved_groups = {}
            return provider

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: date(2026, 9, 20))
            service._client.http.prune_before = Mock(return_value=0)
            with (
                patch.object(
                    service,
                    "_analyze_transfer_vias",
                    return_value=(("自动枢纽",), {"自动枢纽": 0, "用户枢纽": 1}),
                ),
                patch(
                    "ticket_plan.webapp.Rail12306Provider", side_effect=provider_for
                ) as factory,
            ):
                service.sync({
                    "date": "2026-09-20",
                    "origin_groups": [["甲城站"], ["甲城东站"]],
                    "waypoint_groups": [],
                    "destination_groups": [["乙城东站"]],
                    "vias": ["用户枢纽"],
                    "max_transfers": 1,
                })

        self.assertEqual(
            [("用户枢纽",), ("用户枢纽",), ("自动枢纽",), ("自动枢纽",)],
            [call.kwargs["via_stations"] for call in factory.call_args_list],
        )

    def test_sync_splits_multiple_a_and_b_groups_into_bounded_pairs(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services

        def provider_for(*args: object, **kwargs: object) -> Mock:
            provider = Mock()
            provider.load.return_value = services
            provider.metadata = SimpleNamespace(
                fetched_at=None, response_count=1, cached_count=0, stale=False
            )
            provider.resolved_vias = ()
            provider.resolved_groups = {}
            return provider

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: date(2026, 9, 20))
            service._client.http.prune_before = Mock(return_value=0)
            with patch(
                "ticket_plan.webapp.Rail12306Provider", side_effect=provider_for
            ) as factory:
                result = service.sync({
                    "date": "2026-09-20",
                    "origin_groups": [["甲城站"], ["甲城东站"]],
                    "waypoint_groups": [],
                    "destination_groups": [["乙城站"], ["乙城东站"]],
                    "vias": [],
                    "max_transfers": 0,
                })

        self.assertEqual(
            [
                (("甲城站",), ("乙城站",)),
                (("甲城站",), ("乙城东站",)),
                (("甲城东站",), ("乙城站",)),
                (("甲城东站",), ("乙城东站",)),
            ],
            [
                (call.kwargs["origins"], call.kwargs["destinations"])
                for call in factory.call_args_list
            ],
        )
        self.assertEqual(
            [["甲城站"], ["甲城东站"]], result["origin_groups"]
        )
        self.assertEqual(
            [["乙城站"], ["乙城东站"]], result["destination_groups"]
        )

    def test_sync_merges_changed_numbers_for_same_physical_train(self) -> None:
        base = DatasetRepository(DATA_DIR).load("sample_timetable.json").services[0]
        aliases = iter(("G100", "G101"))

        def provider_for(*args: object, **kwargs: object) -> Mock:
            service = TrainService(
                next(aliases),
                base.service_date,
                base.stops,
                service_id="physical-g100",
            )
            provider = Mock()

            def load() -> tuple[TrainService, ...]:
                kwargs["on_service"](service)
                return (service,)

            provider.load.side_effect = load
            provider.metadata = SimpleNamespace(
                fetched_at=None, response_count=1, cached_count=0, stale=False
            )
            provider.resolved_vias = ()
            provider.resolved_groups = {}
            return provider

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: date(2026, 9, 20))
            service._client.http.prune_before = Mock(return_value=0)
            with patch(
                "ticket_plan.webapp.Rail12306Provider", side_effect=provider_for
            ):
                result = service.sync({
                    "date": "2026-09-20",
                    "origin_groups": [["甲城站"], ["甲城东站"]],
                    "waypoint_groups": [],
                    "destination_groups": [["乙城东站"]],
                    "vias": [],
                    "max_transfers": 0,
                })
            snapshot = DatasetRepository(directory).load(result["dataset"])

        self.assertEqual(1, result["service_count"])
        self.assertEqual(1, len(snapshot.services))
        self.assertEqual("G100/G101", snapshot.services[0].train_no)
        self.assertEqual("physical-g100", snapshot.services[0].service_id)

    def test_sync_completes_live_number_from_static_slash_aliases(self) -> None:
        base = DatasetRepository(DATA_DIR).load("sample_timetable.json").services[0]
        live_service = TrainService(
            "G101",
            base.service_date,
            base.stops,
            service_id="physical-g100",
        )

        def provider_for(*args: object, **kwargs: object) -> Mock:
            provider = Mock()

            def load() -> tuple[TrainService, ...]:
                kwargs["on_service"](live_service)
                return (live_service,)

            provider.load.side_effect = load
            provider.metadata = SimpleNamespace(
                fetched_at=None, response_count=1, cached_count=0, stale=False
            )
            provider.resolved_vias = ()
            provider.resolved_groups = {}
            return provider

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: date(2026, 9, 20))
            service._client.http.prune_before = Mock(return_value=0)

            def static_priority(*args: object, **kwargs: object) -> dict[str, int]:
                service._last_static_alias_groups = {
                    "G100": "G100/G101",
                    "G101": "G100/G101",
                }
                return {}

            with (
                patch.object(service, "_static_service_priority", side_effect=static_priority),
                patch(
                    "ticket_plan.webapp.Rail12306Provider", side_effect=provider_for
                ),
            ):
                result = service.sync({
                    "date": "2026-09-20",
                    "origins": ["甲城站"],
                    "destinations": ["乙城东站"],
                    "vias": [],
                    "max_transfers": 0,
                })
            snapshot = DatasetRepository(directory).load(result["dataset"])

        self.assertEqual("G101/G100", snapshot.services[0].train_no)

    def test_sync_visits_ranked_train_combinations_before_fallback_pairs(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services

        def provider_for(*args: object, **kwargs: object) -> Mock:
            provider = Mock()
            provider.load.return_value = services
            provider.metadata = SimpleNamespace(
                fetched_at=None, response_count=1, cached_count=0, stale=False
            )
            provider.resolved_vias = ()
            provider.resolved_groups = {}
            return provider

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: date(2026, 9, 20))
            service._client.http.prune_before = Mock(return_value=0)

            def static_priority(*args: object, **kwargs: object) -> dict[str, int]:
                service._last_static_journey_specs = (
                    (0, "甲城东站", "乙城东站", "G100"),
                    (0, "甲城站", "乙城站", "K300"),
                )
                service._last_static_train_combinations = (
                    ("G100",),
                    ("K300",),
                )
                return {"G100": 0, "K300": 1}

            with (
                patch.object(service, "_static_service_priority", side_effect=static_priority),
                patch(
                    "ticket_plan.webapp.Rail12306Provider", side_effect=provider_for
                ) as factory,
            ):
                result = service.sync({
                    "date": "2026-09-20",
                    "origin_groups": [["甲城站"], ["甲城东站"]],
                    "waypoint_groups": [],
                    "destination_groups": [["乙城站"], ["乙城东站"]],
                    "vias": [],
                    "max_transfers": 0,
                })

        requested_specs = [
            (
                call.kwargs["origins"],
                call.kwargs["destinations"],
                call.kwargs["allowed_service_numbers"],
            )
            for call in factory.call_args_list
        ]
        self.assertEqual(
            (("甲城东站",), ("乙城东站",), ("G100",)), requested_specs[0]
        )
        self.assertEqual(
            (("甲城站",), ("乙城站",), ("K300",)), requested_specs[1]
        )
        self.assertEqual(6, len(requested_specs))
        self.assertTrue(all(not spec[2] for spec in requested_specs[2:]))
        self.assertEqual(
            [["G100"], ["K300"]],
            result["metadata"]["static_train_combinations"],
        )

    def test_static_prefilter_links_p_to_full_ranked_train_combination(self) -> None:
        snapshot = DatasetRepository(DATA_DIR).load("sample_timetable.json")
        repository = Mock()
        repository.load.return_value = snapshot
        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(
                directory,
                today=lambda: date(2026, 9, 20),
                repository=repository,
            )
            service._static_service_priority(
                {
                    "origin_groups": [["甲城东站"], ["甲城站"]],
                    "waypoint_groups": [["中转站"]],
                    "destination_groups": [["乙城东站"]],
                    "train_types": ["G", "D", "C", "Z", "T", "K", "OTHER"],
                    "min_transfer": 15,
                    "max_transfer": 360,
                },
                ("甲城东站", "甲城站"),
                ("乙城东站",),
                max_transfers=0,
            )

        self.assertEqual(
            ((0, "甲城站", "乙城东站", "G100"),),
            service._last_static_journey_specs,
        )
        self.assertEqual(
            (("G100",),), service._last_static_train_combinations
        )

    def test_sync_unions_suggested_and_selected_hubs_without_duplicates(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services

        def provider_for(*args: object, **kwargs: object) -> Mock:
            via = kwargs["via_stations"][0]
            provider = Mock()
            provider.load.return_value = services
            provider.metadata = SimpleNamespace(
                fetched_at=None, response_count=1, cached_count=0, stale=False
            )
            provider.resolved_origins = ("甲城站",)
            provider.resolved_destinations = ("乙城站",)
            provider.resolved_vias = (via,)
            provider.resolved_groups = {via: (via,)}
            return provider

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: date(2026, 9, 20))
            service._client.http.prune_before = Mock(return_value=0)
            with (
                patch.object(
                    service,
                    "_analyze_transfer_vias",
                    return_value=(
                        ("中转站", "枢纽二", "枢纽三"),
                        {"中转站": 0, "枢纽二": 1, "枢纽三": 2},
                    ),
                ) as suggest,
                patch("ticket_plan.webapp.Rail12306Provider", side_effect=provider_for) as factory,
            ):
                result = service.sync({
                    "date": "2026-09-20",
                    "origins": ["甲城站"],
                    "destinations": ["乙城站"],
                    "vias": ["中转站", "用户枢纽"],
                    "max_transfers": 1,
                })

        suggest.assert_called_once()
        self.assertEqual(
            [("中转站",), ("用户枢纽",), ("枢纽二",), ("枢纽三",)],
            [call.kwargs["via_stations"] for call in factory.call_args_list],
        )
        self.assertEqual(["中转站", "用户枢纽"], result["metadata"]["selected_via_stations"])
        self.assertEqual(4, result["metadata"]["response_count"])

    def test_sync_ranks_merged_hubs_and_queries_at_most_five(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services
        automatic = ("自动慢站", "自动快站", "自动中站")
        selected = ("用户快站", "用户中站", "用户未知站")
        station_ranks = {
            "用户快站": 0,
            "自动快站": 1,
            "用户中站": 2,
            "自动中站": 3,
            "自动慢站": 4,
        }

        def provider_for(*args: object, **kwargs: object) -> Mock:
            via = kwargs["via_stations"][0]
            provider = Mock()
            provider.load.return_value = services
            provider.metadata = SimpleNamespace(
                fetched_at=None, response_count=1, cached_count=0, stale=False
            )
            provider.resolved_vias = (via,)
            provider.resolved_groups = {via: (via,)}
            return provider

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: date(2026, 9, 20))
            service._client.http.prune_before = Mock(return_value=0)
            with (
                patch.object(
                    service,
                    "_analyze_transfer_vias",
                    return_value=(automatic, station_ranks),
                ),
                patch(
                    "ticket_plan.webapp.Rail12306Provider",
                    side_effect=provider_for,
                ) as factory,
            ):
                result = service.sync({
                    "date": "2026-09-20",
                    "origins": ["甲城站"],
                    "destinations": ["乙城站"],
                    "vias": list(selected),
                    "max_transfers": 1,
                })

        expected = ["用户快站", "用户中站", "用户未知站", "自动快站", "自动中站"]
        self.assertEqual(
            [(station,) for station in expected],
            [call.kwargs["via_stations"] for call in factory.call_args_list],
        )
        self.assertEqual(
            [*automatic, *selected],
            result["metadata"]["candidate_via_stations"],
        )
        self.assertEqual(expected, result["metadata"]["queried_via_stations"])
        self.assertIn("用户未知站", result["metadata"]["via_stations"])
        self.assertNotIn("自动慢站", result["metadata"]["via_stations"])
        self.assertEqual(5, result["metadata"]["response_count"])

    def test_sync_rejects_vias_for_direct_only_and_more_than_three_manual_hubs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(directory, today=lambda: date(2026, 9, 20))
            base = {
                "date": "2026-09-20",
                "origins": ["甲城站"],
                "destinations": ["乙城站"],
            }
            with self.assertRaisesRegex(WebInputError, "仅直达"):
                service.sync({**base, "max_transfers": 0, "vias": ["中转站"]})
            with self.assertRaisesRegex(WebInputError, "最多选择 3 个"):
                service.sync({
                    **base,
                    "max_transfers": 1,
                    "vias": ["枢纽一", "枢纽二", "枢纽三", "枢纽四"],
                })

    def test_sync_reports_no_matching_trains_when_endpoint_is_absent_from_stops(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services
        fake_provider = Mock()
        fake_provider.load.return_value = services
        fake_provider.metadata = SimpleNamespace(
            fetched_at=None,
            response_count=2,
            cached_count=0,
            stale=False,
        )
        fake_provider.resolved_origins = ("苏州新区",)
        fake_provider.resolved_destinations = ("乙城站",)
        fake_provider.resolved_vias = ()

        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(
                directory, today=lambda: date(2026, 9, 20)
            )
            service._client.http.prune_before = Mock(return_value=0)
            with (
                patch(
                    "ticket_plan.webapp.Rail12306Provider",
                    return_value=fake_provider,
                ),
                self.assertRaisesRegex(
                    WebInputError,
                    "没有找到符合所选车站条件的车次",
                ),
            ):
                service.sync(
                    {
                        "date": "2026-09-20",
                        "origins": ["苏州新区"],
                        "destinations": ["乙城站"],
                        "vias": [],
                    }
                )

            self.assertFalse(list(Path(directory).glob("live-*.json")))

    def test_expired_live_snapshots_are_removed_without_touching_other_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expired = root / "live-20260919-aaaaaaaaaa.json"
            current = root / "live-20260920-bbbbbbbbbb.json"
            unrelated = root / "community-gtfs-20260919-cccccccccc.json"
            for path in (expired, current, unrelated):
                path.write_text("{}", encoding="utf-8")
            service = LiveDataService(root, today=lambda: date(2026, 9, 20))

            removed = service._prune_live_snapshots_before(date(2026, 9, 20))

            self.assertEqual(1, removed)
            self.assertFalse(expired.exists())
            self.assertTrue(current.exists())
            self.assertTrue(unrelated.exists())

    def test_sync_rejects_dates_outside_fifteen_day_window(self) -> None:
        payload = {
            "origins": ["甲城站"],
            "destinations": ["乙城站"],
            "vias": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            service = LiveDataService(
                directory, today=lambda: date(2026, 9, 20)
            )
            for invalid_date in ("2026-09-19", "2026-10-05"):
                with self.subTest(date=invalid_date), self.assertRaisesRegex(
                    WebInputError, "2026-09-20 至 2026-10-04"
                ):
                    service.sync({**payload, "date": invalid_date})


class CommunityDataValidationTests(unittest.TestCase):
    def test_refresh_persists_single_latest_static_dataset(self) -> None:
        services = DatasetRepository(DATA_DIR).load("sample_timetable.json").services
        archive = SimpleNamespace(
            sha256="a" * 64,
            path=Path("cached.zip"),
            from_cache=False,
        )
        document = timetable_document(
            services,
            metadata={
                "source": "community static GTFS",
                "service_count": len(services),
                "license_notice": "许可未声明",
                "from_cache": False,
            },
        )
        with tempfile.TemporaryDirectory() as directory:
            legacy = Path(directory) / "community-gtfs-20260920-bbbbbbbbbb.json"
            legacy.write_text("{}", encoding="utf-8")
            service = CommunityDataService(
                directory, today=lambda: date(2026, 9, 20)
            )
            with (
                patch("ticket_plan.webapp.download_latest", return_value=archive),
                patch("ticket_plan.webapp.timetable_from_archive", return_value=document),
            ):
                result = service.refresh_latest()
            snapshot = DatasetRepository(directory).load(result["dataset"])

        self.assertEqual(len(services), len(snapshot.services))
        self.assertEqual("community static GTFS", snapshot.metadata["source"])
        self.assertEqual("community-gtfs-latest.json", result["dataset"])
        self.assertEqual(1, result["removed_legacy_files"])
        self.assertFalse(legacy.exists())

    def test_unchanged_source_is_reused_by_later_refresh(self) -> None:
        archive = SimpleNamespace(
            sha256="a" * 64,
            path=Path("cached.zip"),
            from_cache=False,
        )
        document = {
            "metadata": {"service_count": 2, "requested_date": "2026-09-20"},
            "services": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch("ticket_plan.webapp.download_latest", return_value=archive),
                patch(
                    "ticket_plan.webapp.timetable_from_archive",
                    return_value=document,
                ) as convert,
            ):
                first = CommunityDataService(directory, today=lambda: date(2026, 9, 20)).refresh_latest()
                second = CommunityDataService(directory, today=lambda: date(2026, 9, 20)).refresh_latest()

        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        convert.assert_called_once()

    def test_same_source_is_rebuilt_for_new_service_date(self) -> None:
        archive = SimpleNamespace(sha256="a" * 64, path=Path("cached.zip"), from_cache=False)
        current_date = [date(2026, 9, 20)]

        def convert(_archive: object, requested_date: date) -> dict[str, object]:
            return {
                "metadata": {
                    "service_count": 1,
                    "requested_date": requested_date.isoformat(),
                },
                "services": [],
            }

        with tempfile.TemporaryDirectory() as directory:
            service = CommunityDataService(directory, today=lambda: current_date[0])
            with (
                patch("ticket_plan.webapp.download_latest", return_value=archive),
                patch("ticket_plan.webapp.timetable_from_archive", side_effect=convert) as normalize,
            ):
                first = service.refresh_latest()
                current_date[0] = date(2026, 9, 21)
                second = service.refresh_latest()

        self.assertFalse(first["reused"])
        self.assertFalse(second["reused"])
        self.assertEqual(2, normalize.call_count)

    def test_updater_refreshes_immediately(self) -> None:
        refreshed = threading.Event()
        service = Mock()
        service.refresh_latest.side_effect = lambda: (
            refreshed.set()
            or {
                "dataset": "community-gtfs-latest.json",
                "reused": False,
                "from_cache": False,
            }
        )
        updater = CommunityDataUpdater(
            service, interval_seconds=3600, logger=lambda message: None
        )

        updater.start()
        self.assertTrue(refreshed.wait(timeout=1))
        updater.stop()

        service.refresh_latest.assert_called_once_with()

    def test_updater_defaults_to_twelve_hours(self) -> None:
        updater = CommunityDataUpdater(Mock(), logger=lambda message: None)
        self.assertEqual(12 * 60 * 60, updater.interval_seconds)


class WebCliTests(unittest.TestCase):
    def test_cli_listens_on_all_interfaces_by_default(self) -> None:
        args = build_parser().parse_args([])
        self.assertEqual("0.0.0.0", args.host)


class HttpServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = create_server(DATA_DIR, port=0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address[:2]
        cls.base_url = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def test_serves_ui_with_security_headers(self) -> None:
        with urlopen(f"{self.base_url}/", timeout=2) as response:
            body = response.read().decode("utf-8")
            self.assertIn("铁路行程规划", body)
            self.assertIn('<meta name="color-scheme" content="light dark">', body)
            self.assertNotIn("本地铁路行程规划", body)
            self.assertNotIn("数据与计算均保留在本机", body)
            self.assertNotIn("static-plan-button", body)
            self.assertIn("自动规划", body)
            self.assertIn('id="train-types-current"', body)
            self.assertNotIn('data-train-type-mode=', body)
            self.assertIn('href="/train-prefix-guide.html"', body)
            self.assertIn('class="type-row-title">动车高铁', body)
            self.assertIn('class="type-row-title">普速列车', body)
            self.assertIn("result-sort-field", body)
            self.assertIn('<option value="transfers">换乘次数</option>', body)
            self.assertIn("搜索城市、车站或拼音", body)
            self.assertNotIn("LOCAL-FIRST", body)
            self.assertNotIn('data-page="timetable"', body)
            self.assertNotIn('href="#timetable"', body)
            self.assertIn('id="picker-back"', body)
            for page in ("plan", "journeys"):
                self.assertIn(f'href="#{page}"', body)
                self.assertIn(f'data-page="{page}"', body)
            self.assertIn('id="loading-elapsed"', body)
            self.assertIn('id="loading-stagnant" hidden', body)
            self.assertIn("首次查询预计搜索时间正在估算", body)
            self.assertIn('id="background-search-option" hidden', body)
            self.assertIn("退到后台后静默搜索，完成时将通知", body)
            self.assertIn('aria-controls="contact-dialog"', body)
            self.assertIn('<dialog id="contact-dialog"', body)
            self.assertIn('>serendipity_lin@sjtu.edu.cn</p>', body)
            self.assertIn('id="via-fieldset" hidden disabled', body)
            self.assertIn('id="picker-search"', body)
            self.assertIn('data-pick-mode="city"', body)
            self.assertIn('id="route-sequence"', body)
            self.assertIn('id="journey-view-switch"', body)
            self.assertIn('data-journey-view="direct"', body)
            self.assertIn('data-journey-view="transfer"', body)
            self.assertNotIn('id="add-origin-group"', body)
            self.assertNotIn('id="add-destination-group"', body)
            self.assertNotIn('id="live-via"', body)
            self.assertIn('<option value="0" selected>', body)
            self.assertIn('id="dataset-note"', body)
            self.assertIn('id="refresh-static-button"', body)
            self.assertIn('id="refresh-static-button" type="button" hidden', body)
            self.assertLess(body.index('id="plan-status"'), body.index('id="submit-button"'))
            self.assertLess(body.index('id="background-search-option"'), body.index('id="submit-button"'))
            self.assertNotIn('id="dataset"', body)
            self.assertIn('id="travel-date"', body)
            self.assertIn('type="date"', body)
            self.assertIn('id="max-transfer" type="number" min="0" max="600" step="5" value="60"', body)
            self.assertIn('class="advanced-title"', body)
            self.assertNotIn('<details class="advanced">', body)
            self.assertNotIn('id="source-state"', body)
            self.assertNotIn('id="community-button"', body)
            self.assertNotIn('id="sync-button"', body)
            self.assertNotIn('class="live-source"', body)
            self.assertNotIn("0–3次换乘", body)
            self.assertLess(body.index('id="route-sequence"'), body.index('id="results-title"'))
            self.assertLess(body.index('id="route-sequence"'), body.index('id="submit-button"'))
            self.assertLess(body.index('id="travel-date"'), body.index('id="submit-button"'))
            self.assertLess(body.index('id="via-fieldset"'), body.index('id="submit-button"'))
            self.assertLess(body.index('id="submit-button"'), body.index('</form>'))
            self.assertLess(body.index('id="route-sequence"'), body.index('</form>'))
            self.assertNotIn("live-origin", body)
            self.assertNotIn("origin-groups", body)
            self.assertEqual("DENY", response.headers["X-Frame-Options"])
            self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])

        with urlopen(f"{self.base_url}/styles.css", timeout=2) as response:
            styles = response.read().decode("utf-8")
            self.assertIn(".field { display: block; margin-top: 24px; }", styles)
            self.assertIn("@media (prefers-color-scheme: dark)", styles)
            self.assertIn("color-scheme: dark;", styles)
            self.assertIn(".journey-card { background: #1b2a40; }", styles)
            self.assertIn("repeat(2, minmax(0, 1fr))", styles)
            self.assertIn(".origin-node .track-dot", styles)
            self.assertIn(".destination-node .track-dot", styles)
            self.assertIn(".transfer-node .track-dot", styles)
            self.assertIn("var(--transfer-green)", styles)
            self.assertIn(".transfer-node.waypoint-node .track-dot", styles)
            self.assertIn(".transfer-node.origin-node .track-dot", styles)
            self.assertIn(".transfer-node.destination-node .track-dot", styles)
            self.assertIn("linear-gradient(90deg", styles)
            self.assertIn(".track-dot::before, .track-dot::after", styles)
            self.assertIn(".track-incoming", styles)
            self.assertIn("background: var(--blue);", styles)
            self.assertNotIn(".transfer-node .track-line", styles)
            self.assertIn(".track-line-label", styles)
            self.assertIn("align-self: stretch", styles)
            self.assertIn(".picker-options", styles)
            self.assertIn(".group-add-button", styles)
            self.assertIn(".route-link::before", styles)
            self.assertIn(".route-add-waypoint", styles)
            self.assertIn(".route-index.waypoint", styles)
            self.assertIn(".query-panel > .route-selectors { margin-top: 24px;", styles)
            self.assertIn(".journey-view-switch { display: inline-flex;", styles)
            self.assertIn("content-visibility: auto", styles)
            self.assertIn(".endpoint-node-station", styles)
            self.assertIn(".type-panel", styles)
            self.assertIn(".type-row", styles)
            self.assertIn(".static-refresh-button", styles)
            self.assertIn(".plan-status", styles)
            self.assertNotIn(".live-source {", styles)
            self.assertNotIn(".endpoint-options", styles)
            self.assertNotIn(".option-pill", styles)
            self.assertNotIn(".train-badge", styles)
            self.assertNotIn(".time-block small", styles)
            self.assertNotIn(".transfer-wait { grid-column", styles)

        with urlopen(f"{self.base_url}/app.js", timeout=2) as response:
            script = response.read().decode("utf-8")
            self.assertIn("secondaryKinds: waypointLabels.map", script)
            self.assertIn("const nodeKinds = [...new Set([kind, ...secondaryKinds])]", script)
            self.assertIn("appendEndpointNode(body, option", script)
            self.assertIn('kind: "origin"', script)
            self.assertIn('kind: "destination"', script)
            self.assertIn('"track-line-label", lineLabel', script)
            self.assertNotIn('"time-arrow-label"', script)
            self.assertIn("appendTransferNode(", script)
            self.assertIn("option.at_leg_destination && option.station === leg.origin", script)
            self.assertIn('transferCount === 1 ? "T"', script)
            self.assertIn("appendTransferWait(copy, waitLeg)", script)
            self.assertIn("`在 ${nextLeg.origin} 等候 ${nextLeg.wait_minutes} 分钟`", script)
            self.assertNotIn('"leg-destination"', script)
            self.assertIn("const MAX_VISIBLE_STATIONS = 160", script)
            self.assertIn("document.createDocumentFragment()", script)
            self.assertIn("function updatePickerChecks()", script)
            self.assertIn('openPicker("via")', script)
            self.assertIn('if (kind === "via") return 3', script)
            self.assertIn('$("#via-fieldset").hidden = !enabled', script)
            self.assertIn("const TRAVEL_DATE_WINDOW_DAYS = 15", script)
            self.assertIn("maximum: localDateOffset(TRAVEL_DATE_WINDOW_DAYS - 1)", script)
            self.assertIn("return travelDateRange().minimum", script)
            self.assertIn("selectedTravelDate()", script)
            self.assertIn("规划完成，共找到 ${result.count || 0} 条方案。", script)
            self.assertIn('state.metadata.source === "12306 experimental web adapter"', script)
            self.assertNotIn("      fresh: true,", script)
            self.assertIn("await loadLiveCatalog()", script)
            self.assertIn("/api/community/refresh", script)
            self.assertIn("refreshStaticNow", script)
            self.assertIn("!IS_ANDROID_APP || isLive", script)
            self.assertIn('train_type_mode: "current"', script)
            self.assertNotIn("function setTrainTypeMode(mode)", script)
            self.assertNotIn("loadServerStaticData", script)
            self.assertNotIn("planWithStaticData", script)
            self.assertNotIn('request("/api/plan"', script)
            self.assertIn("origin_groups: selection.originGroups", script)
            self.assertIn("waypoint_groups: selection.waypointGroups", script)
            self.assertIn("function addWaypointGroup(index)", script)
            self.assertIn("function removeWaypointGroup(index)", script)
            self.assertIn("function addEndpointGroup(kind)", script)
            self.assertIn("function removeEndpointGroup(kind, index)", script)
            self.assertIn('`origin-${index}`', script)
            self.assertIn('`destination-${index}`', script)
            self.assertIn("A 组均需经过，组间顺序不限", script)
            self.assertIn("B 组均需经过，组间顺序不限", script)
            self.assertIn("state.waypointGroups.splice(index, 0, new Set())", script)
            self.assertIn("routeLinkElement(state.waypointGroups.length)", script)
            self.assertIn('"在此处添加途径车站"', script)
            self.assertIn("function appendWaypointNodes(container, nodes)", script)
            self.assertIn("function stopPlanningTimer()", script)
            self.assertIn("已搜索 ${minutes}分${seconds % 60}秒", script)
            self.assertIn("const BEST_STAGNATION_NOTICE_SECONDS = 90", script)
            self.assertIn("stagnantSeconds < BEST_STAGNATION_NOTICE_SECONDS", script)
            self.assertIn("没有更新最优方案", script)
            self.assertIn("function markBestJourneysUpdated()", script)
            self.assertIn("if (job.version > 0) markBestJourneysUpdated()", script)
            self.assertIn('request("/api/live/estimate"', script)
            self.assertIn("window.TicketPlanAndroid.beginBackgroundSearch", script)
            self.assertIn("window.TicketPlanAndroid.completeBackgroundSearch", script)
            self.assertIn("window.TicketPlanAndroid.failBackgroundSearch", script)
            self.assertIn("beginBackgroundSearch(estimate.estimated_seconds)", script)
            self.assertIn("limit: 50", script)
            self.assertIn('if (field === "transfers")', script)
            self.assertIn("direction * (left.transfers - right.transfers)", script)
            self.assertIn('nodeClock("到", option.time)', script)
            self.assertIn('line.append(element("strong", "", clock(value)), element("small", "", prefix))', script)
            self.assertIn("journey.waypoint_groups", script)
            self.assertIn("latestStaticDataset", script)
            self.assertNotIn("syncLiveData", script)
            self.assertNotIn("importCommunityData", script)
            self.assertIn("normalizedEndpointOptions(", script)
            self.assertIn("left.time.localeCompare(right.time)", script)
            self.assertIn('typeof option.time === "string"', script)
            self.assertNotIn("endpointOptionGroup", script)
            self.assertNotIn('"train-badge"', script)
            self.assertIn('block.append(element("strong", "", clock(value)))', script)
            self.assertIn('nodeTime.append(element("strong", "", clock(option.time)))', script)
            self.assertNotIn('"option-pill"', script)
            self.assertIn("state.originGroups = originGroups.map", script)
            self.assertIn("state.waypointGroups = waypointGroups.map", script)
            self.assertIn("state.destinationGroups = destinationGroups.map", script)
            self.assertNotIn("result.origins.filter", script)

        with urlopen(f"{self.base_url}/train-prefix-guide.html", timeout=2) as response:
            guide = response.read().decode("utf-8")
            self.assertIn("国铁集团公告", guide)
            self.assertIn("旧字头", guide)
            self.assertIn("新字头", guide)
            self.assertIn("mp.weixin.qq.com/s/8hWVrKAJGGb3As-CMIEiMg", guide)

    def test_disconnected_client_does_not_raise_broken_pipe(self) -> None:
        class DisconnectedWriter:
            def write(self, content: bytes) -> None:
                raise BrokenPipeError("browser refreshed")

        handler_type = _handler_class(Mock(), verbose=True)
        handler = object.__new__(handler_type)
        handler.wfile = DisconnectedWriter()
        handler.close_connection = False
        handler.send_response = Mock()
        handler._security_headers = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()

        handler._json(HTTPStatus.OK, {"cities": []})

        self.assertTrue(handler.close_connection)

    def test_direct_dataset_planning_api_is_closed(self) -> None:
        body = json.dumps(
            {
                "dataset": "sample_timetable.json",
                "date": "2026-09-20",
                "origins": ["甲城东站"],
                "destinations": ["乙城东站"],
                "max_transfers": 1,
                "train_types": ["G", "D"],
            }
        ).encode("utf-8")
        request = Request(
            f"{self.base_url}/api/plan",
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Ticket-Plan": "local-ui",
            },
            method="POST",
        )
        with self.assertRaises(HTTPError) as context:
            urlopen(request, timeout=2)
        self.assertEqual(404, context.exception.code)

    def test_post_requires_local_ui_header(self) -> None:
        request = Request(
            f"{self.base_url}/api/live/estimate",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as context:
            urlopen(request, timeout=2)
        self.assertEqual(400, context.exception.code)

    def test_community_update_api_is_not_exposed_to_users(self) -> None:
        for path in ("import", "refresh"):
            with self.subTest(path=path):
                request = Request(
                    f"{self.base_url}/api/community/{path}",
                    data=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "X-Ticket-Plan": "local-ui",
                    },
                    method="POST",
                )
                with self.assertRaises(HTTPError) as context:
                    urlopen(request, timeout=2)
                self.assertEqual(404, context.exception.code)

    def test_android_server_exposes_manual_static_refresh(self) -> None:
        callback = Mock(
            return_value={
                "dataset": "community-gtfs-latest.json",
                "reused": True,
                "from_cache": False,
            }
        )
        server = create_server(DATA_DIR, port=0, static_refresh=callback)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address[:2]
        try:
            request = Request(
                f"http://{host}:{port}/api/community/refresh",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "X-Ticket-Plan": "local-ui",
                },
                method="POST",
            )
            with urlopen(request, timeout=2) as response:
                result = json.loads(response.read())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        callback.assert_called_once_with()
        self.assertTrue(result["reused"])

    def test_unknown_dataset_is_bad_request(self) -> None:
        with self.assertRaises(HTTPError) as context:
            urlopen(f"{self.base_url}/api/stations?dataset=missing.json", timeout=2)
        self.assertEqual(400, context.exception.code)


if __name__ == "__main__":
    unittest.main()
