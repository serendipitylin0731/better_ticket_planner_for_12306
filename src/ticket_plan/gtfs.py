"""Safe, dependency-free GTFS importer for community timetable snapshots."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterator

from .models import Stop, TrainService
from .providers import timetable_document


SOURCE_REPOSITORY = "https://github.com/wensimehrp/chinese-railway-gtfs"
LATEST_ASSET_URL = f"{SOURCE_REPOSITORY}/releases/latest/download/output_gtfs.zip"
LICENSE_NOTICE = (
    "上游 GTFS 数据按 CC BY 4.0 发布；使用或再分发时请注明来源、许可及修改。"
    "https://github.com/wensimehrp/chinese-railway-gtfs/blob/main/LICENSE"
)

MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_MEMBER_BYTES = 192 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_MEMBERS = 64
REQUIRED_FILES = frozenset({"stops.txt", "trips.txt", "stop_times.txt"})
TIMETABLE_FILES = REQUIRED_FILES | {"calendar.txt", "calendar_dates.txt"}
_LINE_TRIP_RE = re.compile(r"[（(]全线[）)]\s*$")


class GtfsDataError(ValueError):
    """Raised when a GTFS archive cannot be normalized safely."""


@dataclass(frozen=True, slots=True)
class DownloadedArchive:
    path: Path
    requested_url: str
    resolved_url: str
    release: str | None
    sha256: str
    downloaded_at: datetime | None
    from_cache: bool


@dataclass(frozen=True, slots=True)
class _Trip:
    trip_id: str
    train_no: str


@dataclass(frozen=True, slots=True)
class _StopTime:
    sequence: int
    station: str
    arrival: datetime | None
    departure: datetime | None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise GtfsDataError(f"无法读取 GTFS 文件：{path}") from exc
    return digest.hexdigest()


def _safe_member_map(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    infos = archive.infolist()
    if len(infos) > MAX_MEMBERS:
        raise GtfsDataError(f"GTFS ZIP 文件数超过安全上限 {MAX_MEMBERS}")

    members: dict[str, zipfile.ZipInfo] = {}
    total_size = 0
    for info in infos:
        path = PurePosixPath(info.filename)
        if (
            info.is_dir()
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in info.filename
        ):
            if info.is_dir():
                continue
            raise GtfsDataError(f"GTFS ZIP 包含不安全路径：{info.filename}")
        basename = path.name.lower()
        if basename in members:
            raise GtfsDataError(f"GTFS ZIP 中存在重复文件名：{basename}")
        if basename in TIMETABLE_FILES:
            if info.file_size > MAX_MEMBER_BYTES:
                raise GtfsDataError(f"GTFS 文件过大：{info.filename}")
            total_size += info.file_size
            if total_size > MAX_TOTAL_BYTES:
                raise GtfsDataError("GTFS 解压后总大小超过安全上限")
        members[basename] = info

    missing = REQUIRED_FILES - members.keys()
    if missing:
        raise GtfsDataError(f"GTFS 缺少必需文件：{', '.join(sorted(missing))}")
    return members


def validate_gtfs_zip(path: Path) -> None:
    try:
        if path.stat().st_size > MAX_ARCHIVE_BYTES:
            raise GtfsDataError("GTFS ZIP 超过 128 MiB 安全上限")
        with zipfile.ZipFile(path) as archive:
            members = _safe_member_map(archive)
            total_size = 0
            for name in sorted(TIMETABLE_FILES & members.keys()):
                with archive.open(members[name]) as source:
                    member_size = 0
                    while chunk := source.read(1024 * 1024):
                        member_size += len(chunk)
                        total_size += len(chunk)
                        if member_size > MAX_MEMBER_BYTES:
                            raise GtfsDataError(f"GTFS 文件过大：{name}")
                        if total_size > MAX_TOTAL_BYTES:
                            raise GtfsDataError("GTFS 解压后总大小超过安全上限")
    except FileNotFoundError as exc:
        raise GtfsDataError(f"GTFS 文件不存在：{path}") from exc
    except zipfile.BadZipFile as exc:
        raise GtfsDataError("文件不是有效的 GTFS ZIP") from exc
    except OSError as exc:
        raise GtfsDataError(f"无法读取 GTFS ZIP：{path}") from exc


def _csv_rows(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
) -> Iterator[dict[str, str]]:
    with archive.open(info) as raw:
        with io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text:
            reader = csv.DictReader(text)
            if reader.fieldnames is None:
                raise GtfsDataError(f"{info.filename} 缺少 CSV 表头")
            for row_number, row in enumerate(reader, start=2):
                if None in row:
                    raise GtfsDataError(
                        f"{info.filename} 第 {row_number} 行列数与表头不一致"
                    )
                yield {key: (value or "").strip() for key, value in row.items()}


def _require_columns(
    row: dict[str, str], columns: tuple[str, ...], filename: str
) -> None:
    missing = [column for column in columns if column not in row]
    if missing:
        raise GtfsDataError(f"{filename} 缺少字段：{', '.join(missing)}")


def _active_service_ids(
    archive: zipfile.ZipFile,
    members: dict[str, zipfile.ZipInfo],
    service_date: date,
) -> tuple[set[str] | None, bool]:
    calendar = members.get("calendar.txt")
    exceptions = members.get("calendar_dates.txt")
    if calendar is None and exceptions is None:
        return None, True

    active: set[str] = set()
    if calendar is not None:
        weekday = (
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        )[service_date.weekday()]
        for row in _csv_rows(archive, calendar):
            _require_columns(
                row,
                ("service_id", weekday, "start_date", "end_date"),
                calendar.filename,
            )
            try:
                start = datetime.strptime(row["start_date"], "%Y%m%d").date()
                end = datetime.strptime(row["end_date"], "%Y%m%d").date()
            except ValueError as exc:
                raise GtfsDataError("calendar.txt 日期必须为 YYYYMMDD") from exc
            if start <= service_date <= end and row[weekday] == "1":
                active.add(row["service_id"])

    if exceptions is not None:
        target = service_date.strftime("%Y%m%d")
        for row in _csv_rows(archive, exceptions):
            _require_columns(
                row, ("service_id", "date", "exception_type"), exceptions.filename
            )
            if row["date"] != target:
                continue
            if row["exception_type"] == "1":
                active.add(row["service_id"])
            elif row["exception_type"] == "2":
                active.discard(row["service_id"])
            else:
                raise GtfsDataError("calendar_dates.txt exception_type 必须为 1 或 2")
    return active, False


def _parse_gtfs_time(value: str, service_date: date) -> datetime | None:
    if not value:
        return None
    parts = value.split(":")
    if len(parts) != 3:
        raise GtfsDataError(f"无效 GTFS 时间：{value!r}")
    try:
        hours, minutes, seconds = (int(part) for part in parts)
    except ValueError as exc:
        raise GtfsDataError(f"无效 GTFS 时间：{value!r}") from exc
    if hours < 0 or not 0 <= minutes < 60 or not 0 <= seconds < 60:
        raise GtfsDataError(f"无效 GTFS 时间：{value!r}")
    return datetime.combine(service_date, datetime.min.time()) + timedelta(
        hours=hours, minutes=minutes, seconds=seconds
    )


def _train_name(row: dict[str, str]) -> str:
    return (
        row.get("trip_short_name", "")
        or row.get("trip_headsign", "")
        or row["trip_id"]
    ).strip()


class GtfsTimetableProvider:
    """Normalize a static GTFS ZIP for one requested service date."""

    def __init__(self, path: str | Path, *, service_date: date):
        self.path = Path(path)
        self.service_date = service_date
        self.metadata: dict[str, object] = {}

    def load(self) -> tuple[TrainService, ...]:
        validate_gtfs_zip(self.path)
        try:
            with zipfile.ZipFile(self.path) as archive:
                members = _safe_member_map(archive)
                active_ids, assumed_all = _active_service_ids(
                    archive, members, self.service_date
                )
                stops = self._read_stops(archive, members["stops.txt"])
                trips, synthetic_count, inactive_count = self._read_trips(
                    archive, members["trips.txt"], active_ids
                )
                stop_times, invalid_trip_ids = self._read_stop_times(
                    archive, members["stop_times.txt"], trips, stops
                )
        except zipfile.BadZipFile as exc:
            raise GtfsDataError("文件不是有效的 GTFS ZIP") from exc
        except OSError as exc:
            raise GtfsDataError(f"无法读取 GTFS ZIP：{self.path}") from exc

        services: list[TrainService] = []
        short_trip_count = 0
        used_names: set[str] = set()
        renamed_count = 0
        for trip_id, trip in trips.items():
            if trip_id in invalid_trip_ids:
                continue
            rows = sorted(stop_times.get(trip_id, ()), key=lambda item: item.sequence)
            if len(rows) < 2:
                short_trip_count += 1
                continue
            normalized: list[Stop] = []
            for index, row in enumerate(rows):
                arrival = row.arrival or row.departure
                departure = row.departure or row.arrival
                if index == 0:
                    arrival = None
                if index == len(rows) - 1:
                    departure = None
                normalized.append(
                    Stop(row.station, arrival=arrival, departure=departure)
                )

            train_no = trip.train_no
            renamed = False
            if train_no in used_names:
                train_no = f"{train_no} [{trip_id}]"
                suffix = 2
                while train_no in used_names:
                    train_no = f"{trip.train_no} [{trip_id}-{suffix}]"
                    suffix += 1
                renamed = True
            try:
                services.append(
                    TrainService(train_no, self.service_date, tuple(normalized))
                )
            except ValueError:
                invalid_trip_ids.add(trip_id)
                continue
            used_names.add(train_no)
            if renamed:
                renamed_count += 1

        if not services:
            raise GtfsDataError(
                f"GTFS 在 {self.service_date.isoformat()} 没有可导入的有效车次"
            )
        self.metadata = {
            "requested_date": self.service_date.isoformat(),
            "service_count": len(services),
            "inactive_trip_count": inactive_count,
            "synthetic_line_trip_count": synthetic_count,
            "short_trip_count": short_trip_count,
            "invalid_trip_count": len(invalid_trip_ids),
            "renamed_duplicate_count": renamed_count,
            "calendar_assumption": (
                "calendar.txt 与 calendar_dates.txt 均不存在，已将全部 trip 应用于所选日期"
                if assumed_all
                else None
            ),
        }
        return tuple(services)

    @staticmethod
    def _read_stops(
        archive: zipfile.ZipFile, info: zipfile.ZipInfo
    ) -> dict[str, str]:
        result: dict[str, str] = {}
        for row in _csv_rows(archive, info):
            _require_columns(row, ("stop_id", "stop_name"), info.filename)
            if not row["stop_id"] or not row["stop_name"]:
                raise GtfsDataError("stops.txt 的 stop_id/stop_name 不能为空")
            if row["stop_id"] in result:
                raise GtfsDataError(f"stops.txt 重复 stop_id：{row['stop_id']}")
            result[row["stop_id"]] = row["stop_name"]
        return result

    @staticmethod
    def _read_trips(
        archive: zipfile.ZipFile,
        info: zipfile.ZipInfo,
        active_ids: set[str] | None,
    ) -> tuple[dict[str, _Trip], int, int]:
        result: dict[str, _Trip] = {}
        synthetic_count = 0
        inactive_count = 0
        for row in _csv_rows(archive, info):
            _require_columns(row, ("trip_id", "service_id"), info.filename)
            trip_id = row["trip_id"]
            if not trip_id:
                raise GtfsDataError("trips.txt 的 trip_id 不能为空")
            if active_ids is not None and row["service_id"] not in active_ids:
                inactive_count += 1
                continue
            train_no = _train_name(row)
            if _LINE_TRIP_RE.search(train_no):
                synthetic_count += 1
                continue
            if trip_id in result:
                raise GtfsDataError(f"trips.txt 重复 trip_id：{trip_id}")
            result[trip_id] = _Trip(trip_id, train_no)
        return result, synthetic_count, inactive_count

    def _read_stop_times(
        self,
        archive: zipfile.ZipFile,
        info: zipfile.ZipInfo,
        trips: dict[str, _Trip],
        stops: dict[str, str],
    ) -> tuple[dict[str, list[_StopTime]], set[str]]:
        result: dict[str, list[_StopTime]] = defaultdict(list)
        invalid_trip_ids: set[str] = set()
        seen_sequences: set[tuple[str, int]] = set()
        for row in _csv_rows(archive, info):
            _require_columns(
                row,
                (
                    "trip_id",
                    "arrival_time",
                    "departure_time",
                    "stop_id",
                    "stop_sequence",
                ),
                info.filename,
            )
            trip_id = row["trip_id"]
            if trip_id not in trips:
                continue
            try:
                sequence = int(row["stop_sequence"])
            except ValueError as exc:
                raise GtfsDataError("stop_times.txt stop_sequence 必须为整数") from exc
            key = trip_id, sequence
            if key in seen_sequences:
                raise GtfsDataError(
                    f"stop_times.txt 车次 {trip_id} 重复 stop_sequence {sequence}"
                )
            seen_sequences.add(key)
            try:
                station = stops[row["stop_id"]]
            except KeyError as exc:
                raise GtfsDataError(
                    f"stop_times.txt 引用了未知 stop_id：{row['stop_id']}"
                ) from exc
            arrival = _parse_gtfs_time(row["arrival_time"], self.service_date)
            departure = _parse_gtfs_time(row["departure_time"], self.service_date)
            if arrival is None and departure is None:
                raise GtfsDataError(
                    f"stop_times.txt 车次 {trip_id} 的到发时间不能同时为空"
                )
            if arrival is not None and departure is not None and arrival > departure:
                invalid_trip_ids.add(trip_id)
                continue
            result[trip_id].append(
                _StopTime(sequence, station, arrival, departure)
            )
        return result, invalid_trip_ids


def _release_from_url(url: str) -> str | None:
    match = re.search(r"/releases/download/([^/]+)/", url)
    return match.group(1) if match else None


def _copy_limited(source: BinaryIO, target: BinaryIO) -> None:
    total = 0
    while True:
        chunk = source.read(1024 * 1024)
        if not chunk:
            return
        total += len(chunk)
        if total > MAX_ARCHIVE_BYTES:
            raise GtfsDataError("下载的 GTFS ZIP 超过 128 MiB 安全上限")
        target.write(chunk)


def download_latest(cache_path: str | Path, *, timeout: float = 45.0) -> DownloadedArchive:
    """Download the fixed upstream latest asset, falling back to valid local cache."""

    cache = Path(cache_path)
    cache.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache.with_name(f".{cache.name}.download")
    request = urllib.request.Request(
        LATEST_ASSET_URL,
        headers={"User-Agent": "ticket-plan/0.4 static GTFS importer"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            resolved = urllib.parse.urlsplit(response.geturl())
            resolved_url = urllib.parse.urlunsplit(
                (resolved.scheme, resolved.netloc, resolved.path, "", "")
            )
            with temporary.open("wb") as output:
                _copy_limited(response, output)
        validate_gtfs_zip(temporary)
        temporary.replace(cache)
        digest = sha256_file(cache)
        return DownloadedArchive(
            path=cache,
            requested_url=LATEST_ASSET_URL,
            resolved_url=resolved_url,
            release=_release_from_url(resolved_url),
            sha256=digest,
            downloaded_at=datetime.now(timezone.utc),
            from_cache=False,
        )
    except (OSError, urllib.error.URLError, GtfsDataError) as exc:
        try:
            validate_gtfs_zip(cache)
        except GtfsDataError:
            raise GtfsDataError(f"无法下载最新 GTFS，且没有有效缓存：{exc}") from exc
        return DownloadedArchive(
            path=cache,
            requested_url=LATEST_ASSET_URL,
            resolved_url=LATEST_ASSET_URL,
            release=None,
            sha256=sha256_file(cache),
            downloaded_at=None,
            from_cache=True,
        )
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def timetable_from_archive(
    archive: DownloadedArchive, service_date: date
) -> dict[str, object]:
    """Build the project's normalized document with complete provenance metadata."""

    provider = GtfsTimetableProvider(archive.path, service_date=service_date)
    services = provider.load()
    metadata: dict[str, object] = {
        "source": "community static GTFS",
        "source_repository": (
            SOURCE_REPOSITORY
            if archive.requested_url.startswith(SOURCE_REPOSITORY)
            else None
        ),
        "source_url": archive.requested_url,
        "resolved_url": archive.resolved_url,
        "release": archive.release,
        "source_sha256": archive.sha256,
        "downloaded_at": (
            archive.downloaded_at.isoformat() if archive.downloaded_at else None
        ),
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "from_cache": archive.from_cache,
        "license_notice": LICENSE_NOTICE,
        **provider.metadata,
    }
    return timetable_document(services, metadata=metadata)
