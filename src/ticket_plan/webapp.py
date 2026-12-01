"""Local-only HTTP UI for planning against normalized timetable snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import time as time_module
import uuid
import webbrowser
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import parse_qs, urlparse

from pypinyin import Style, lazy_pinyin

from .gtfs import GtfsDataError, GtfsTimetableProvider, download_latest, timetable_from_archive
from .models import (
    Journey,
    Query,
    TrainService,
    merge_train_numbers,
    normalized_station_set,
)
from .planner import JourneyPlanner
from .providers import JsonTimetableProvider, TimetableDataError, timetable_document
from .rail12306 import (
    CachedHttpClient,
    Rail12306Client,
    Rail12306Error,
    Rail12306Provider,
    StationRecord,
)


MAX_REQUEST_BODY = 64 * 1024
LIVE_MAX_PAIRS = 24
MAX_ENDPOINT_STATIONS = 128
QUERY_POINTS_PER_BATCH = 4
LIVE_MAX_VIA_STATIONS = 5
ESTIMATED_HTTP_SECONDS = 2.0
UNSEEN_PRIORITY_STALL_SECONDS = 60
LIVE_PROGRESS_REPLAN_INTERVAL_SECONDS = 0.8
STATIC_UPDATE_INTERVAL_SECONDS = 12 * 60 * 60
STATIC_DIR = Path(__file__).with_name("web_static")


class WebInputError(ValueError):
    pass


def _selector_groups(
    payload: Mapping[str, object],
    key: str,
    legacy_key: str,
    label: str,
    *,
    max_stations: int,
) -> tuple[tuple[str, ...], ...]:
    raw = payload.get(key)
    if raw is None:
        raw = [payload.get(legacy_key)]
    if not isinstance(raw, list) or not raw or len(raw) > 8:
        raise WebInputError(f"{label}格式无效或组数超过限制")
    result: list[tuple[str, ...]] = []
    for index, items in enumerate(raw, start=1):
        if not isinstance(items, list):
            raise WebInputError(f"{label}{index}格式无效")
        values = tuple(
            dict.fromkeys(
                str(item).strip()
                for item in items
                if isinstance(item, str) and item.strip()
            )
        )
        if not values:
            raise WebInputError(f"请至少选择一个{label}{index}车站")
        if len(values) > max_stations or any(len(value) > 30 for value in values):
            raise WebInputError(f"{label}{index}车站数量或名称长度超过限制")
        result.append(values)
    seen: set[str] = set()
    for group in result:
        overlap = seen & set(group)
        if overlap:
            raise WebInputError("同一车站不能同时属于多个有序车站组（overlap）")
        seen.update(group)
    return tuple(result)


def _assert_disjoint_route_groups(
    origin_groups: tuple[tuple[str, ...], ...],
    destination_groups: tuple[tuple[str, ...], ...],
) -> None:
    seen: set[str] = set()
    for group in (*origin_groups, *destination_groups):
        overlap = seen & set(group)
        if overlap:
            raise WebInputError("同一车站不能同时属于多个有序车站组（overlap）")
        seen.update(group)


def _request_route_groups(
    payload: Mapping[str, object],
    *,
    max_waypoint_stations: int,
) -> tuple[
    tuple[tuple[str, ...], ...],
    tuple[tuple[str, ...], ...],
    tuple[tuple[str, ...], ...],
    tuple[tuple[str, ...], ...],
]:
    """Parse A/P/B groups while retaining compatibility with legacy A/B groups."""

    origin_groups = _selector_groups(
        payload, "origin_groups", "origins", "A", max_stations=MAX_ENDPOINT_STATIONS
    )
    destination_groups = _selector_groups(
        payload, "destination_groups", "destinations", "B", max_stations=MAX_ENDPOINT_STATIONS
    )
    waypoint_groups: tuple[tuple[str, ...], ...] = ()
    if "waypoint_groups" in payload:
        raw_waypoints = payload.get("waypoint_groups")
        if not isinstance(raw_waypoints, list) or len(raw_waypoints) > 8:
            raise WebInputError("P途径车站格式无效或组数超过限制")
        parsed: list[tuple[str, ...]] = []
        for index, items in enumerate(raw_waypoints, start=1):
            if not isinstance(items, list):
                raise WebInputError(f"P{index}格式无效")
            values = tuple(
                dict.fromkeys(
                    str(item).strip()
                    for item in items
                    if isinstance(item, str) and item.strip()
                )
            )
            if not values:
                raise WebInputError(f"请至少选择一个P{index}途径车站")
            if len(values) > max_waypoint_stations or any(len(value) > 30 for value in values):
                raise WebInputError(f"P{index}车站数量或名称长度超过限制")
            parsed.append(values)
        waypoint_groups = tuple(parsed)
        route_groups = (*origin_groups, *waypoint_groups, *destination_groups)
    else:
        route_groups = (*origin_groups, *destination_groups)
    _assert_disjoint_route_groups(route_groups, ())
    return origin_groups, waypoint_groups, destination_groups, route_groups


def _flatten_station_groups(
    groups: Sequence[Sequence[str]],
) -> tuple[str, ...]:
    return tuple(dict.fromkeys(station for group in groups for station in group))


@dataclass(frozen=True, slots=True)
class DatasetSnapshot:
    name: str
    services: tuple[TrainService, ...]
    stations: tuple[str, ...]
    groups: Mapping[str, tuple[str, ...]]
    dates: tuple[str, ...]
    metadata: Mapping[str, object]


class DatasetRepository:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir).resolve()
        self._cache: dict[str, tuple[int, int, DatasetSnapshot]] = {}

    def names(self) -> tuple[str, ...]:
        if not self.data_dir.is_dir():
            return ()
        return tuple(sorted(path.name for path in self.data_dir.glob("*.json") if path.is_file()))

    def summaries(self) -> list[dict[str, object]]:
        summaries: list[dict[str, object]] = []
        for name in self.names():
            try:
                snapshot = self.load(name)
                summaries.append(
                    {
                        "name": name,
                        "service_count": len(snapshot.services),
                        "station_count": len(snapshot.stations),
                        "dates": list(snapshot.dates),
                        "metadata": dict(snapshot.metadata),
                    }
                )
            except (OSError, ValueError, TimetableDataError) as exc:
                summaries.append({"name": name, "error": str(exc)})
        return summaries

    def load(self, name: str) -> DatasetSnapshot:
        path = self._safe_path(name)
        try:
            stat = path.stat()
        except OSError as exc:
            raise WebInputError(f"数据集不存在：{name}") from exc
        cached = self._cache.get(name)
        if cached and cached[:2] == (stat.st_mtime_ns, stat.st_size):
            return cached[2]
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WebInputError(f"无法读取数据集 {name}：{exc}") from exc
        if not isinstance(document, dict):
            raise WebInputError(f"数据集 {name} 的顶层必须是对象")
        services = JsonTimetableProvider(path).load()
        stations = tuple(
            sorted({stop.station for service in services for stop in service.stops})
        )
        metadata = document.get("metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
        groups = self._groups(document, metadata, stations)
        requested_date = metadata.get("queried_for")
        dates = {service.service_date.isoformat() for service in services}
        if isinstance(requested_date, str):
            dates.add(requested_date)
        snapshot = DatasetSnapshot(
            name=name,
            services=services,
            stations=stations,
            groups=groups,
            dates=tuple(sorted(dates)),
            metadata=metadata,
        )
        self._cache[name] = (stat.st_mtime_ns, stat.st_size, snapshot)
        return snapshot

    def _safe_path(self, name: str) -> Path:
        if not name or Path(name).name != name or Path(name).suffix.lower() != ".json":
            raise WebInputError("数据集名称无效")
        path = (self.data_dir / name).resolve()
        if path.parent != self.data_dir:
            raise WebInputError("数据集路径越界")
        return path

    @staticmethod
    def _groups(
        document: Mapping[str, object],
        metadata: Mapping[str, object],
        stations: tuple[str, ...],
    ) -> dict[str, tuple[str, ...]]:
        station_set = set(stations)
        raw_groups = document.get("city_groups")
        if not isinstance(raw_groups, dict):
            raw_groups = metadata.get("station_groups", {})
        result: dict[str, tuple[str, ...]] = {}
        assigned: set[str] = set()
        if isinstance(raw_groups, dict):
            for raw_name, raw_items in raw_groups.items():
                if not isinstance(raw_name, str) or not isinstance(raw_items, list):
                    continue
                items = tuple(
                    sorted(
                        {
                            item
                            for item in raw_items
                            if isinstance(item, str) and item in station_set
                        }
                    )
                )
                if items:
                    result[raw_name] = items
                    assigned.update(items)
        unassigned = tuple(sorted(station_set - assigned))
        if unassigned:
            result["其他车站"] = unassigned
        return result


class LiveDataService:
    """Serialized access to the experimental live adapter and its disk cache."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        today: Callable[[], date] = date.today,
        repository: DatasetRepository | None = None,
    ):
        self.data_dir = Path(data_dir).resolve()
        self._today = today
        self._lock = threading.Lock()
        self._catalog_payload: dict[str, object] | None = None
        self._last_cleanup_date: date | None = None
        self._static_repository = repository or DatasetRepository(self.data_dir)
        self._dated_static_cache: dict[tuple[int, int, date], DatasetSnapshot] = {}
        self._transfer_snapshot: DatasetSnapshot | None = None
        self._transfer_planner: JourneyPlanner | None = None
        self._transfer_planning_date: date | None = None
        self._last_static_service_ranks: dict[str, int] = {}
        self._last_static_service_numbers: set[str] = set()
        self._last_static_alias_groups: dict[str, str] = {}
        self._last_static_journey_specs: tuple[
            tuple[int, str, str, str], ...
        ] = ()
        self._last_static_train_combinations: tuple[tuple[str, ...], ...] = ()
        self._client = Rail12306Client(
            CachedHttpClient(
                self.data_dir / ".cache" / "12306",
                min_interval=1.0,
                timeout=12.0,
                retries=2,
                allow_stale=True,
            )
        )

    def _static_snapshot_for_date(self, travel_date: date) -> DatasetSnapshot | None:
        """Read the GTFS calendar for the requested day, reusing a small in-memory cache."""

        archive = self.data_dir / ".cache" / "gtfs" / "output_gtfs.zip"
        try:
            stat = archive.stat()
        except OSError:
            stat = None
        if stat is not None:
            key = (stat.st_mtime_ns, stat.st_size, travel_date)
            cached = self._dated_static_cache.get(key)
            if cached is not None:
                return cached
            try:
                provider = GtfsTimetableProvider(archive, service_date=travel_date)
                services = provider.load()
            except (GtfsDataError, OSError):
                pass
            else:
                stations = tuple(sorted({stop.station for service in services for stop in service.stops}))
                snapshot = DatasetSnapshot(
                    name="community-gtfs-latest.json",
                    services=services,
                    stations=stations,
                    groups={},
                    dates=(travel_date.isoformat(),),
                    metadata={"source": "community static GTFS", **provider.metadata},
                )
                if len(self._dated_static_cache) >= 3:
                    self._dated_static_cache.clear()
                self._dated_static_cache[key] = snapshot
                return snapshot
        try:
            snapshot = self._static_repository.load("community-gtfs-latest.json")
        except (OSError, ValueError, TimetableDataError):
            return None
        if (
            any(service.service_date == travel_date for service in snapshot.services)
            and all(
                travel_date <= service.service_date <= travel_date + timedelta(days=2)
                for service in snapshot.services
            )
        ):
            return snapshot
        return None

    def _static_snapshot_for_payload(self, payload: Mapping[str, object]) -> DatasetSnapshot | None:
        if payload.get("date") is None:
            try:
                return self._static_repository.load("community-gtfs-latest.json")
            except (OSError, ValueError, TimetableDataError):
                return None
        try:
            travel_date = date.fromisoformat(str(payload["date"]))
        except ValueError:
            return None
        return self._static_snapshot_for_date(travel_date)

    def catalog(self) -> dict[str, object]:
        today = self._today()
        if self._catalog_payload is not None and self._last_cleanup_date == today:
            return self._catalog_payload
        with self._lock:
            self._prune_expired_data(today)
            if self._catalog_payload is not None:
                return self._catalog_payload
            catalog = self._client.station_catalog()
            payload = self._catalog_document(catalog.stations)
            self._catalog_payload = payload
            return payload

    @staticmethod
    def _catalog_document(
        stations: Sequence[StationRecord],
    ) -> dict[str, object]:
        grouped: dict[str, list[StationRecord]] = {}
        for station in stations:
            grouped.setdefault(station.city, []).append(station)
        cities: list[dict[str, object]] = []
        for city, records in grouped.items():
            city_pinyin = "".join(lazy_pinyin(city)).lower()
            city_initials = "".join(
                lazy_pinyin(city, style=Style.FIRST_LETTER)
            ).lower()
            sort_key = city_pinyin or city
            initial = sort_key[0].upper() if sort_key[0].isascii() else "#"
            if not initial.isalpha():
                initial = "#"
            cities.append(
                {
                    "name": city,
                    "pinyin": city_pinyin,
                    "initials": city_initials,
                    "initial": initial,
                    "stations": [
                        {
                            "name": station.name,
                            "code": station.code,
                            "pinyin": station.pinyin,
                            "initials": station.initials,
                        }
                        for station in sorted(
                            records, key=lambda item: (item.pinyin, item.name)
                        )
                    ],
                }
            )
        cities.sort(
            key=lambda item: (
                item["initial"] == "#",
                item["initial"],
                item["pinyin"],
                item["name"],
            )
        )
        payload: dict[str, object] = {
            "cities": cities,
            "city_count": len(cities),
            "station_count": len(stations),
        }
        return payload

    def _endpoint_queries(
        self, groups: Sequence[tuple[str, ...]]
    ) -> tuple[list[tuple[str, ...]], dict[str, tuple[str, ...]]]:
        """Use one query point for a whole city, and batch individual stations."""
        batches = []
        city_members = {}
        for group in groups:
            points = group
            if len(group) > QUERY_POINTS_PER_BATCH:
                cities = self._client.station_catalog().complete_city_queries(group)
                city_members.update(cities)
                represented = {station for members in cities.values() for station in members}
                points = tuple(name for name in group if name not in represented or name in cities)
            batches.extend(
                points[start:start + QUERY_POINTS_PER_BATCH]
                for start in range(0, len(points), QUERY_POINTS_PER_BATCH)
            )
        return batches, city_members

    def sync(
        self,
        payload: object,
        *,
        progress_callback: Callable[[tuple[TrainService, ...]], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        should_prioritize_unseen: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise WebInputError("实际数据请求必须是 JSON 对象")
        try:
            travel_date = date.fromisoformat(str(payload.get("date", "")))
        except ValueError as exc:
            raise WebInputError("请选择有效乘车日期") from exc
        first_date = self._today()
        last_date = first_date + timedelta(days=14)
        if not first_date <= travel_date <= last_date:
            raise WebInputError(
                f"乘车日期必须在 {first_date.isoformat()} 至 {last_date.isoformat()} 之间"
            )
        origin_groups, waypoint_groups, destination_groups, route_groups = (
            _request_route_groups(payload, max_waypoint_stations=4)
        )
        origins = _flatten_station_groups(origin_groups)
        destinations = _flatten_station_groups(destination_groups)
        vias = self._selector_list(payload.get("vias", []), "换乘枢纽", required=False)
        max_transfers = _integer(payload.get("max_transfers"), "换乘次数", 0)
        if not 0 <= max_transfers <= 3:
            raise WebInputError("换乘次数必须在 0 至 3 之间")
        if len(vias) > 3:
            raise WebInputError("候选换乘车站最多选择 3 个")
        if max_transfers == 0 and vias:
            raise WebInputError("仅直达时不能选择换乘车站")
        auto_vias: tuple[str, ...] = ()
        via_station_ranks: dict[str, int] = {}
        stop_requested = should_stop or (lambda: False)
        prioritize_unseen = should_prioritize_unseen or (lambda: False)
        with self._lock:
            expired_cache_files, expired_snapshot_files = self._prune_expired_data(
                first_date
            )
            if max_transfers:
                auto_vias, via_station_ranks = self._analyze_transfer_vias(
                    payload,
                    origins,
                    destinations,
                )
            self._last_static_service_numbers = set()
            self._last_static_alias_groups = {}
            self._last_static_service_ranks = {}
            self._last_static_journey_specs = ()
            self._last_static_train_combinations = ()
            exact_service_ranks = self._static_service_priority(
                payload, origins, destinations, max_transfers=max_transfers
            )
            if exact_service_ranks:
                self._last_static_service_ranks = exact_service_ranks
            required_vias = (
                tuple(
                    dict.fromkeys(
                        station
                        for group in waypoint_groups
                        for station in group
                    )
                )
                if max_transfers
                else ()
            )
            candidate_vias = tuple(
                dict.fromkeys((*auto_vias, *vias, *required_vias))
            )
            query_vias = self._select_best_transfer_vias(
                candidate_vias,
                via_station_ranks,
                required=vias,
            )
            origin_queries, origin_cities = self._endpoint_queries(origin_groups)
            destination_queries, destination_cities = self._endpoint_queries(destination_groups)
            endpoint_members = {**origin_cities, **destination_cities}
            endpoint_pairs = [
                (origin_group, destination_group)
                for origin_group in origin_queries
                for destination_group in destination_queries
            ]
            static_provider_specs = [
                (
                    travel_date + timedelta(days=day_offset),
                    (origin,),
                    (destination,),
                    (),
                    (train_no,),
                )
                for day_offset, origin, destination, train_no
                in self._last_static_journey_specs
            ]
            fallback_provider_specs = (
                [
                    (travel_date, origin_group, destination_group, (via,), ())
                    for via in query_vias
                    for origin_group, destination_group in endpoint_pairs
                ]
                if query_vias
                else [
                    (travel_date, origin_group, destination_group, (), ())
                    for origin_group, destination_group in endpoint_pairs
                ]
            )
            provider_specs = list(
                dict.fromkeys((*static_provider_specs, *fallback_provider_specs))
            )
            providers: list[Rail12306Provider] = []
            service_map: dict[tuple[date, str], TrainService] = {}
            metadata_items = []

            def store_service(
                service: TrainService, *, publish_progress: bool
            ) -> None:
                expanded_number = merge_train_numbers(
                    service.train_no,
                    *(
                        self._last_static_alias_groups.get(alias, alias)
                        for alias in service.train_no.split("/")
                    ),
                )
                if expanded_number != service.train_no:
                    service = replace(service, train_no=expanded_number)
                existing = service_map.get(service.service_key)
                if existing is not None:
                    combined_number = merge_train_numbers(
                        existing.train_no, service.train_no
                    )
                    preferred = (
                        service if len(service.stops) > len(existing.stops) else existing
                    )
                    service = replace(preferred, train_no=combined_number)
                    if service == existing:
                        return
                service_map[service.service_key] = service
                if publish_progress and progress_callback is not None:
                    progress_callback(tuple(service_map.values()))

            for (
                provider_date,
                provider_origins,
                provider_destinations,
                via_query,
                allowed_services,
            ) in provider_specs:
                if stop_requested():
                    break
                def publish(service: TrainService) -> None:
                    store_service(service, publish_progress=True)

                provider = Rail12306Provider(
                    self._client,
                    travel_date=provider_date,
                    origins=provider_origins,
                    destinations=provider_destinations,
                    via_stations=via_query,
                    max_pairs=LIVE_MAX_PAIRS,
                    include_next_day=not allowed_services,
                    exact_endpoints=True,
                    endpoint_members={} if allowed_services else endpoint_members,
                    exact_vias=bool(via_query),
                    service_priority=self._last_static_service_ranks,
                    known_service_numbers=self._last_static_service_numbers,
                    allowed_service_numbers=allowed_services,
                    on_service=publish,
                    should_stop=stop_requested,
                    should_prioritize_unseen=prioritize_unseen,
                )
                for service in provider.load():
                    store_service(service, publish_progress=False)
                providers.append(provider)
                metadata_items.append(provider.metadata)
            services = tuple(
                sorted(
                    service_map.values(),
                    key=lambda service: (
                        service.stops[0].departure or datetime.min,
                        service.train_no,
                    ),
                )
            )
        if stop_requested():
            return {
                "stopped": True,
                "service_count": len(services),
                "services": services,
            }
        if not services:
            raise WebInputError("12306 返回了有效响应，但没有找到匹配车次")

        timetable_stations = {
            stop.station for service in services for stop in service.stops
        }
        resolved_origins = tuple(
            station for station in origins if station in timetable_stations
        )
        resolved_destinations = tuple(
            station for station in destinations if station in timetable_stations
        )
        resolved_vias = tuple(
            dict.fromkeys(
                station for provider in providers for station in provider.resolved_vias
            )
        )
        if not resolved_origins or not resolved_destinations:
            raise WebInputError(
                "12306 返回了有效响应，但没有找到符合所选车站条件的车次"
            )
        groups: dict[str, list[str]] = {}
        for provider in providers:
            for name, stations in provider.resolved_groups.items():
                group = groups.setdefault(name, [])
                group.extend(station for station in stations if station not in group)
        fetched_times = [
            item.fetched_at for item in metadata_items if item.fetched_at is not None
        ]
        source_metadata: dict[str, object] = {
            "source": "12306 experimental web adapter",
            "queried_for": travel_date.isoformat(),
            "fetched_at": min(fetched_times).isoformat() if fetched_times else None,
            "response_count": sum(item.response_count for item in metadata_items),
            "cached_count": sum(item.cached_count for item in metadata_items),
            "stale": any(item.stale for item in metadata_items),
            "expired_cache_files": expired_cache_files,
            "expired_snapshot_files": expired_snapshot_files,
            "origin_stations": list(resolved_origins),
            "destination_stations": list(resolved_destinations),
            "origin_station_groups": [list(group) for group in origin_groups],
            "waypoint_station_groups": [
                list(group)
                for group in waypoint_groups
            ],
            "destination_station_groups": [
                list(group)
                for group in destination_groups
            ],
            "via_stations": list(resolved_vias),
            "auto_via_stations": list(auto_vias),
            "selected_via_stations": list(vias),
            "required_via_stations": list(required_vias),
            "candidate_via_stations": list(candidate_vias),
            "queried_via_stations": list(query_vias),
            "static_train_combinations": [
                list(numbers) for numbers in self._last_static_train_combinations
            ],
            "station_groups": groups,
            "notice": "查询结果仅供参考，准确信息以铁路车站公告为准。",
        }
        identity = json.dumps(
            [
                travel_date.isoformat(),
                origin_groups,
                waypoint_groups,
                destination_groups,
                query_vias,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:10]
        filename = f"live-{travel_date:%Y%m%d}-{suffix}.json"
        self._atomic_document(
            self.data_dir / filename,
            timetable_document(services, metadata=source_metadata),
        )
        return {
            "dataset": filename,
            "service_count": len(services),
            "origins": list(resolved_origins),
            "destinations": list(resolved_destinations),
            "origin_groups": [list(group) for group in origin_groups],
            "waypoint_groups": [
                list(group)
                for group in waypoint_groups
            ],
            "destination_groups": [
                list(group)
                for group in destination_groups
            ],
            "vias": list(resolved_vias),
            "metadata": source_metadata,
        }

    def estimate(self, payload: object) -> dict[str, object]:
        """Estimate first-run live work from the current static timetable."""

        if not isinstance(payload, dict):
            raise WebInputError("实际数据请求必须是 JSON 对象")
        try:
            travel_date = date.fromisoformat(str(payload.get("date", "")))
        except ValueError as exc:
            raise WebInputError("请选择有效乘车日期") from exc
        first_date = self._today()
        last_date = first_date + timedelta(days=14)
        if not first_date <= travel_date <= last_date:
            raise WebInputError(
                f"乘车日期必须在 {first_date.isoformat()} 至 {last_date.isoformat()} 之间"
            )
        origin_groups, waypoint_groups, destination_groups, route_groups = (
            _request_route_groups(payload, max_waypoint_stations=4)
        )
        origins = _flatten_station_groups(origin_groups)
        destinations = _flatten_station_groups(destination_groups)
        vias = self._selector_list(
            payload.get("vias", []), "换乘枢纽", required=False
        )
        max_transfers = _integer(payload.get("max_transfers"), "换乘次数", 0)
        if not 0 <= max_transfers <= 3:
            raise WebInputError("换乘次数必须在 0 至 3 之间")
        if len(vias) > 3:
            raise WebInputError("候选换乘车站最多选择 3 个")
        if max_transfers == 0 and vias:
            raise WebInputError("仅直达时不能选择换乘车站")

        auto_vias: tuple[str, ...] = ()
        via_station_ranks: dict[str, int] = {}
        snapshot: DatasetSnapshot | None = None
        static_pair_count = 0
        static_service_count = 0
        with self._lock:
            if max_transfers:
                auto_vias, via_station_ranks = self._analyze_transfer_vias(
                    payload,
                    origins,
                    destinations,
                )
            required_vias = (
                tuple(
                    dict.fromkeys(
                        station
                        for group in waypoint_groups
                        for station in group
                    )
                )
                if max_transfers
                else ()
            )
            candidate_vias = tuple(
                dict.fromkeys((*auto_vias, *vias, *required_vias))
            )
            query_vias = self._select_best_transfer_vias(
                candidate_vias,
                via_station_ranks,
                required=vias,
            )
            snapshot = self._static_snapshot_for_date(travel_date)
            self._last_static_journey_specs = ()
            self._last_static_train_combinations = ()
            self._static_service_priority(
                payload,
                origins,
                destinations,
                max_transfers=max_transfers,
            )
            static_pair_count = len(
                {
                    (day_offset, origin, destination)
                    for day_offset, origin, destination, _
                    in self._last_static_journey_specs
                }
            )
            static_service_count = len(self._last_static_journey_specs)

        pair_requests = static_pair_count
        stop_requests = static_service_count
        origin_queries, origin_cities = self._endpoint_queries(origin_groups)
        destination_queries, destination_cities = self._endpoint_queries(destination_groups)
        for origin_group in origin_queries:
            for destination_group in destination_queries:
                pair_count, stop_count = self._estimate_live_request_counts(
                    snapshot.services if snapshot is not None else (),
                    origin_group,
                    destination_group,
                    query_vias,
                    city_members={**origin_cities, **destination_cities},
                )
                pair_requests += pair_count
                stop_requests += stop_count
        estimated_seconds = max(
            1,
            math.ceil(
                2 + (pair_requests + stop_requests) * ESTIMATED_HTTP_SECONDS
            ),
        )
        return {
            "estimated_seconds": estimated_seconds,
            "estimated_minutes": max(1, math.ceil(estimated_seconds / 60)),
            "pair_request_count": pair_requests,
            "stop_request_count": stop_requests,
            "candidate_via_stations": list(candidate_vias),
            "queried_via_stations": list(query_vias),
            "static_train_combination_count": len(
                self._last_static_train_combinations
            ),
            "static_estimate_available": snapshot is not None,
        }

    def _suggest_transfer_vias(
        self,
        payload: Mapping[str, object],
        origins: tuple[str, ...],
        destinations: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Choose up to five fast static transfer hubs for separate live queries."""

        automatic, _ = self._analyze_transfer_vias(payload, origins, destinations)
        return automatic

    def _analyze_transfer_vias(
        self,
        payload: Mapping[str, object],
        origins: tuple[str, ...],
        destinations: tuple[str, ...],
    ) -> tuple[tuple[str, ...], dict[str, int]]:
        """Return automatic hubs and static journey ranks for merged candidates."""

        self._last_static_service_ranks = {}
        snapshot = self._static_snapshot_for_payload(payload)
        if snapshot is None:
            return (), {}
        if snapshot is not self._transfer_snapshot:
            if not snapshot.services:
                return (), {}
            self._transfer_snapshot = snapshot
            self._transfer_planner = JourneyPlanner(snapshot.services)
            self._transfer_planning_date = snapshot.services[0].service_date
        planner = self._transfer_planner
        planning_date = self._transfer_planning_date
        if planner is None or planning_date is None:
            return (), {}

        station_set = set(snapshot.stations)
        if "origin_groups" in payload or "origins" in payload:
            origin_groups, waypoint_groups, destination_groups, _ = (
                _request_route_groups(payload, max_waypoint_stations=4)
            )
        else:
            origin_groups = (origins,)
            waypoint_groups = ()
            destination_groups = (destinations,)
        available_origin_groups = tuple(
            frozenset(group) & station_set for group in origin_groups
        )
        available_waypoint_groups = tuple(
            frozenset(group) & station_set for group in waypoint_groups
        )
        available_destination_groups = tuple(
            frozenset(group) & station_set for group in destination_groups
        )
        if any(
            not group
            for group in (
                *available_origin_groups,
                *available_waypoint_groups,
                *available_destination_groups,
            )
        ):
            return (), {}
        available_origins = frozenset().union(*available_origin_groups)
        available_destinations = frozenset().union(*available_destination_groups)
        raw_types = payload.get("train_types", [])
        if not isinstance(raw_types, list):
            raise WebInputError("车型筛选格式无效")
        allowed_types = frozenset(
            str(item).strip().upper() for item in raw_types if str(item).strip()
        ) or None
        try:
            query = Query(
                travel_date=planning_date,
                origins=available_origins,
                destinations=available_destinations,
                required_station_groups=available_waypoint_groups,
                origin_station_groups=available_origin_groups,
                destination_station_groups=available_destination_groups,
                departure_start=_clock_boundary(
                    payload.get("departure_start"), planning_date
                ),
                departure_end=_clock_boundary(
                    payload.get("departure_end"), planning_date
                ),
                max_transfers=1,
                allowed_train_types=allowed_types,
                train_type_mode=str(payload.get("train_type_mode", "current")),
                min_transfer=timedelta(
                    minutes=_integer(payload.get("min_transfer"), "最短换乘时间", 15)
                ),
                max_transfer=timedelta(
                    minutes=_integer(payload.get("max_transfer"), "最长换乘时间", 60)
                ),
                limit=50,
            )
        except ValueError as exc:
            raise WebInputError(str(exc)) from exc
        journeys = sorted(planner.plan(query), key=Journey.rank_key)
        if not journeys:
            return (), {}
        self._last_static_service_ranks = self._service_ranks(journeys)
        services_by_key = {
            service.service_key: service for service in snapshot.services
        }
        station_ranks: dict[str, int] = {}
        result: list[str] = []
        for rank, journey in enumerate(journeys):
            for station in self._journey_candidate_stations(
                journey,
                services_by_key,
            ):
                station_ranks.setdefault(station, rank)
            if journey.transfers == 1:
                station = journey.transfer_stations[0]
                if station not in result and len(result) < LIVE_MAX_VIA_STATIONS:
                    result.append(station)
        return tuple(result), station_ranks

    def _static_service_priority(
        self,
        payload: Mapping[str, object],
        origins: tuple[str, ...],
        destinations: tuple[str, ...],
        *,
        max_transfers: int,
    ) -> dict[str, int]:
        """Rank train numbers by locally planned journey quality."""

        snapshot = self._static_snapshot_for_payload(payload)
        if snapshot is None:
            return {}
        self._last_static_service_numbers = {
            number
            for service in snapshot.services
            for number in (service.train_no, *service.train_no.split("/"))
        }
        self._last_static_alias_groups = self._static_alias_groups(snapshot.services)
        station_set = set(snapshot.stations)
        origin_groups, waypoint_groups, destination_groups, route_groups = (
            _request_route_groups(payload, max_waypoint_stations=4)
        )
        available_origin_groups = tuple(
            frozenset(group) & station_set for group in origin_groups
        )
        available_waypoint_groups = tuple(
            frozenset(group) & station_set for group in waypoint_groups
        )
        available_destination_groups = tuple(
            frozenset(group) & station_set for group in destination_groups
        )
        if any(not group for group in (*available_origin_groups, *available_destination_groups)):
            return {}
        if any(not group for group in available_waypoint_groups):
            return {}
        available_origins = frozenset().union(*available_origin_groups)
        available_destinations = frozenset().union(*available_destination_groups)
        raw_types = payload.get("train_types", [])
        if not isinstance(raw_types, list):
            return {}
        planning_date = snapshot.services[0].service_date
        try:
            query = Query(
                travel_date=planning_date,
                origins=available_origins,
                destinations=available_destinations,
                required_station_groups=available_waypoint_groups,
                origin_station_groups=available_origin_groups,
                destination_station_groups=available_destination_groups,
                departure_start=_clock_boundary(payload.get("departure_start"), planning_date),
                departure_end=_clock_boundary(payload.get("departure_end"), planning_date),
                max_transfers=max_transfers,
                allowed_train_types=frozenset(
                    str(item).strip().upper() for item in raw_types if str(item).strip()
                ) or None,
                train_type_mode=str(payload.get("train_type_mode", "current")),
                min_transfer=timedelta(minutes=_integer(payload.get("min_transfer"), "最短换乘时间", 15)),
                max_transfer=timedelta(minutes=_integer(payload.get("max_transfer"), "最长换乘时间", 60)),
                limit=50,
            )
        except ValueError:
            return {}
        journeys = sorted(
            JourneyPlanner(snapshot.services).plan(query), key=Journey.rank_key
        )
        self._last_static_journey_specs = self._journey_query_specs(
            journeys, planning_date
        )
        self._last_static_train_combinations = tuple(
            dict.fromkeys(journey.train_numbers for journey in journeys)
        )
        return self._service_ranks(journeys)

    @staticmethod
    def _journey_query_specs(
        journeys: Sequence[Journey],
        planning_date: date,
    ) -> tuple[tuple[int, str, str, str], ...]:
        specs: list[tuple[int, str, str, str]] = []
        seen_services: set[tuple[int, str]] = set()
        for journey in journeys:
            for leg in journey.legs:
                day_offset = max(0, (leg.service_date - planning_date).days)
                service_key = (day_offset, leg.service_id or leg.train_no)
                spec = (
                    day_offset,
                    leg.origin,
                    leg.destination,
                    leg.train_no,
                )
                if service_key not in seen_services:
                    seen_services.add(service_key)
                    specs.append(spec)
        return tuple(specs)

    @staticmethod
    def _service_ranks(journeys: Sequence[Journey]) -> dict[str, int]:
        ranks: dict[str, int] = {}
        for journey_rank, journey in enumerate(journeys):
            for leg in journey.legs:
                for train_no in (leg.train_no, *leg.train_no.split("/")):
                    ranks.setdefault(train_no, journey_rank)
        return ranks

    @staticmethod
    def _static_alias_groups(
        services: Sequence[TrainService],
    ) -> dict[str, str]:
        result: dict[str, str] = {}
        for service in services:
            aliases = tuple(
                dict.fromkeys(
                    alias.strip()
                    for alias in service.train_no.split("/")
                    if alias.strip()
                )
            )
            if len(aliases) < 2:
                continue
            combined = merge_train_numbers(service.train_no)
            for alias in aliases:
                result.setdefault(alias, combined)
        return result

    @staticmethod
    def _journey_candidate_stations(
        journey: Journey,
        services_by_key: Mapping[tuple[date, str], TrainService],
    ) -> tuple[str, ...]:
        """List stations inside the actual ridden portions of a static journey."""

        result: list[str] = []
        for leg in journey.legs:
            service = services_by_key.get(leg.service_key)
            if service is None:
                continue
            start_index = next(
                (
                    index
                    for index, stop in enumerate(service.stops[:-1])
                    if stop.station == leg.origin and stop.departure == leg.departure
                ),
                None,
            )
            if start_index is None:
                continue
            end_index = next(
                (
                    index
                    for index, stop in enumerate(
                        service.stops[start_index + 1 :],
                        start=start_index + 1,
                    )
                    if stop.station == leg.destination and stop.arrival == leg.arrival
                ),
                None,
            )
            if end_index is None:
                continue
            result.extend(
                stop.station for stop in service.stops[start_index + 1 : end_index + 1]
            )
        return tuple(dict.fromkeys(result))

    @staticmethod
    def _select_best_transfer_vias(
        candidates: Sequence[str],
        station_ranks: Mapping[str, int],
        *,
        required: Sequence[str] = (),
    ) -> tuple[str, ...]:
        """Reserve manual hubs, then fill and rank at most five live candidates."""

        unique = tuple(dict.fromkeys((*candidates, *required)))
        required_candidates = tuple(dict.fromkeys(required))[:LIVE_MAX_VIA_STATIONS]
        required_set = set(required_candidates)

        def rank_key(item: tuple[int, str]) -> tuple[int, int, int]:
            index, station = item
            if station in station_ranks:
                return 0, station_ranks[station], index
            return 1, 0, index

        ranked_required = [
            station
            for _, station in sorted(enumerate(required_candidates), key=rank_key)
        ]
        ranked_remaining = sorted(
            (
                (index, station)
                for index, station in enumerate(unique)
                if station not in required_set
            ),
            key=rank_key,
        )
        remaining_slots = LIVE_MAX_VIA_STATIONS - len(ranked_required)
        return tuple(
            (*ranked_required, *(station for _, station in ranked_remaining[:remaining_slots]))
        )

    @staticmethod
    def _estimate_live_request_counts(
        services: Sequence[TrainService],
        origins: Sequence[str],
        destinations: Sequence[str],
        vias: Sequence[str],
        city_members: Mapping[str, Sequence[str]] | None = None,
    ) -> tuple[int, int]:
        """Approximate uncached pair and stop-detail HTTP requests."""

        dated_pairs: set[tuple[int, str, str]] = set()
        stop_requests = 0
        rounds: tuple[str | None, ...] = tuple(vias) or (None,)
        for via in rounds:
            sources = tuple(dict.fromkeys((*origins, *((via,) if via else ()))))
            targets = tuple(
                dict.fromkeys((*destinations, *((via,) if via else ())))
            )
            pairs = tuple(
                (source, target)
                for source in sources
                for target in targets
                if source != target
                and not (via is not None and source == via and target in origins)
            )
            for source, target in pairs:
                dated_pairs.add((0, source, target))
                if via is not None and source == via:
                    dated_pairs.add((1, source, target))
            members = city_members or {}
            origin_set = {station for name in origins for station in members.get(name, (name,))}
            destination_set = {station for name in destinations for station in members.get(name, (name,))}
            for service in services:
                seen_origin = seen_via = False
                for stop in service.stops:
                    if ((seen_origin or seen_via) and stop.station in destination_set
                            or seen_origin and stop.station == via):
                        stop_requests += 1
                        break
                    seen_origin |= stop.station in origin_set
                    seen_via |= stop.station == via
        return len(dated_pairs), stop_requests

    def _prune_expired_data(self, today: date) -> tuple[int, int]:
        if self._last_cleanup_date == today:
            return 0, 0
        expired_cache_files = self._client.http.prune_before(today)
        expired_snapshot_files = self._prune_live_snapshots_before(today)
        self._last_cleanup_date = today
        return expired_cache_files, expired_snapshot_files

    def _prune_live_snapshots_before(self, cutoff: date) -> int:
        if not self.data_dir.is_dir():
            return 0
        removed = 0
        for path in self.data_dir.iterdir():
            match = re.fullmatch(
                r"live-(\d{8})-[0-9a-f]{10}\.json", path.name
            )
            if not path.is_file() or match is None:
                continue
            try:
                snapshot_date = datetime.strptime(match.group(1), "%Y%m%d").date()
            except ValueError:
                continue
            if snapshot_date >= cutoff:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            removed += 1
        return removed

    @staticmethod
    def _selector_list(
        raw: object, label: str, *, required: bool = True
    ) -> tuple[str, ...]:
        if not isinstance(raw, list):
            raise WebInputError(f"{label}格式无效")
        values = tuple(
            dict.fromkeys(
                str(item).strip()
                for item in raw
                if isinstance(item, str) and item.strip()
            )
        )
        if required and not values:
            raise WebInputError(f"请填写{label}")
        if len(values) > 8 or any(len(value) > 30 for value in values):
            raise WebInputError(f"{label}数量或长度超过限制")
        return values

    def _atomic_document(self, path: Path, document: object) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=self.data_dir
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(document, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, path)
        finally:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


class CommunityDataService:
    """Server-owned refresh of the single normalized community GTFS snapshot."""

    FILENAME = "community-gtfs-latest.json"

    def __init__(
        self,
        data_dir: str | Path,
        *,
        today: Callable[[], date] = date.today,
    ):
        self.data_dir = Path(data_dir).resolve()
        self._today = today
        self._lock = threading.Lock()
        self._state_path = self.data_dir / ".cache" / "gtfs" / "normalized.sha256"
        self._source_hash = self._read_source_hash()

    def refresh_latest(self) -> dict[str, object]:
        """Download and normalize latest GTFS; called only by the server worker."""

        with self._lock:
            archive = download_latest(
                self.data_dir / ".cache" / "gtfs" / "output_gtfs.zip",
                timeout=60.0,
            )
            destination = self.data_dir / self.FILENAME
            current_date = self._today()
            reused = (
                self._source_hash == archive.sha256
                and self._snapshot_date(destination) == current_date.isoformat()
            )
            if not reused:
                document = timetable_from_archive(archive, current_date)
                self._atomic_document(destination, document)
                self._source_hash = archive.sha256
                self._atomic_text(self._state_path, f"{archive.sha256}\n")
                service_count = document["metadata"]["service_count"]
            else:
                service_count = None
            removed = self._remove_legacy_snapshots()
        return {
            "dataset": self.FILENAME,
            "source_sha256": archive.sha256,
            "from_cache": archive.from_cache,
            "reused": reused,
            "service_count": service_count,
            "removed_legacy_files": removed,
        }

    @staticmethod
    def _snapshot_date(path: Path) -> str | None:
        try:
            with path.open(encoding="utf-8") as handle:
                document = json.load(handle)
            return document["metadata"].get("requested_date")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def _read_source_hash(self) -> str | None:
        try:
            value = self._state_path.read_text(encoding="ascii").strip()
        except OSError:
            return None
        return value if re.fullmatch(r"[0-9a-f]{64}", value) else None

    def _remove_legacy_snapshots(self) -> int:
        if not self.data_dir.is_dir():
            return 0
        removed = 0
        for path in self.data_dir.iterdir():
            if not path.is_file() or re.fullmatch(
                r"community-gtfs-\d{8}-[0-9a-f]{10}\.json", path.name
            ) is None:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            removed += 1
        return removed

    def _atomic_document(self, path: Path, document: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(document, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, path)
        finally:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass

    def _atomic_text(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, path)
        finally:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


class CommunityDataUpdater:
    """Run the server-owned static refresh immediately and every 12 hours."""

    def __init__(
        self,
        service: CommunityDataService,
        *,
        interval_seconds: float = STATIC_UPDATE_INTERVAL_SECONDS,
        logger: Callable[[str], None] = print,
    ):
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self.service = service
        self.interval_seconds = interval_seconds
        self.logger = logger
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="community-static-updater",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                result = self.service.refresh_latest()
                action = "复用" if result["reused"] else "更新"
                cache_note = "（下载或校验失败，使用已校验缓存）" if result["from_cache"] else ""
                self.logger(f"社区静态数据已{action}{cache_note}：{result['dataset']}")
            except Exception as exc:
                self.logger(f"社区静态数据后台更新失败：{exc}")
            if self._stop_event.wait(self.interval_seconds):
                return


def _clock_boundary(raw: object, travel_date: date) -> datetime | None:
    if raw in (None, ""):
        return None
    if not isinstance(raw, str):
        raise WebInputError("时间格式无效")
    if raw == "24:00":
        return datetime.combine(travel_date + timedelta(days=1), time.min)
    try:
        return datetime.combine(travel_date, time.fromisoformat(raw))
    except ValueError as exc:
        raise WebInputError(f"无效时间：{raw}") from exc


def _date_time(raw: object) -> datetime | None:
    if raw in (None, ""):
        return None
    if not isinstance(raw, str):
        raise WebInputError("到达时间格式无效")
    try:
        return datetime.fromisoformat(raw)
    except ValueError as exc:
        raise WebInputError(f"无效日期时间：{raw}") from exc


def _integer(raw: object, name: str, default: int) -> int:
    if raw in (None, ""):
        return default
    if isinstance(raw, bool):
        raise WebInputError(f"{name} 必须是整数")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise WebInputError(f"{name} 必须是整数") from exc


def _journey_payload(
    journey: Journey,
    *,
    services: Sequence[TrainService] = (),
    origin_groups: Sequence[frozenset[str]] = (),
    waypoint_groups: Sequence[frozenset[str]] = (),
    destination_groups: Sequence[frozenset[str]] = (),
) -> dict[str, object]:
    legs: list[dict[str, object]] = []
    previous_arrival: datetime | None = None
    for leg in journey.legs:
        wait_minutes = (
            int((leg.departure - previous_arrival).total_seconds() // 60)
            if previous_arrival is not None
            else None
        )
        legs.append(
            {
                "train_no": leg.train_no,
                "origin": leg.origin,
                "destination": leg.destination,
                "departure": leg.departure.isoformat(timespec="minutes"),
                "arrival": leg.arrival.isoformat(timespec="minutes"),
                "duration_minutes": int(leg.duration.total_seconds() // 60),
                "wait_minutes": wait_minutes,
            }
        )
        previous_arrival = leg.arrival
    origin_group_index = next(
        (
            index
            for index, group in enumerate(origin_groups)
            if journey.legs[0].origin in group
        ),
        0,
    )
    destination_group_index = next(
        (
            index
            for index, group in enumerate(destination_groups)
            if journey.legs[-1].destination in group
        ),
        max(0, len(destination_groups) - 1),
    )
    origin_label = (
        "A" if len(origin_groups) <= 1 else f"A{origin_group_index + 1}"
    )
    destination_label = (
        "B" if len(destination_groups) <= 1 else f"B{destination_group_index + 1}"
    )
    display_groups: list[tuple[frozenset[str], str, str]] = []
    for index, group in enumerate(origin_groups):
        if index != origin_group_index:
            display_groups.append(
                (group, "A" if len(origin_groups) == 1 else f"A{index + 1}", "origin")
            )
    for index, group in enumerate(waypoint_groups):
        display_groups.append(
            (group, "P" if len(waypoint_groups) == 1 else f"P{index + 1}", "waypoint")
        )
    for index, group in enumerate(destination_groups):
        if index != destination_group_index:
            display_groups.append(
                (group, "B" if len(destination_groups) == 1 else f"B{index + 1}", "destination")
            )
    return {
        "departure": journey.departure.isoformat(timespec="minutes"),
        "arrival": journey.arrival.isoformat(timespec="minutes"),
        "duration_minutes": int(journey.duration.total_seconds() // 60),
        "transfers": journey.transfers,
        "origin_options": [
            {"station": item.station, "time": item.time.isoformat(timespec="minutes")}
            for item in journey.origin_options
        ],
        "destination_options": [
            {"station": item.station, "time": item.time.isoformat(timespec="minutes")}
            for item in journey.destination_options
        ],
        "origin_group_label": origin_label,
        "destination_group_label": destination_label,
        "waypoint_groups": _journey_waypoint_groups(
            journey,
            services,
            display_groups,
        ),
        "legs": legs,
    }


def _journey_waypoint_groups(
    journey: Journey,
    services: Sequence[TrainService],
    groups: Sequence[tuple[frozenset[str], str, str]],
) -> list[dict[str, object]]:
    if not groups:
        return []
    services_by_key = {service.service_key: service for service in services}
    events: list[dict[str, object]] = []
    sequence = 0
    for leg_index, leg in enumerate(journey.legs):
        service = services_by_key.get(leg.service_key)
        if service is None:
            return []
        board_index = next(
            (
                index
                for index, stop in enumerate(service.stops[:-1])
                if stop.station == leg.origin and stop.departure == leg.departure
            ),
            None,
        )
        if board_index is None:
            return []
        for stop in service.stops[board_index + 1 :]:
            if stop.arrival is None or stop.arrival > leg.arrival:
                break
            events.append(
                {
                    "sequence": sequence,
                    "station": stop.station,
                    "time": stop.arrival,
                    "train_no": leg.train_no,
                    "leg_index": leg_index,
                    "at_leg_destination": (
                        stop.station == leg.destination and stop.arrival == leg.arrival
                    ),
                }
            )
            sequence += 1
            if stop.station == leg.destination and stop.arrival == leg.arrival:
                break

    result: list[dict[str, object]] = []
    for group, label, kind in groups:
        options = [
            event for event in events if str(event["station"]) in group
        ]
        if not options:
            continue
        result.append(
            {
                "label": label,
                "kind": kind,
                "options": [
                    {
                        "station": str(option["station"]),
                        "time": option["time"].isoformat(timespec="minutes"),
                        "train_no": str(option["train_no"]),
                        "leg_index": int(option["leg_index"]),
                        "at_leg_destination": bool(option["at_leg_destination"]),
                    }
                    for option in options
                ],
            }
        )
    return result


@dataclass(slots=True)
class LivePlanningJob:
    job_id: str
    payload: dict[str, object]
    state: str = "running"
    version: int = 0
    service_count: int = 0
    result: dict[str, object] = field(
        default_factory=lambda: {"count": 0, "journeys": []}
    )
    dataset: str = ""
    error: str = ""
    updated_at: float = field(default_factory=time_module.monotonic)
    stop_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def document(self) -> dict[str, object]:
        with self.lock:
            return {
                "job_id": self.job_id,
                "state": self.state,
                "version": self.version,
                "service_count": self.service_count,
                "result": self.result,
                "dataset": self.dataset,
                "error": self.error,
            }


class PlanningService:
    def __init__(
        self,
        repository: DatasetRepository,
        live_data: LiveDataService | None = None,
        static_refresh: Callable[[], dict[str, object]] | None = None,
    ):
        self.repository = repository
        self.live_data = live_data
        self.static_refresh_callback = static_refresh
        self._jobs: dict[str, LivePlanningJob] = {}
        self._jobs_lock = threading.Lock()

    def datasets(self) -> dict[str, object]:
        return {"datasets": self.repository.summaries()}

    def stations(self, dataset: str) -> dict[str, object]:
        snapshot = self.repository.load(dataset)
        return {
            "dataset": snapshot.name,
            "stations": list(snapshot.stations),
            "groups": [
                {"name": name, "stations": list(stations)}
                for name, stations in snapshot.groups.items()
            ],
            "dates": list(snapshot.dates),
            "metadata": dict(snapshot.metadata),
        }

    def live_catalog(self) -> dict[str, object]:
        if self.live_data is None:
            raise WebInputError("实际数据服务未启用")
        return self.live_data.catalog()

    def sync_live(self, payload: object) -> dict[str, object]:
        if self.live_data is None:
            raise WebInputError("实际数据服务未启用")
        return self.live_data.sync(payload)

    def start_live_job(self, payload: object) -> dict[str, object]:
        if self.live_data is None:
            raise WebInputError("实际数据服务未启用")
        if not isinstance(payload, dict):
            raise WebInputError("实际数据请求必须是 JSON 对象")
        self._cleanup_jobs()
        job_id = uuid.uuid4().hex
        job = LivePlanningJob(job_id, dict(payload))
        with self._jobs_lock:
            self._jobs[job_id] = job
        threading.Thread(
            target=self._run_live_job,
            args=(job,),
            name=f"live-plan-{job_id[:8]}",
            daemon=True,
        ).start()
        return job.document()

    def live_job(self, job_id: str) -> dict[str, object]:
        return self._get_job(job_id).document()

    def stop_live_job(self, job_id: str) -> dict[str, object]:
        job = self._get_job(job_id)
        job.stop_event.set()
        return job.document()

    def _get_job(self, job_id: str) -> LivePlanningJob:
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise WebInputError("规划任务编号无效")
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise WebInputError("规划任务不存在或已过期")
        return job

    def _cleanup_jobs(self) -> None:
        cutoff = time_module.monotonic() - 30 * 60
        with self._jobs_lock:
            expired = [
                job_id
                for job_id, job in self._jobs.items()
                if job.state != "running" and job.updated_at < cutoff
            ]
            for job_id in expired:
                self._jobs.pop(job_id, None)
            if len(self._jobs) > 32:
                terminal = sorted(
                    (job for job in self._jobs.values() if job.state != "running"),
                    key=lambda item: item.updated_at,
                )
                for job in terminal[: len(self._jobs) - 32]:
                    self._jobs.pop(job.job_id, None)

    def _run_live_job(self, job: LivePlanningJob) -> None:
        last_fingerprint = "[]"
        last_improvement_at = time_module.monotonic()
        last_planned_at: float | None = None
        latest_services: tuple[TrainService, ...] | None = None
        latest_sequence = 0
        planned_sequence = 0

        def plan_progress(services: tuple[TrainService, ...]) -> None:
            nonlocal last_fingerprint, last_improvement_at, last_planned_at, planned_sequence
            result = self._plan_services(job.payload, services, allow_missing=True)
            fingerprint = json.dumps(
                result.get("journeys", []), ensure_ascii=False, separators=(",", ":")
            )
            now = time_module.monotonic()
            with job.lock:
                if fingerprint != last_fingerprint:
                    job.result = result
                    job.version += 1
                    last_fingerprint = fingerprint
                    last_improvement_at = now
                job.updated_at = now
            last_planned_at = now
            planned_sequence = latest_sequence

        def publish(services: tuple[TrainService, ...]) -> None:
            nonlocal latest_services, latest_sequence
            latest_services = services
            latest_sequence += 1
            now = time_module.monotonic()
            with job.lock:
                job.service_count = len(services)
                job.updated_at = now
            if (
                last_planned_at is None
                or now - last_planned_at >= LIVE_PROGRESS_REPLAN_INTERVAL_SECONDS
            ):
                plan_progress(services)

        try:
            assert self.live_data is not None
            synced = self.live_data.sync(
                job.payload,
                progress_callback=publish,
                should_stop=job.stop_event.is_set,
                should_prioritize_unseen=lambda: (
                    time_module.monotonic() - last_improvement_at
                    >= UNSEEN_PRIORITY_STALL_SECONDS
                ),
            )
            if latest_services is not None and latest_sequence != planned_sequence:
                plan_progress(latest_services)
            stopped = bool(synced.get("stopped")) or job.stop_event.is_set()
            with job.lock:
                job.state = "stopped" if stopped else "complete"
                job.dataset = str(synced.get("dataset", ""))
                job.service_count = int(synced.get("service_count", job.service_count))
                job.updated_at = time_module.monotonic()
        except Exception as exc:
            with job.lock:
                job.state = "stopped" if job.stop_event.is_set() else "failed"
                if job.state == "failed":
                    job.error = str(exc)
                job.updated_at = time_module.monotonic()

    def estimate_live(self, payload: object) -> dict[str, object]:
        if self.live_data is None:
            raise WebInputError("实际数据服务未启用")
        return self.live_data.estimate(payload)

    def refresh_static(self) -> dict[str, object]:
        if self.static_refresh_callback is None:
            raise WebInputError("当前运行模式不允许手动更新静态数据")
        try:
            return self.static_refresh_callback()
        except Exception as exc:
            raise WebInputError(f"静态数据更新失败：{exc}") from exc

    def plan(self, payload: object) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise WebInputError("请求正文必须是 JSON 对象")
        dataset = payload.get("dataset")
        if not isinstance(dataset, str):
            raise WebInputError("请选择数据集")
        snapshot = self.repository.load(dataset)
        return self._plan_snapshot(payload, snapshot)

    def _plan_services(
        self,
        payload: Mapping[str, object],
        services: Sequence[TrainService],
        *,
        allow_missing: bool,
    ) -> dict[str, object]:
        stations = tuple(
            sorted({stop.station for service in services for stop in service.stops})
        )
        snapshot = DatasetSnapshot(
            name="live-progress",
            services=tuple(services),
            stations=stations,
            groups={},
            dates=tuple(sorted({service.service_date.isoformat() for service in services})),
            metadata={"source": "12306 progressive query"},
        )
        return self._plan_snapshot(payload, snapshot, allow_missing=allow_missing)

    def _plan_snapshot(
        self,
        payload: Mapping[str, object],
        snapshot: DatasetSnapshot,
        *,
        allow_missing: bool = False,
    ) -> dict[str, object]:
        try:
            travel_date = date.fromisoformat(str(payload.get("date", "")))
        except ValueError as exc:
            raise WebInputError("请选择有效日期") from exc
        if snapshot.metadata.get("source") == "community static GTFS":
            dated = (
                self.live_data._static_snapshot_for_date(travel_date)
                if self.live_data is not None
                else snapshot
            )
            if dated is None or not any(
                service.service_date == travel_date for service in dated.services
            ):
                raise WebInputError("所选乘车日期没有可用的静态时刻表")
            snapshot = dated
        origin_groups, waypoint_groups, destination_groups, route_groups = (
            _request_route_groups(payload, max_waypoint_stations=8)
        )
        snapshot_stations = set(snapshot.stations)
        available_origin_groups = tuple(
            frozenset(group) & snapshot_stations for group in origin_groups
        )
        available_waypoint_groups = tuple(
            frozenset(group) & snapshot_stations for group in waypoint_groups
        )
        available_destination_groups = tuple(
            frozenset(group) & snapshot_stations for group in destination_groups
        )
        if not any(available_origin_groups):
            if allow_missing:
                return {"count": 0, "journeys": [], "metadata": dict(snapshot.metadata)}
            raise WebInputError("当前数据中没有可用的已选出发站")
        if not any(available_destination_groups):
            if allow_missing:
                return {"count": 0, "journeys": [], "metadata": dict(snapshot.metadata)}
            raise WebInputError("当前数据中没有可用的已选到达站")
        if any(
            not group
            for group in (
                *available_origin_groups,
                *available_waypoint_groups,
                *available_destination_groups,
            )
        ):
            return {
                "count": 0,
                "journeys": [],
                "origin_groups": [list(group) for group in available_origin_groups],
                "waypoint_groups": [list(group) for group in available_waypoint_groups],
                "destination_groups": [list(group) for group in available_destination_groups],
                "metadata": dict(snapshot.metadata),
            }
        available_origins = frozenset().union(*available_origin_groups)
        available_destinations = frozenset().union(*available_destination_groups)
        raw_types = payload.get("train_types", [])
        if not isinstance(raw_types, list):
            raise WebInputError("车型筛选格式无效")
        allowed_types = frozenset(
            str(item).strip().upper() for item in raw_types if str(item).strip()
        ) or None
        try:
            query = Query(
                travel_date=travel_date,
                origins=available_origins,
                destinations=available_destinations,
                required_station_groups=available_waypoint_groups,
                origin_station_groups=available_origin_groups,
                destination_station_groups=available_destination_groups,
                departure_start=_clock_boundary(payload.get("departure_start"), travel_date),
                departure_end=_clock_boundary(payload.get("departure_end"), travel_date),
                arrival_start=_date_time(payload.get("arrival_start")),
                arrival_end=_date_time(payload.get("arrival_end")),
                max_transfers=_integer(payload.get("max_transfers"), "换乘次数", 0),
                allowed_train_types=allowed_types,
                train_type_mode=str(payload.get("train_type_mode", "current")),
                min_transfer=timedelta(
                    minutes=_integer(payload.get("min_transfer"), "最短换乘时间", 15)
                ),
                max_transfer=timedelta(
                    minutes=_integer(payload.get("max_transfer"), "最长换乘时间", 60)
                ),
                limit=_integer(payload.get("limit"), "结果数量", 50),
            )
        except ValueError as exc:
            raise WebInputError(str(exc)) from exc
        services = snapshot.services
        journeys = JourneyPlanner(services).plan(query)
        return {
            "count": len(journeys),
            "journeys": [
                _journey_payload(
                    journey,
                    services=services,
                    origin_groups=available_origin_groups,
                    waypoint_groups=available_waypoint_groups,
                    destination_groups=available_destination_groups,
                )
                for journey in journeys
            ],
            "origin_groups": [list(group) for group in available_origin_groups],
            "waypoint_groups": [list(group) for group in available_waypoint_groups],
            "destination_groups": [list(group) for group in available_destination_groups],
            "metadata": dict(snapshot.metadata),
        }


def _handler_class(service: PlanningService, *, verbose: bool) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "TicketPlanLocal/0.14.0"

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            try:
                if parsed.path == "/api/datasets":
                    self._json(HTTPStatus.OK, service.datasets())
                    return
                if parsed.path == "/api/stations":
                    dataset = parse_qs(parsed.query).get("dataset", [""])[0]
                    self._json(HTTPStatus.OK, service.stations(dataset))
                    return
                if parsed.path == "/api/live/catalog":
                    self._json(HTTPStatus.OK, service.live_catalog())
                    return
                job_match = re.fullmatch(r"/api/live/jobs/([0-9a-f]{32})", parsed.path)
                if job_match:
                    self._json(HTTPStatus.OK, service.live_job(job_match.group(1)))
                    return
                if parsed.path == "/health":
                    self._json(HTTPStatus.OK, {"status": "ok"})
                    return
                self._static(parsed.path)
            except (WebInputError, TimetableDataError, ValueError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Rail12306Error as exc:
                self._json(
                    HTTPStatus.BAD_GATEWAY,
                    {"error": f"12306 数据源暂时不可用：{exc}"},
                )
            except Exception:
                self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "本地服务发生未预期错误，请查看终端日志。"},
                )
                if verbose:
                    raise

        def do_POST(self) -> None:  # noqa: N802
            request_path = urlparse(self.path).path
            allowed_paths = {
                "/api/live/estimate",
                "/api/live/sync",
                "/api/live/jobs",
            }
            if service.static_refresh_callback is not None:
                allowed_paths.add("/api/community/refresh")
            stop_match = re.fullmatch(
                r"/api/live/jobs/([0-9a-f]{32})/stop", request_path
            )
            if request_path not in allowed_paths and not stop_match:
                self._json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
                return
            try:
                if self.headers.get("X-Ticket-Plan") != "local-ui":
                    raise WebInputError("缺少本地 UI 请求标识")
                content_length = int(self.headers.get("Content-Length", "0"))
                if content_length <= 0 or content_length > MAX_REQUEST_BODY:
                    raise WebInputError("请求正文为空或超过 64 KiB")
                try:
                    payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise WebInputError("请求正文不是有效 JSON") from exc
                if request_path == "/api/community/refresh":
                    result = service.refresh_static()
                elif request_path == "/api/live/estimate":
                    result = service.estimate_live(payload)
                elif request_path == "/api/live/sync":
                    result = service.sync_live(payload)
                elif request_path == "/api/live/jobs":
                    result = service.start_live_job(payload)
                elif stop_match:
                    result = service.stop_live_job(stop_match.group(1))
                else:
                    raise WebInputError("接口不存在")
                self._json(HTTPStatus.OK, result)
            except (WebInputError, TimetableDataError, ValueError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Rail12306Error as exc:
                self._json(
                    HTTPStatus.BAD_GATEWAY,
                    {"error": f"12306 数据源暂时不可用：{exc}"},
                )
            except Exception:
                self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "本地服务发生未预期错误，请查看终端日志。"},
                )
                if verbose:
                    raise

        def _static(self, request_path: str) -> None:
            relative = "index.html" if request_path == "/" else request_path.lstrip("/")
            if Path(relative).name != relative:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            path = STATIC_DIR / relative
            if not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            content = path.read_bytes()
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            try:
                self.send_response(HTTPStatus.OK)
                self._security_headers()
                self.send_header("Content-Type", f"{content_type}; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def _json(self, status: HTTPStatus, document: object) -> None:
            content = json.dumps(document, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self._security_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def _security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
            )

        def log_message(self, format: str, *args: Any) -> None:
            if verbose:
                super().log_message(format, *args)

    return Handler


def create_server(
    data_dir: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    verbose: bool = False,
    static_refresh: Callable[[], dict[str, object]] | None = None,
) -> ThreadingHTTPServer:
    repository = DatasetRepository(data_dir)
    service = PlanningService(
        repository,
        LiveDataService(data_dir, repository=repository),
        static_refresh,
    )
    return ThreadingHTTPServer((host, port), _handler_class(service, verbose=verbose))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="启动铁路行程规划 Web UI")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    return parser


def _can_open_browser() -> bool:
    if sys.platform == "linux" and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        return False
    try:
        controller = webbrowser.get()
    except webbrowser.Error:
        return False
    if sys.platform == "linux" and getattr(controller, "name", "") == "gio":
        environment = dict(os.environ)
        environment["LC_ALL"] = "C"
        try:
            probe = subprocess.run(
                ["gio", "mime", "x-scheme-handler/http"],
                check=False,
                capture_output=True,
                text=True,
                timeout=2,
                env=environment,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if "Default application" not in probe.stdout:
            return False
    return True


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not 0 <= args.port <= 65535:
        raise SystemExit("port must be between 0 and 65535")
    community_data = CommunityDataService(args.data_dir)
    server = create_server(
        args.data_dir,
        host=args.host,
        port=args.port,
        verbose=args.verbose,
    )
    static_updater = CommunityDataUpdater(community_data)
    actual_host, actual_port = server.server_address[:2]
    external = actual_host in {"0.0.0.0", "::"}
    browser_host = "127.0.0.1" if external else actual_host
    browser_url = f"http://{browser_host}:{actual_port}/"
    print(f"铁路行程规划已启动，本机检查：{browser_url}")
    if external:
        print(f"外部访问：http://<服务器IP>:{actual_port}/")
        print("安全提示：当前服务没有登录认证或 HTTPS，请使用安全组、访问控制或反向代理保护。")
    print(f"数据目录：{Path(args.data_dir).resolve()}")
    print("社区静态数据：启动后立即更新，之后每 12 小时更新一次。")
    print("按 Ctrl+C 停止。")
    static_updater.start()
    if not args.no_browser and _can_open_browser():
        threading.Timer(0.2, lambda: webbrowser.open(browser_url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n本地 UI 已停止。")
    finally:
        static_updater.stop()
        server.server_close()
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
