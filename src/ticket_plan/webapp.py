"""Local-only HTTP UI for planning against normalized timetable snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import webbrowser
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import parse_qs, urlparse

from pypinyin import Style, lazy_pinyin

from .gtfs import download_latest, timetable_from_archive
from .models import Journey, Query, Stop, TrainService, normalized_station_set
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
        self._transfer_snapshot: DatasetSnapshot | None = None
        self._transfer_planner: JourneyPlanner | None = None
        self._transfer_planning_date: date | None = None
        self._client = Rail12306Client(
            CachedHttpClient(
                self.data_dir / ".cache" / "12306",
                min_interval=1.0,
                timeout=12.0,
                retries=2,
                allow_stale=True,
            )
        )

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

    def sync(self, payload: object) -> dict[str, object]:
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
        origin_groups = _selector_groups(
            payload, "origin_groups", "origins", "A", max_stations=4
        )
        destination_groups = _selector_groups(
            payload, "destination_groups", "destinations", "B", max_stations=4
        )
        _assert_disjoint_route_groups(origin_groups, destination_groups)
        route_groups = (*origin_groups, *destination_groups)
        origins = origin_groups[0]
        destinations = destination_groups[-1]
        vias = self._selector_list(payload.get("vias", []), "换乘枢纽", required=False)
        max_transfers = _integer(payload.get("max_transfers"), "换乘次数", 0)
        if not 0 <= max_transfers <= 3:
            raise WebInputError("换乘次数必须在 0 至 3 之间")
        if len(vias) > 3:
            raise WebInputError("候选换乘车站最多选择 3 个")
        if max_transfers == 0 and vias:
            raise WebInputError("仅直达时不能选择换乘车站")
        auto_vias: tuple[str, ...] = ()
        with self._lock:
            expired_cache_files, expired_snapshot_files = self._prune_expired_data(
                first_date
            )
            if max_transfers:
                auto_vias = self._suggest_transfer_vias(
                    payload,
                    origins,
                    destinations,
                )
            required_vias = (
                tuple(
                    dict.fromkeys(
                        station
                        for group in route_groups[1:-1]
                        for station in group
                    )
                )
                if max_transfers
                else ()
            )
            query_vias = tuple(
                dict.fromkeys((*auto_vias, *vias, *required_vias))
            )
            provider_specs = (
                [(origins, destinations, (via,)) for via in query_vias]
                if query_vias
                else [(origins, destinations, ())]
            )
            provider_specs = list(dict.fromkeys(provider_specs))
            providers: list[Rail12306Provider] = []
            service_map: dict[tuple[date, str], TrainService] = {}
            metadata_items = []
            for provider_origins, provider_destinations, via_query in provider_specs:
                provider = Rail12306Provider(
                    self._client,
                    travel_date=travel_date,
                    origins=provider_origins,
                    destinations=provider_destinations,
                    via_stations=via_query,
                    max_pairs=LIVE_MAX_PAIRS,
                    include_next_day=True,
                    exact_endpoints=True,
                    exact_vias=bool(via_query),
                )
                for service in provider.load():
                    service_map.setdefault(service.service_key, service)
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
        resolved_route_groups = (
            resolved_origins,
            *route_groups[1:-1],
            resolved_destinations,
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
            "origin_station_groups": [list(group) for group in resolved_route_groups[:len(origin_groups)]],
            "destination_station_groups": [list(group) for group in resolved_route_groups[len(origin_groups):]],
            "via_stations": list(resolved_vias),
            "auto_via_stations": list(auto_vias),
            "selected_via_stations": list(vias),
            "required_via_stations": list(required_vias),
            "station_groups": groups,
            "notice": "查询结果仅供参考，准确信息以铁路车站公告为准。",
        }
        identity = json.dumps(
            [travel_date.isoformat(), origin_groups, destination_groups, query_vias],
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
            "origin_groups": [list(group) for group in resolved_route_groups[:len(origin_groups)]],
            "destination_groups": [list(group) for group in resolved_route_groups[len(origin_groups):]],
            "vias": list(resolved_vias),
            "metadata": source_metadata,
        }

    def _suggest_transfer_vias(
        self,
        payload: Mapping[str, object],
        origins: tuple[str, ...],
        destinations: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Choose up to three fast static transfer hubs for separate live queries."""

        pair_count_with_one_via = (
            len(origins) * len(destinations) + len(origins) + len(destinations)
        )
        if pair_count_with_one_via > LIVE_MAX_PAIRS:
            return ()
        try:
            snapshot = self._static_repository.load("community-gtfs-latest.json")
        except (OSError, ValueError, TimetableDataError):
            return ()
        if snapshot is not self._transfer_snapshot:
            if not snapshot.services:
                return ()
            self._transfer_snapshot = snapshot
            self._transfer_planner = JourneyPlanner(snapshot.services)
            self._transfer_planning_date = min(
                service.service_date for service in snapshot.services
            )
        planner = self._transfer_planner
        planning_date = self._transfer_planning_date
        if planner is None or planning_date is None:
            return ()

        station_set = set(snapshot.stations)
        available_origins = frozenset(origins) & station_set
        available_destinations = frozenset(destinations) & station_set
        if not available_origins or not available_destinations:
            return ()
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
                departure_start=_clock_boundary(
                    payload.get("departure_start"), planning_date
                ),
                departure_end=_clock_boundary(
                    payload.get("departure_end"), planning_date
                ),
                max_transfers=1,
                allowed_train_types=allowed_types,
                min_transfer=timedelta(
                    minutes=_integer(payload.get("min_transfer"), "最短换乘时间", 15)
                ),
                max_transfer=timedelta(
                    minutes=_integer(payload.get("max_transfer"), "最长换乘时间", 90)
                ),
                limit=30,
            )
        except ValueError as exc:
            raise WebInputError(str(exc)) from exc
        transferred = [
            journey for journey in planner.plan(query) if journey.transfers == 1
        ]
        if not transferred:
            return ()
        result: list[str] = []
        for journey in sorted(transferred, key=Journey.rank_key):
            station = journey.transfer_stations[0]
            if station in result:
                continue
            result.append(station)
            if len(result) == 3:
                break
        return tuple(result)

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
            reused = self._source_hash == archive.sha256 and destination.is_file()
            if not reused:
                document = timetable_from_archive(archive, self._today())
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
                cache_note = "（网络失败，使用已校验缓存）" if result["from_cache"] else ""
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
    required_groups: Sequence[frozenset[str]] = (),
    required_labels: Sequence[str] = (),
    origin_label: str = "A1",
    destination_label: str = "B1",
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
            required_groups,
            required_labels,
        ),
        "legs": legs,
    }


def _journey_waypoint_groups(
    journey: Journey,
    services: Sequence[TrainService],
    groups: Sequence[frozenset[str]],
    labels: Sequence[str],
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

    candidates = [
        [event for event in events if str(event["station"]) in group]
        for group in groups
    ]
    reachable: list[list[dict[str, object]]] = []
    prior_positions = {-1}
    for options in candidates:
        current = [
            option
            for option in options
            if any(position < int(option["sequence"]) for position in prior_positions)
        ]
        if not current:
            return []
        reachable.append(current)
        prior_positions = {int(option["sequence"]) for option in current}

    viable = list(reachable[-1])
    selected: list[list[dict[str, object]]] = [viable]
    for options in reversed(reachable[:-1]):
        viable = [
            option
            for option in options
            if any(
                int(option["sequence"]) < int(following["sequence"])
                for following in viable
            )
        ]
        selected.append(viable)
    selected.reverse()

    result: list[dict[str, object]] = []
    for index, options in enumerate(selected):
        result.append(
            {
                "label": labels[index] if index < len(labels) else f"途径{index + 1}",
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


def _services_for_travel_date(
    snapshot: DatasetSnapshot, travel_date: date
) -> tuple[TrainService, ...]:
    if snapshot.metadata.get("source") != "community static GTFS":
        return snapshot.services
    rebased: list[TrainService] = []
    for service in snapshot.services:
        shift = travel_date - service.service_date
        stops = tuple(
            Stop(
                station=stop.station,
                arrival=stop.arrival + shift if stop.arrival is not None else None,
                departure=stop.departure + shift if stop.departure is not None else None,
            )
            for stop in service.stops
        )
        rebased.append(TrainService(service.train_no, travel_date, stops))
    return tuple(rebased)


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
        try:
            travel_date = date.fromisoformat(str(payload.get("date", "")))
        except ValueError as exc:
            raise WebInputError("请选择有效日期") from exc
        origin_groups = _selector_groups(
            payload, "origin_groups", "origins", "A", max_stations=8
        )
        destination_groups = _selector_groups(
            payload, "destination_groups", "destinations", "B", max_stations=8
        )
        _assert_disjoint_route_groups(origin_groups, destination_groups)
        route_groups = (*origin_groups, *destination_groups)
        snapshot_stations = set(snapshot.stations)
        available_route_groups = tuple(
            (frozenset(group) & snapshot_stations) or frozenset(group)
            for group in route_groups
        )
        if not (frozenset(route_groups[0]) & snapshot_stations):
            raise WebInputError("当前数据中没有可用的已选出发站")
        if not (frozenset(route_groups[-1]) & snapshot_stations):
            raise WebInputError("当前数据中没有可用的已选到达站")
        available_origins = available_route_groups[0]
        available_destinations = available_route_groups[-1]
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
                required_station_groups=available_route_groups[1:-1],
                departure_start=_clock_boundary(payload.get("departure_start"), travel_date),
                departure_end=_clock_boundary(payload.get("departure_end"), travel_date),
                arrival_start=_date_time(payload.get("arrival_start")),
                arrival_end=_date_time(payload.get("arrival_end")),
                max_transfers=_integer(payload.get("max_transfers"), "换乘次数", 0),
                allowed_train_types=allowed_types,
                min_transfer=timedelta(
                    minutes=_integer(payload.get("min_transfer"), "最短换乘时间", 15)
                ),
                max_transfer=timedelta(
                    minutes=_integer(payload.get("max_transfer"), "最长换乘时间", 90)
                ),
                limit=_integer(payload.get("limit"), "结果数量", 30),
            )
        except ValueError as exc:
            raise WebInputError(str(exc)) from exc
        services = _services_for_travel_date(snapshot, travel_date)
        journeys = JourneyPlanner(services).plan(query)
        route_labels = (
            *(f"A{index + 1}" for index in range(len(origin_groups))),
            *(f"B{index + 1}" for index in range(len(destination_groups))),
        )
        return {
            "count": len(journeys),
            "journeys": [
                _journey_payload(
                    journey,
                    services=services,
                    required_groups=available_route_groups[1:-1],
                    required_labels=route_labels[1:-1],
                    origin_label=route_labels[0],
                    destination_label=route_labels[-1],
                )
                for journey in journeys
            ],
            "origin_groups": [list(group) for group in available_route_groups[:len(origin_groups)]],
            "destination_groups": [list(group) for group in available_route_groups[len(origin_groups):]],
            "metadata": dict(snapshot.metadata),
        }


def _handler_class(service: PlanningService, *, verbose: bool) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "TicketPlanLocal/0.7.4"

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
            allowed_paths = {"/api/plan", "/api/live/sync"}
            if service.static_refresh_callback is not None:
                allowed_paths.add("/api/community/refresh")
            if request_path not in allowed_paths:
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
                elif request_path == "/api/live/sync":
                    result = service.sync_live(payload)
                else:
                    result = service.plan(payload)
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
    port: int = 8765,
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
    parser.add_argument("--port", type=int, default=8765)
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
