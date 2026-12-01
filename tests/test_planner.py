import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from ticket_plan.models import Query, Stop, TrainService
from ticket_plan.planner import JourneyPlanner
from ticket_plan.providers import JsonTimetableProvider


ROOT = Path(__file__).resolve().parents[1]
TRAVEL_DATE = date(2026, 9, 20)


class JourneyPlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        services = JsonTimetableProvider(
            ROOT / "tests/fixtures/sample_timetable.json"
        ).load()
        cls.planner = JourneyPlanner(services)

    def query(self, **overrides: object) -> Query:
        values: dict[str, object] = {
            "travel_date": TRAVEL_DATE,
            "origins": frozenset({"甲城站", "甲城东站"}),
            "destinations": frozenset({"乙城站", "乙城东站"}),
            "max_transfers": 1,
        }
        values.update(overrides)
        return Query(**values)

    def test_finds_faster_transfer_and_sorts_display_by_departure(self) -> None:
        journeys = self.planner.plan(self.query())
        transferred = next(item for item in journeys if item.train_numbers == ("D200", "G201"))
        self.assertEqual(timedelta(minutes=110), transferred.duration)
        self.assertTrue(all(a.departure <= b.departure for a, b in zip(journeys, journeys[1:])))

    def test_zero_transfers_returns_only_direct_journeys(self) -> None:
        journeys = self.planner.plan(self.query(max_transfers=0))
        self.assertTrue(journeys)
        self.assertTrue(all(item.transfers == 0 for item in journeys))
        self.assertNotIn(("D200", "G201"), [item.train_numbers for item in journeys])

    def test_train_that_completes_route_is_not_used_for_transfer_branch(self) -> None:
        journeys = self.planner.plan(
            self.query(
                origins=frozenset({"甲城站"}),
                destinations=frozenset({"乙城站"}),
                max_transfers=1,
            )
        )
        self.assertIn(("G100",), [item.train_numbers for item in journeys])
        self.assertFalse(
            any(
                journey.transfers and journey.train_numbers[0] == "G100"
                for journey in journeys
            )
        )

    def test_direct_train_is_not_used_as_a_later_transfer_leg(self) -> None:
        def moment(hour: int, minute: int) -> datetime:
            return datetime(2026, 9, 20, hour, minute)

        services = (
            TrainService("G1", TRAVEL_DATE, (
                Stop("A", None, moment(8, 0)),
                Stop("X", moment(8, 30), moment(8, 35)),
                Stop("B", moment(9, 0), None),
            )),
            TrainService("D1", TRAVEL_DATE, (
                Stop("A", None, moment(8, 0)),
                Stop("X", moment(8, 20), None),
            )),
            TrainService("K1", TRAVEL_DATE, (
                Stop("X", None, moment(8, 50)),
                Stop("B", moment(9, 20), None),
            )),
            TrainService("G2", TRAVEL_DATE, (
                Stop("A", None, moment(8, 5)),
                Stop("B", moment(8, 50), None),
            )),
        )
        planner = JourneyPlanner(services)
        query = Query(
            travel_date=TRAVEL_DATE,
            origins=frozenset({"A"}),
            destinations=frozenset({"B"}),
            max_transfers=1,
        )
        journeys = planner.plan(query)
        self.assertIn(("G1",), [journey.train_numbers for journey in journeys])
        self.assertIn(("D1", "K1"), [journey.train_numbers for journey in journeys])
        self.assertFalse(any(
            journey.transfers and "G1" in journey.train_numbers
            for journey in journeys
        ))
        limited = planner.plan(Query(
            travel_date=TRAVEL_DATE,
            origins=frozenset({"A"}),
            destinations=frozenset({"B"}),
            max_transfers=1,
            limit=2,
        ))
        self.assertEqual({0, 1}, {journey.transfers for journey in limited})

    def test_train_reaching_destination_may_transfer_when_required_p_is_missing(self) -> None:
        def moment(hour: int, minute: int) -> datetime:
            return datetime(2026, 9, 20, hour, minute)

        services = (
            TrainService(
                "D1",
                TRAVEL_DATE,
                (
                    Stop("X", None, moment(8, 0)),
                    Stop("M", moment(8, 30), moment(8, 32)),
                    Stop("Y", moment(9, 30), None),
                ),
            ),
            TrainService(
                "D2",
                TRAVEL_DATE,
                (
                    Stop("M", None, moment(8, 50)),
                    Stop("P", moment(9, 10), None),
                ),
            ),
            TrainService(
                "D3",
                TRAVEL_DATE,
                (
                    Stop("P", None, moment(9, 30)),
                    Stop("Y", moment(10, 0), None),
                ),
            ),
        )
        journeys = JourneyPlanner(services).plan(
            Query(
                travel_date=TRAVEL_DATE,
                origins=frozenset({"X"}),
                destinations=frozenset({"Y"}),
                required_station_groups=(frozenset({"P"}),),
                max_transfers=2,
                min_transfer=timedelta(minutes=10),
                max_transfer=timedelta(minutes=30),
            )
        )
        self.assertEqual(
            [("D1", "D2", "D3")], [journey.train_numbers for journey in journeys]
        )

    def test_ordered_station_groups_match_one_station_from_each_group(self) -> None:
        journeys = self.planner.plan(
            self.query(
                origins=frozenset({"甲城站"}),
                destinations=frozenset({"乙城东站"}),
                required_station_groups=(
                    frozenset({"甲城东站", "不存在的备选站"}),
                    frozenset({"中转站"}),
                    frozenset({"乙城站"}),
                ),
                max_transfers=0,
            )
        )
        self.assertEqual([("G100",)], [item.train_numbers for item in journeys])

    def test_ordered_station_groups_reject_wrong_visit_order(self) -> None:
        journeys = self.planner.plan(
            self.query(
                origins=frozenset({"甲城站"}),
                destinations=frozenset({"乙城东站"}),
                required_station_groups=(
                    frozenset({"乙城站"}),
                    frozenset({"中转站"}),
                ),
                max_transfers=0,
            )
        )
        self.assertEqual([], journeys)

    def test_origin_and_destination_groups_are_each_required_but_unordered(self) -> None:
        journeys = self.planner.plan(
            self.query(
                origins=frozenset({"甲城站", "甲城东站"}),
                destinations=frozenset({"乙城站", "乙城东站"}),
                origin_station_groups=(
                    frozenset({"甲城东站"}),
                    frozenset({"甲城站"}),
                ),
                destination_station_groups=(
                    frozenset({"乙城东站"}),
                    frozenset({"乙城站"}),
                ),
                max_transfers=0,
            )
        )
        self.assertEqual([("G100",)], [item.train_numbers for item in journeys])

    def test_merges_equivalent_origin_and_destination_stations(self) -> None:
        journeys = self.planner.plan(self.query(max_transfers=0))
        direct = next(item for item in journeys if item.train_numbers == ("G100",))
        self.assertEqual(
            {"甲城站", "甲城东站"},
            {item.station for item in direct.origin_options},
        )
        self.assertEqual(
            {"乙城站", "乙城东站"},
            {item.station for item in direct.destination_options},
        )

    def test_train_type_filter_applies_to_every_leg(self) -> None:
        journeys = self.planner.plan(
            self.query(allowed_train_types=frozenset({"G"}))
        )
        self.assertTrue(journeys)
        self.assertTrue(
            all(leg.train_no.startswith("G") for item in journeys for leg in item.legs)
        )

    def test_old_and_new_type_modes_keep_other_meaning_distinct(self) -> None:
        stops = (
            Stop("甲城站", None, datetime(2026, 9, 20, 8)),
            Stop("乙城站", datetime(2026, 9, 20, 9), None),
        )
        old_other = self.query(
            allowed_train_types=frozenset({"OTHER"}), train_type_mode="old"
        )
        new_other = self.query(
            allowed_train_types=frozenset({"OTHER"}), train_type_mode="new"
        )
        current_other = self.query(allowed_train_types=frozenset({"OTHER"}))
        for prefix in ("X", "S", "N", "V", "Y"):
            service = TrainService(f"{prefix}1", TRAVEL_DATE, stops)
            self.assertTrue(old_other.accepts_train(service))
            self.assertFalse(new_other.accepts_train(service))
            self.assertTrue(
                self.query(
                    allowed_train_types=frozenset({prefix}), train_type_mode="new"
                ).accepts_train(service)
            )
        self.assertTrue(new_other.accepts_train(TrainService("Q1", TRAVEL_DATE, stops)))
        for prefix in ("T", "K", "X", "S", "Q"):
            self.assertTrue(current_other.accepts_train(TrainService(f"{prefix}1", TRAVEL_DATE, stops)))
        for prefix in ("G", "D", "C", "Z", "N", "V", "Y"):
            self.assertFalse(current_other.accepts_train(TrainService(f"{prefix}1", TRAVEL_DATE, stops)))

    def test_train_type_mode_must_be_known(self) -> None:
        with self.assertRaisesRegex(ValueError, "train_type_mode"):
            self.query(train_type_mode="future")

    def test_minimum_transfer_time_is_respected(self) -> None:
        journeys = self.planner.plan(
            self.query(min_transfer=timedelta(minutes=25))
        )
        self.assertNotIn(("D200", "G201"), [item.train_numbers for item in journeys])

    def test_cross_midnight_transfer(self) -> None:
        journeys = self.planner.plan(
            self.query(
                origins=frozenset({"甲城站"}),
                destinations=frozenset({"夜终点"}),
                departure_start=datetime(2026, 9, 20, 22),
                max_transfers=1,
            )
        )
        self.assertEqual(1, len(journeys))
        self.assertEqual(("K901", "D902"), journeys[0].train_numbers)
        self.assertEqual(datetime(2026, 9, 21, 1, 30), journeys[0].arrival)

    def test_departure_and_arrival_windows(self) -> None:
        journeys = self.planner.plan(
            self.query(
                departure_start=datetime(2026, 9, 20, 8, 20),
                departure_end=datetime(2026, 9, 20, 9),
                arrival_end=datetime(2026, 9, 20, 10, 25),
            )
        )
        self.assertEqual([("D200", "G201")], [item.train_numbers for item in journeys])

    def test_unreachable_returns_empty_list(self) -> None:
        journeys = self.planner.plan(
            self.query(destinations=frozenset({"不存在站"}))
        )
        self.assertEqual([], journeys)

    def test_limit_is_applied_after_ranking(self) -> None:
        services = []
        for minute in range(51):
            departure = datetime(2026, 9, 20, 6, 0) + timedelta(minutes=minute)
            services.append(
                TrainService(
                    train_no=f"G{minute:03d}",
                    service_date=TRAVEL_DATE,
                    stops=(
                        Stop("A", None, departure),
                        Stop("B", departure + timedelta(hours=2, minutes=-minute), None),
                    ),
                )
            )
        journeys = JourneyPlanner(services).plan(
            Query(
                travel_date=TRAVEL_DATE,
                origins=frozenset({"A"}),
                destinations=frozenset({"B"}),
                max_transfers=0,
                limit=50,
            )
        )
        self.assertEqual(50, len(journeys))
        self.assertNotIn(("G000",), [item.train_numbers for item in journeys])

    def test_small_dataset_keeps_two_transfer_route_complete(self) -> None:
        services = (
            TrainService(
                "G801",
                TRAVEL_DATE,
                (
                    Stop("A", None, datetime(2026, 9, 20, 8, 0)),
                    Stop("X", datetime(2026, 9, 20, 9, 0), None),
                ),
            ),
            TrainService(
                "G802",
                TRAVEL_DATE,
                (
                    Stop("X", None, datetime(2026, 9, 20, 9, 20)),
                    Stop("Y", datetime(2026, 9, 20, 10, 0), None),
                ),
            ),
            TrainService(
                "G803",
                TRAVEL_DATE,
                (
                    Stop("Y", None, datetime(2026, 9, 20, 10, 20)),
                    Stop("B", datetime(2026, 9, 20, 11, 0), None),
                ),
            ),
        )
        journeys = JourneyPlanner(services).plan(
            Query(
                travel_date=TRAVEL_DATE,
                origins=frozenset({"A"}),
                destinations=frozenset({"B"}),
                max_transfers=2,
            )
        )
        self.assertEqual([("G801", "G802", "G803")], [item.train_numbers for item in journeys])

    def test_large_dataset_selects_busy_stations_as_transfer_hubs(self) -> None:
        services = []
        base = datetime(2026, 9, 20, 8, 0)
        for station_index in range(257):
            for trip_index in range(3):
                departure = base + timedelta(minutes=trip_index)
                services.append(
                    TrainService(
                        f"G{station_index:03d}{trip_index}",
                        TRAVEL_DATE,
                        (
                            Stop(f"枢纽{station_index:03d}", None, departure),
                            Stop("共同终点", departure + timedelta(minutes=5), None),
                        ),
                    )
                )
        services.append(
            TrainService(
                "K999",
                TRAVEL_DATE,
                (
                    Stop("小站", None, base),
                    Stop("共同终点", base + timedelta(minutes=10), None),
                ),
            )
        )

        planner = JourneyPlanner(services)

        self.assertIn("枢纽000", planner._transfer_hubs)
        self.assertIn("枢纽256", planner._transfer_hubs)
        self.assertNotIn("小站", planner._transfer_hubs)


class QueryValidationTests(unittest.TestCase):
    def test_defaults_to_direct_journeys(self) -> None:
        query = Query(
            travel_date=TRAVEL_DATE,
            origins=frozenset({"甲城站"}),
            destinations=frozenset({"乙城站"}),
        )
        self.assertEqual(0, query.max_transfers)
        self.assertEqual(timedelta(minutes=60), query.max_transfer)
        self.assertEqual(50, query.limit)

    def test_rejects_overlapping_station_sets(self) -> None:
        with self.assertRaisesRegex(ValueError, "overlap"):
            Query(
                travel_date=TRAVEL_DATE,
                origins=frozenset({"A"}),
                destinations=frozenset({"A"}),
            )

    def test_rejects_more_than_three_transfers(self) -> None:
        with self.assertRaisesRegex(ValueError, "between 0 and 3"):
            Query(
                travel_date=TRAVEL_DATE,
                origins=frozenset({"A"}),
                destinations=frozenset({"B"}),
                max_transfers=4,
            )


if __name__ == "__main__":
    unittest.main()
