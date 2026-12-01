import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from ticket_plan.models import TrainService
from ticket_plan.providers import JsonTimetableProvider, timetable_document
from ticket_plan.rail12306 import (
    LEFT_TICKET_INIT_URL,
    STATION_URL,
    STOP_QUERY_URL,
    CachedHttpClient,
    HttpFetchError,
    Rail12306Client,
    Rail12306Provider,
    SessionRequiredError,
    StationCatalog,
    StationRecord,
    TrainReference,
    TransportResponse,
    parse_left_ticket,
    parse_station_names,
    parse_train_stops,
)


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_json(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class MappingTransport:
    def __init__(self, responses: dict[str, bytes]):
        self.responses = responses
        self.calls: list[str] = []

    def get(self, url: str, headers: object, timeout: float) -> TransportResponse:
        self.calls.append(url)
        for marker, body in self.responses.items():
            if marker in url:
                content_type = (
                    "application/json" if body.lstrip().startswith(b"{") else "text/html"
                )
                if "station_name.js" in marker:
                    content_type = "application/javascript"
                return TransportResponse(200, {"Content-Type": content_type}, body)
        raise HttpFetchError(f"unexpected URL: {url}")


class SequenceTransport:
    def __init__(self, results: list[TransportResponse | Exception]):
        self.results = results
        self.calls = 0

    def get(self, url: str, headers: object, timeout: float) -> TransportResponse:
        result = self.results[self.calls]
        self.calls += 1
        if isinstance(result, Exception):
            raise result
        return result


class SessionAwareTransport:
    def __init__(self, *, reject_first_query: bool = False):
        self.reject_first_query = reject_first_query
        self.calls: list[str] = []
        self.init_count = 0
        self.query_count = 0

    def get(self, url: str, headers: object, timeout: float) -> TransportResponse:
        self.calls.append(url)
        if "leftTicket/init" in url:
            self.init_count += 1
            return TransportResponse(
                200,
                {"Content-Type": "text/html"},
                fixture_bytes("left_ticket_init.html"),
            )
        if "leftTicket/queryG" in url:
            self.query_count += 1
            if self.reject_first_query and self.query_count == 1:
                return TransportResponse(
                    200,
                    {"Content-Type": "text/html"},
                    b"<!DOCTYPE html><html><title>login</title></html>",
                )
            return TransportResponse(
                200,
                {"Content-Type": "application/json"},
                fixture_bytes("left_ticket.json"),
            )
        raise HttpFetchError(f"unexpected URL: {url}")


class ParserContractTests(unittest.TestCase):
    def test_station_catalog_expands_station_and_city(self) -> None:
        catalog = parse_station_names(
            (FIXTURES / "station_name.js").read_text(encoding="utf-8")
        )
        self.assertEqual(["JAA"], [item.code for item in catalog.expand("甲城站")])
        self.assertEqual(
            {"JAA", "JAB"}, {item.code for item in catalog.expand("甲城")}
        )

    def test_station_name_wins_over_same_named_city_for_exact_endpoint(self) -> None:
        catalog = StationCatalog(
            (
                StationRecord("wh", "武汉", "WHN", "wuhan", "wh", "武汉"),
                StationRecord(
                    "whz", "武汉北", "WBN", "wuhanbei", "whb", "武汉"
                ),
            )
        )

        self.assertEqual(
            {"WHN", "WBN"}, {item.code for item in catalog.expand("武汉")}
        )
        self.assertEqual(
            ["WHN"],
            [item.code for item in catalog.expand("武汉", prefer_station=True)],
        )
        self.assertEqual(
            ["WHN"],
            [
                item.code
                for item in catalog.expand_many(("武汉",), prefer_station=True)
            ],
        )

    def test_left_ticket_snapshot_parses_minimum_identifiers(self) -> None:
        references = parse_left_ticket(fixture_json("left_ticket.json"))
        self.assertEqual(1, len(references))
        self.assertEqual("240000G53106", references[0].internal_train_no)
        self.assertEqual(date(2026, 9, 20), references[0].service_date)

    def test_stop_snapshot_infers_midnight_rollover(self) -> None:
        reference = TrainReference(
            internal_train_no="240000G53106",
            train_no="G531",
            from_code="JAA",
            to_code="YBB",
            service_date=date(2026, 9, 20),
        )
        service = parse_train_stops(fixture_json("train_stops.json"), reference)
        self.assertEqual(datetime(2026, 9, 20, 23, 30), service.stops[0].departure)
        self.assertEqual(datetime(2026, 9, 21, 0, 10), service.stops[1].arrival)
        self.assertEqual(datetime(2026, 9, 21, 1, 30), service.stops[-1].arrival)
        self.assertIsNone(service.stops[-1].departure)

    def test_html_login_page_is_not_accepted_as_json(self) -> None:
        with self.assertRaisesRegex(SessionRequiredError, "登录页面"):
            Rail12306Client._validate_json(b"<!DOCTYPE html><html></html>", "text/html")


class CacheTests(unittest.TestCase):
    def test_clear_cache_removes_only_managed_response_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            key = "a" * 64
            (cache / f"{key}.body").write_bytes(b"body")
            (cache / f"{key}.json").write_text("{}", encoding="utf-8")
            unrelated = cache / "keep.txt"
            unrelated.write_text("keep", encoding="utf-8")
            client = CachedHttpClient(cache, min_interval=0, retries=0)

            removed = client.clear_cache()

            self.assertEqual(2, removed)
            self.assertEqual([unrelated], list(cache.iterdir()))

    def test_prune_before_removes_only_past_travel_dates(self) -> None:
        response = TransportResponse(200, {"Content-Type": "application/json"}, b"{}")
        transport = SequenceTransport([response, response, response, response])
        with tempfile.TemporaryDirectory() as directory:
            client = CachedHttpClient(
                directory,
                transport=transport,
                min_interval=0,
                retries=0,
            )
            validator = Rail12306Client._validate_json
            past_url = (
                "https://example.test/query?leftTicketDTO.train_date=2026-09-20"
            )
            past_stop_url = (
                "https://example.test/stops?depart_date=2026-09-20"
            )
            today_url = (
                "https://example.test/query?leftTicketDTO.train_date=2026-09-21"
            )
            undated_url = "https://example.test/station_name.js"
            for url in (past_url, past_stop_url, today_url, undated_url):
                client.get(url, ttl=timedelta(hours=1), validator=validator)

            removed = client.prune_before(date(2026, 9, 21))

            self.assertEqual(4, removed)
            self.assertFalse(client._cache_paths(past_url)[0].exists())
            self.assertFalse(client._cache_paths(past_url)[1].exists())
            self.assertFalse(client._cache_paths(past_stop_url)[0].exists())
            self.assertFalse(client._cache_paths(past_stop_url)[1].exists())
            self.assertTrue(client._cache_paths(today_url)[0].exists())
            self.assertTrue(client._cache_paths(today_url)[1].exists())
            self.assertTrue(client._cache_paths(undated_url)[0].exists())
            self.assertTrue(client._cache_paths(undated_url)[1].exists())

    def test_station_catalog_is_parsed_only_once_per_client(self) -> None:
        response = TransportResponse(
            200,
            {"Content-Type": "application/javascript"},
            fixture_bytes("station_name.js"),
        )
        transport = SequenceTransport([response])
        with tempfile.TemporaryDirectory() as directory:
            client = Rail12306Client(
                CachedHttpClient(
                    directory,
                    transport=transport,
                    min_interval=0,
                    retries=0,
                )
            )
            first = client.station_catalog()
            second = client.station_catalog()

        self.assertIs(first, second)
        self.assertEqual(1, transport.calls)

    def test_fresh_cache_avoids_second_network_request(self) -> None:
        response = TransportResponse(200, {"Content-Type": "application/json"}, b"{}")
        transport = SequenceTransport([response])
        with tempfile.TemporaryDirectory() as directory:
            client = CachedHttpClient(
                directory,
                transport=transport,
                min_interval=0,
                retries=0,
            )
            validator = Rail12306Client._validate_json
            first = client.get("https://example.test/data", ttl=timedelta(hours=1), validator=validator)
            second = client.get("https://example.test/data", ttl=timedelta(hours=1), validator=validator)
        self.assertFalse(first.from_cache)
        self.assertTrue(second.from_cache)
        self.assertEqual(1, transport.calls)

    def test_expired_valid_cache_is_used_after_network_failure(self) -> None:
        first_time = datetime(2026, 9, 20, tzinfo=timezone.utc)
        current = [first_time]
        response = TransportResponse(200, {"Content-Type": "application/json"}, b"{}")
        transport = SequenceTransport([response, HttpFetchError("offline")])
        with tempfile.TemporaryDirectory() as directory:
            client = CachedHttpClient(
                directory,
                transport=transport,
                min_interval=0,
                retries=0,
                now=lambda: current[0],
            )
            validator = Rail12306Client._validate_json
            client.get("https://example.test/data", ttl=timedelta(minutes=5), validator=validator)
            current[0] += timedelta(hours=1)
            fallback = client.get(
                "https://example.test/data",
                ttl=timedelta(minutes=5),
                validator=validator,
            )
        self.assertTrue(fallback.from_cache)
        self.assertTrue(fallback.stale)

    def test_non_retryable_http_error_fails_immediately(self) -> None:
        response = TransportResponse(404, {"Content-Type": "text/html"}, b"missing")
        transport = SequenceTransport([response])
        with tempfile.TemporaryDirectory() as directory:
            client = CachedHttpClient(
                directory,
                transport=transport,
                min_interval=0,
                retries=2,
                sleeper=lambda delay: None,
            )
            with self.assertRaisesRegex(HttpFetchError, "HTTP 404"):
                client.get(
                    "https://example.test/missing",
                    ttl=timedelta(hours=1),
                    validator=Rail12306Client._validate_json,
                )
        self.assertEqual(1, transport.calls)


class ProviderContractTests(unittest.TestCase):
    def test_pair_query_cache_ttl_is_thirty_minutes(self) -> None:
        client = Rail12306Client(Mock())
        with patch.object(
            client,
            "discover_left_ticket_url",
            return_value="https://example.test/query",
        ), patch.object(
            client,
            "_get_json",
            return_value=fixture_json("left_ticket.json"),
        ) as get_json:
            references = client.query_pair(date(2026, 9, 20), "JAA", "YBB")

        self.assertEqual(1, len(references))
        self.assertEqual(timedelta(minutes=30), get_json.call_args.kwargs["ttl"])

    def test_new_client_refreshes_cached_init_to_seed_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first_transport = MappingTransport(
                {"leftTicket/init": fixture_bytes("left_ticket_init.html")}
            )
            Rail12306Client(
                CachedHttpClient(
                    directory,
                    transport=first_transport,
                    min_interval=0,
                    retries=0,
                )
            ).discover_left_ticket_url()

            second_transport = SessionAwareTransport()
            references = Rail12306Client(
                CachedHttpClient(
                    directory,
                    transport=second_transport,
                    min_interval=0,
                    retries=0,
                )
            ).query_pair(date(2026, 9, 20), "JAA", "YBB")

        self.assertEqual(1, len(references))
        self.assertEqual(1, second_transport.init_count)
        self.assertEqual(1, second_transport.query_count)

    def test_login_html_refreshes_session_and_retries_once(self) -> None:
        transport = SessionAwareTransport(reject_first_query=True)
        with tempfile.TemporaryDirectory() as directory:
            references = Rail12306Client(
                CachedHttpClient(
                    directory,
                    transport=transport,
                    min_interval=0,
                    retries=0,
                )
            ).query_pair(date(2026, 9, 20), "JAA", "YBB")

        self.assertEqual(1, len(references))
        self.assertEqual(2, transport.init_count)
        self.assertEqual(2, transport.query_count)

    def test_persistent_login_html_is_not_retried_indefinitely(self) -> None:
        init_response = TransportResponse(
            200,
            {"Content-Type": "text/html"},
            fixture_bytes("left_ticket_init.html"),
        )
        login_response = TransportResponse(
            200,
            {"Content-Type": "text/html"},
            b"<!DOCTYPE html><html><title>login</title></html>",
        )
        transport = SequenceTransport(
            [init_response, login_response, init_response, login_response]
        )
        with tempfile.TemporaryDirectory() as directory:
            client = Rail12306Client(
                CachedHttpClient(
                    directory,
                    transport=transport,
                    min_interval=0,
                    retries=0,
                )
            )
            with self.assertRaisesRegex(SessionRequiredError, "登录页面"):
                client.query_pair(date(2026, 9, 20), "JAA", "YBB")

        self.assertEqual(4, transport.calls)

    def test_discovered_query_path_is_relative_to_otn_root(self) -> None:
        transport = MappingTransport(
            {"leftTicket/init": fixture_bytes("left_ticket_init.html")}
        )
        with tempfile.TemporaryDirectory() as directory:
            client = Rail12306Client(
                CachedHttpClient(
                    directory,
                    transport=transport,
                    min_interval=0,
                    retries=0,
                )
            )
            endpoint = client.discover_left_ticket_url()
        self.assertEqual("https://kyfw.12306.cn/otn/leftTicket/queryG", endpoint)

    def test_provider_builds_normalized_snapshot_without_live_network(self) -> None:
        transport = MappingTransport(
            {
                "station_name.js": fixture_bytes("station_name.js"),
                "leftTicket/init": fixture_bytes("left_ticket_init.html"),
                "leftTicket/queryG": fixture_bytes("left_ticket.json"),
                "queryByTrainNo": fixture_bytes("train_stops.json"),
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            http = CachedHttpClient(
                Path(directory) / "cache",
                transport=transport,
                min_interval=0,
                retries=0,
            )
            provider = Rail12306Provider(
                Rail12306Client(http),
                travel_date=date(2026, 9, 20),
                origins=("甲城站",),
                destinations=("乙城站",),
                include_next_day=False,
            )
            services = provider.load()
            snapshot = Path(directory) / "snapshot.json"
            snapshot.write_text(
                json.dumps(timetable_document(services), ensure_ascii=False),
                encoding="utf-8",
            )
            round_trip = JsonTimetableProvider(snapshot).load()
        self.assertEqual(1, len(services))
        self.assertEqual(services, round_trip)
        self.assertEqual(4, provider.metadata.response_count)

    def test_exact_endpoints_filter_city_expansion_before_stop_queries(self) -> None:
        catalog = parse_station_names(fixture_bytes("station_name.js").decode("utf-8"))
        exact = TrainReference(
            internal_train_no="exact",
            train_no="G1",
            from_code="JAA",
            to_code="YBB",
            service_date=date(2026, 9, 20),
        )
        expanded_origin = TrainReference(
            internal_train_no="expanded-origin",
            train_no="G2",
            from_code="JAB",
            to_code="YBB",
            service_date=date(2026, 9, 20),
        )
        expanded_destination = TrainReference(
            internal_train_no="expanded-destination",
            train_no="G3",
            from_code="JAA",
            to_code="MID",
            service_date=date(2026, 9, 20),
        )
        client = Mock()
        client.station_catalog.return_value = catalog
        client.query_pair.return_value = (
            expanded_origin,
            exact,
            expanded_destination,
        )
        client.train_stops.side_effect = lambda reference: parse_train_stops(
            fixture_json("train_stops.json"), reference
        )
        provider = Rail12306Provider(
            client,
            travel_date=date(2026, 9, 20),
            origins=("甲城站",),
            destinations=("乙城站",),
            include_next_day=False,
            exact_endpoints=True,
        )

        services = provider.load()

        self.assertEqual(1, len(services))
        client.query_pair.assert_called_once_with(
            date(2026, 9, 20), "JAA", "YBB"
        )
        client.train_stops.assert_called_once_with(exact)

    def test_whole_city_query_accepts_member_station_but_keeps_other_endpoint_exact(self) -> None:
        catalog = parse_station_names(fixture_bytes("station_name.js").decode().replace(
            "|甲城站|", "|甲城|"
        ))
        members = catalog.complete_city_queries(["甲城", "甲城东站"])
        self.assertEqual({"甲城": ("甲城", "甲城东站")}, members)
        self.assertEqual({}, catalog.complete_city_queries(["甲城"]))
        day = date(2026, 9, 20)
        east = TrainReference("east", "G2", "JAB", "YBB", day)
        outside = TrainReference("outside", "G3", "JAB", "MID", day)
        client = Mock()
        client.station_catalog.return_value = catalog
        client.query_pair.return_value = (east, outside)
        client.train_stops.side_effect = lambda ref: parse_train_stops(fixture_json("train_stops.json"), ref)
        provider = Rail12306Provider(
            client, travel_date=day, origins=["甲城"], destinations=["乙城站"],
            exact_endpoints=True, endpoint_members=members,
        )
        provider.load()
        client.query_pair.assert_called_once_with(day, "JAA", "YBB")
        client.train_stops.assert_called_once_with(east)
        self.assertEqual(set(members["甲城"]), set(provider.resolved_origins))

    def test_stop_details_follow_static_priority_and_publish_progress(self) -> None:
        catalog = parse_station_names(fixture_bytes("station_name.js").decode("utf-8"))
        slower = TrainReference(
            "slower", "G2", "JAA", "YBB", date(2026, 9, 20)
        )
        better = TrainReference(
            "better", "G1", "JAA", "YBB", date(2026, 9, 20)
        )
        client = Mock()
        client.station_catalog.return_value = catalog
        client.query_pair.return_value = (slower, better)
        client.train_stops.side_effect = lambda reference: parse_train_stops(
            fixture_json("train_stops.json"), reference
        )
        published: list[str] = []
        provider = Rail12306Provider(
            client,
            travel_date=date(2026, 9, 20),
            origins=("甲城站",),
            destinations=("乙城站",),
            include_next_day=False,
            service_priority={"G1": 0, "G2": 1},
            on_service=lambda service: published.append(service.train_no),
        )

        provider.load()

        self.assertEqual(
            [better, slower],
            [call.args[0] for call in client.train_stops.call_args_list],
        )
        self.assertEqual(["G1", "G2"], published)

    def test_allowed_service_numbers_fetch_only_target_static_train(self) -> None:
        catalog = parse_station_names(fixture_bytes("station_name.js").decode("utf-8"))
        target = TrainReference(
            "target", "G1/G11", "JAA", "YBB", date(2026, 9, 20)
        )
        unrelated = TrainReference(
            "unrelated", "G2", "JAA", "YBB", date(2026, 9, 20)
        )
        client = Mock()
        client.station_catalog.return_value = catalog
        client.query_pair.return_value = (unrelated, target)
        client.train_stops.side_effect = lambda reference: parse_train_stops(
            fixture_json("train_stops.json"), reference
        )
        provider = Rail12306Provider(
            client,
            travel_date=date(2026, 9, 20),
            origins=("甲城站",),
            destinations=("乙城站",),
            include_next_day=False,
            allowed_service_numbers=("G11",),
        )

        provider.load()

        client.train_stops.assert_called_once_with(target)

    def test_same_internal_train_merges_public_numbers_with_slash(self) -> None:
        catalog = parse_station_names(fixture_bytes("station_name.js").decode("utf-8"))
        first_number = TrainReference(
            "physical-train", "G1", "JAA", "YBB", date(2026, 9, 20)
        )
        second_number = TrainReference(
            "physical-train", "G2", "JAA", "YBB", date(2026, 9, 20)
        )
        client = Mock()
        client.station_catalog.return_value = catalog
        client.query_pair.return_value = (first_number, second_number)
        client.train_stops.side_effect = lambda reference: parse_train_stops(
            fixture_json("train_stops.json"), reference
        )
        provider = Rail12306Provider(
            client,
            travel_date=date(2026, 9, 20),
            origins=("甲城站",),
            destinations=("乙城站",),
            include_next_day=False,
        )

        services = provider.load()

        self.assertEqual(1, len(services))
        self.assertEqual("G1/G2", services[0].train_no)
        self.assertEqual("physical-train", services[0].service_id)
        requested_reference = client.train_stops.call_args.args[0]
        self.assertEqual("G1/G2", requested_reference.train_no)

    def test_provider_stops_before_requesting_remaining_train_details(self) -> None:
        catalog = parse_station_names(fixture_bytes("station_name.js").decode("utf-8"))
        references = (
            TrainReference("first", "G1", "JAA", "YBB", date(2026, 9, 20)),
            TrainReference("second", "G2", "JAA", "YBB", date(2026, 9, 20)),
        )
        client = Mock()
        client.station_catalog.return_value = catalog
        client.query_pair.return_value = references
        client.train_stops.side_effect = lambda reference: parse_train_stops(
            fixture_json("train_stops.json"), reference
        )
        stopped = False

        def publish(service: TrainService) -> None:
            nonlocal stopped
            stopped = True

        provider = Rail12306Provider(
            client,
            travel_date=date(2026, 9, 20),
            origins=("甲城站",),
            destinations=("乙城站",),
            include_next_day=False,
            on_service=publish,
            should_stop=lambda: stopped,
        )

        services = provider.load()

        self.assertEqual(1, len(services))
        client.train_stops.assert_called_once_with(references[0])

    def test_stalled_search_checks_all_static_missing_trains_before_resuming(self) -> None:
        catalog = parse_station_names(fixture_bytes("station_name.js").decode("utf-8"))
        best = TrainReference("best", "G1", "JAA", "YBB", date(2026, 9, 20))
        remaining = TrainReference("remaining", "G2", "JAA", "YBB", date(2026, 9, 20))
        unseen_one = TrainReference("unseen-1", "X1", "JAA", "YBB", date(2026, 9, 20))
        unseen_two = TrainReference("unseen-2", "X2", "JAA", "YBB", date(2026, 9, 20))
        client = Mock()
        client.station_catalog.return_value = catalog
        client.query_pair.return_value = (remaining, unseen_one, best, unseen_two)
        client.train_stops.side_effect = lambda reference: parse_train_stops(
            fixture_json("train_stops.json"), reference
        )
        stalled = False

        def publish(service: TrainService) -> None:
            nonlocal stalled
            stalled = True

        provider = Rail12306Provider(
            client,
            travel_date=date(2026, 9, 20),
            origins=("甲城站",),
            destinations=("乙城站",),
            include_next_day=False,
            service_priority={"G1": 0, "G2": 1},
            known_service_numbers={"G1", "G2"},
            on_service=publish,
            should_prioritize_unseen=lambda: stalled,
        )

        provider.load()

        self.assertEqual(
            [best, unseen_one, unseen_two, remaining],
            [call.args[0] for call in client.train_stops.call_args_list],
        )

    def test_exact_auto_via_filters_both_sides_before_stop_queries(self) -> None:
        catalog = parse_station_names(fixture_bytes("station_name.js").decode("utf-8"))
        exact_to_via = TrainReference(
            "to-via", "G1", "JAA", "MID", date(2026, 9, 20)
        )
        expanded_to_via = TrainReference(
            "wrong-to-via", "G2", "JAA", "JAB", date(2026, 9, 20)
        )
        exact_from_via = TrainReference(
            "from-via", "G3", "MID", "YBB", date(2026, 9, 20)
        )
        expanded_from_via = TrainReference(
            "wrong-from-via", "G4", "JAB", "YBB", date(2026, 9, 20)
        )
        client = Mock()
        client.station_catalog.return_value = catalog
        client.query_pair.side_effect = lambda query_date, source, target: {
            ("JAA", "MID"): (exact_to_via, expanded_to_via),
            ("JAA", "YBB"): (),
            ("MID", "YBB"): (exact_from_via, expanded_from_via),
        }[(source, target)]
        client.train_stops.side_effect = lambda reference: parse_train_stops(
            fixture_json("train_stops.json"), reference
        )
        provider = Rail12306Provider(
            client,
            travel_date=date(2026, 9, 20),
            origins=("甲城站",),
            destinations=("乙城站",),
            via_stations=("中转站",),
            include_next_day=False,
            exact_endpoints=True,
            exact_vias=True,
        )

        provider.load()

        loaded = {item.args[0] for item in client.train_stops.call_args_list}
        self.assertEqual({exact_to_via, exact_from_via}, loaded)

    def test_pair_limit_is_checked_before_train_queries(self) -> None:
        transport = MappingTransport(
            {
                "station_name.js": fixture_bytes("station_name.js"),
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            provider = Rail12306Provider(
                Rail12306Client(
                    CachedHttpClient(
                        directory,
                        transport=transport,
                        min_interval=0,
                        retries=0,
                    )
                ),
                travel_date=date(2026, 9, 20),
                origins=("甲城",),
                destinations=("乙城站",),
                via_stations=("中转站",),
                max_pairs=1,
            )
            with self.assertRaisesRegex(Exception, "station pairs"):
                provider.load()
        self.assertEqual([STATION_URL], transport.calls)


if __name__ == "__main__":
    unittest.main()
