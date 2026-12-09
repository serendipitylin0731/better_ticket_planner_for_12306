"""Experimental, read-only adapter for public 12306 web query resources.

The web endpoints used here are not a versioned public API.  All parsing is kept
in this module so an upstream change cannot silently alter the route planner.
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import re
import tempfile
import time as time_module
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from email.message import Message
from pathlib import Path
from typing import Callable, Iterable, Mapping, MutableMapping, Protocol, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener

from .models import Stop, TrainService, merge_train_numbers


STATION_URL = "https://kyfw.12306.cn/otn/resources/js/framework/station_name.js"
OTN_BASE_URL = "https://kyfw.12306.cn/otn/"
LEFT_TICKET_INIT_URL = "https://kyfw.12306.cn/otn/leftTicket/init"
TRANSFER_INIT_URL = "https://kyfw.12306.cn/otn/lcQuery/init"
STOP_QUERY_URL = "https://kyfw.12306.cn/otn/czxx/queryByTrainNo"
USER_AGENT = "ticket-plan/0.2 (+read-only timetable query)"


class Rail12306Error(RuntimeError):
    """Base class for actionable adapter failures."""


class HttpFetchError(Rail12306Error):
    """The remote resource could not be fetched safely."""


class RemoteSchemaError(Rail12306Error):
    """The remote payload no longer matches the verified web response."""


class SessionRequiredError(RemoteSchemaError):
    """The read-only query session is absent or no longer accepted."""


class StationNotFoundError(Rail12306Error):
    """A station/city selector is absent from the current catalog."""


class _NonRetryableHttpError(HttpFetchError):
    pass


@dataclass(frozen=True, slots=True)
class StationRecord:
    abbreviation: str
    name: str
    code: str
    pinyin: str
    initials: str
    city: str


class StationCatalog:
    def __init__(self, stations: Iterable[StationRecord]):
        self.stations = tuple(stations)
        self._by_name = {station.name: station for station in self.stations}
        cities: dict[str, list[StationRecord]] = {}
        for station in self.stations:
            cities.setdefault(station.city, []).append(station)
        self._by_city = {
            city: tuple(sorted(items, key=lambda item: item.name))
            for city, items in cities.items()
        }

    @property
    def station_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_name))

    @property
    def city_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_city))

    def expand(
        self, selector: str, *, prefer_station: bool = False
    ) -> tuple[StationRecord, ...]:
        value = selector.strip()
        if prefer_station and value in self._by_name:
            return (self._by_name[value],)
        if value in self._by_city:
            return self._by_city[value]
        if value in self._by_name:
            return (self._by_name[value],)
        raise StationNotFoundError(f"12306 station or city not found: {value}")

    def expand_many(
        self, selectors: Iterable[str], *, prefer_station: bool = False
    ) -> tuple[StationRecord, ...]:
        result: dict[str, StationRecord] = {}
        for selector in selectors:
            for station in self.expand(selector, prefer_station=prefer_station):
                result[station.code] = station
        return tuple(sorted(result.values(), key=lambda item: item.code))

    def complete_city_queries(self, names: Sequence[str]) -> dict[str, tuple[str, ...]]:
        """Collect whole cities that have a single official city query point."""
        selected = set(names)
        result = {}
        for city, records in self._by_city.items():
            if city not in selected or len(records) < 2:
                continue
            members = tuple(record.name for record in records)
            if city in members and selected.issuperset(members):
                result[city] = members
        return result

    def query_points(
        self, selectors: Iterable[str], *, prefer_station: bool = False
    ) -> tuple[StationRecord, ...]:
        """Use a city's same-named station code as the official city query key.

        The station set used by the planner still comes from ``expand_many``.
        """

        result: dict[str, StationRecord] = {}
        for selector in selectors:
            value = selector.strip()
            if prefer_station and value in self._by_name:
                station = self._by_name[value]
                result[station.code] = station
                continue
            if value in self._by_city and value in self._by_name:
                station = self._by_name[value]
                result[station.code] = station
                continue
            for station in self.expand(value, prefer_station=prefer_station):
                result[station.code] = station
        return tuple(sorted(result.values(), key=lambda item: item.code))


def parse_station_names(script: str) -> StationCatalog:
    match = re.search(
        r"\bvar\s+station_names\s*=\s*(['\"])(.*?)\1\s*;?",
        script.lstrip("\ufeff"),
        flags=re.DOTALL,
    )
    if match is None:
        raise RemoteSchemaError("station_name.js does not define station_names")
    stations: list[StationRecord] = []
    for item in match.group(2).split("@")[1:]:
        fields = item.split("|")
        if len(fields) < 8:
            raise RemoteSchemaError("station_name.js contains a short station record")
        abbreviation, name, code, pinyin, initials = fields[:5]
        city = fields[7]
        if not name or not code or not city:
            raise RemoteSchemaError("station_name.js contains an incomplete station record")
        stations.append(
            StationRecord(
                abbreviation=abbreviation,
                name=name,
                code=code.upper(),
                pinyin=pinyin,
                initials=initials,
                city=city,
            )
        )
    if not stations:
        raise RemoteSchemaError("station_name.js contains no stations")
    return StationCatalog(stations)


@dataclass(frozen=True, slots=True)
class TransportResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


class HttpTransport(Protocol):
    def get(
        self, url: str, headers: Mapping[str, str], timeout: float
    ) -> TransportResponse: ...


class UrllibTransport:
    """Cookie-aware stdlib HTTP transport."""

    def __init__(self) -> None:
        jar = http.cookiejar.CookieJar()
        self._opener = build_opener(HTTPCookieProcessor(jar))

    def get(
        self, url: str, headers: Mapping[str, str], timeout: float
    ) -> TransportResponse:
        request = Request(url, headers=dict(headers), method="GET")
        try:
            with self._opener.open(request, timeout=timeout) as response:
                response_headers: Message = response.headers
                return TransportResponse(
                    status=response.status,
                    headers=dict(response_headers.items()),
                    body=response.read(),
                )
        except HTTPError as exc:
            return TransportResponse(
                status=exc.code,
                headers=dict(exc.headers.items()) if exc.headers else {},
                body=exc.read(),
            )
        except (URLError, TimeoutError, OSError) as exc:
            raise HttpFetchError(f"request failed for {url}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class CachedResponse:
    url: str
    body: bytes
    content_type: str
    fetched_at: datetime
    from_cache: bool
    stale: bool


PayloadValidator = Callable[[bytes, str], None]


class CachedHttpClient:
    """Rate-limited HTTP client with validated fresh/stale disk caching."""

    def __init__(
        self,
        cache_dir: str | Path,
        *,
        transport: HttpTransport | None = None,
        min_interval: float = 1.0,
        timeout: float = 10.0,
        retries: int = 2,
        allow_stale: bool = True,
        sleeper: Callable[[float], None] = time_module.sleep,
        monotonic: Callable[[], float] = time_module.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if min_interval < 0 or timeout <= 0 or retries < 0:
            raise ValueError("invalid HTTP timing configuration")
        self.cache_dir = Path(cache_dir)
        self.transport = transport or UrllibTransport()
        self.min_interval = min_interval
        self.timeout = timeout
        self.retries = retries
        self.allow_stale = allow_stale
        self._sleep = sleeper
        self._monotonic = monotonic
        self._now = now
        self._last_request_at: float | None = None

    def clear_cache(self) -> int:
        """Remove only response files managed by this client."""

        if not self.cache_dir.is_dir():
            return 0
        removed = 0
        for path in self.cache_dir.iterdir():
            if not path.is_file() or re.fullmatch(
                r"[0-9a-f]{64}\.(?:body|json)", path.name
            ) is None:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            removed += 1
        return removed

    def prune_before(self, cutoff: date) -> int:
        """Remove managed responses whose requested travel date is before cutoff."""

        if not self.cache_dir.is_dir():
            return 0
        removed = 0
        for metadata_path in self.cache_dir.iterdir():
            match = re.fullmatch(r"([0-9a-f]{64})\.json", metadata_path.name)
            if not metadata_path.is_file() or match is None:
                continue
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                url = metadata["url"]
                if not isinstance(url, str):
                    continue
                if hashlib.sha256(url.encode("utf-8")).hexdigest() != match.group(1):
                    continue
                query = parse_qs(urlparse(url).query)
                raw_dates = (
                    query.get("leftTicketDTO.train_date", [])
                    + query.get("depart_date", [])
                    + query.get("train_date", [])
                )
                requested_dates = tuple(date.fromisoformat(value) for value in raw_dates)
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
            if not requested_dates or not any(value < cutoff for value in requested_dates):
                continue
            body_path = self.cache_dir / f"{match.group(1)}.body"
            for path in (body_path, metadata_path):
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
                removed += 1
        return removed

    def get(
        self,
        url: str,
        *,
        ttl: timedelta,
        validator: PayloadValidator,
        headers: Mapping[str, str] | None = None,
        force_refresh: bool = False,
    ) -> CachedResponse:
        cached = self._read_cache(url, validator)
        now = self._now()
        if (
            not force_refresh
            and cached is not None
            and now - cached.fetched_at <= ttl
        ):
            return replace(cached, from_cache=True, stale=False)

        request_headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
            **(dict(headers) if headers else {}),
        }
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            self._wait_for_rate_limit()
            try:
                try:
                    response = self.transport.get(url, request_headers, self.timeout)
                finally:
                    self._last_request_at = self._monotonic()
                if response.status == 429 or response.status >= 500:
                    raise HttpFetchError(f"12306 returned HTTP {response.status}")
                if not 200 <= response.status < 300:
                    raise _NonRetryableHttpError(
                        f"12306 returned HTTP {response.status}"
                    )
                content_type = self._header(response.headers, "content-type")
                validator(response.body, content_type)
                fetched_at = self._now()
                result = CachedResponse(
                    url=url,
                    body=response.body,
                    content_type=content_type,
                    fetched_at=fetched_at,
                    from_cache=False,
                    stale=False,
                )
                self._write_cache(result)
                return result
            except (_NonRetryableHttpError, RemoteSchemaError):
                raise
            except HttpFetchError as exc:
                last_error = exc
                if attempt < self.retries:
                    self._sleep(min(2**attempt, 4))

        if cached is not None and self.allow_stale:
            return replace(cached, from_cache=True, stale=True)
        if last_error is not None:
            raise HttpFetchError(f"unable to fetch {url}: {last_error}") from last_error
        raise HttpFetchError(f"unable to fetch {url}")

    def _wait_for_rate_limit(self) -> None:
        if self._last_request_at is None:
            return
        remaining = self.min_interval - (self._monotonic() - self._last_request_at)
        if remaining > 0:
            self._sleep(remaining)

    def _cache_paths(self, url: str) -> tuple[Path, Path]:
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{key}.body", self.cache_dir / f"{key}.json"

    def _read_cache(
        self, url: str, validator: PayloadValidator
    ) -> CachedResponse | None:
        body_path, metadata_path = self._cache_paths(url)
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            body = body_path.read_bytes()
            if metadata["url"] != url:
                return None
            content_type = str(metadata.get("content_type", ""))
            validator(body, content_type)
            fetched_at = datetime.fromisoformat(metadata["fetched_at"])
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=timezone.utc)
            return CachedResponse(
                url=url,
                body=body,
                content_type=content_type,
                fetched_at=fetched_at,
                from_cache=True,
                stale=False,
            )
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError, RemoteSchemaError):
            return None

    def _write_cache(self, response: CachedResponse) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        body_path, metadata_path = self._cache_paths(response.url)
        metadata = json.dumps(
            {
                "url": response.url,
                "content_type": response.content_type,
                "fetched_at": response.fetched_at.isoformat(),
            },
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        self._atomic_write(body_path, response.body)
        self._atomic_write(metadata_path, metadata)

    def _atomic_write(self, destination: Path, content: bytes) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.name}.", dir=self.cache_dir
        )
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, destination)
        finally:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass

    @staticmethod
    def _header(headers: Mapping[str, str], name: str) -> str:
        target = name.lower()
        for key, value in headers.items():
            if key.lower() == target:
                return value
        return ""


@dataclass(frozen=True, slots=True)
class TrainReference:
    internal_train_no: str
    train_no: str
    from_code: str
    to_code: str
    service_date: date


def parse_left_ticket(document: object) -> tuple[TrainReference, ...]:
    if not isinstance(document, dict):
        raise RemoteSchemaError("left-ticket response must be an object")
    if document.get("httpstatus") != 200:
        raise RemoteSchemaError("left-ticket response does not report HTTP 200")
    data = document.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        raise RemoteSchemaError("left-ticket response is missing data.result")
    references: list[TrainReference] = []
    for index, row in enumerate(data["result"]):
        if not isinstance(row, str):
            raise RemoteSchemaError(f"left-ticket row {index} is not a string")
        fields = row.split("|")
        if len(fields) < 18:
            raise RemoteSchemaError(f"left-ticket row {index} has too few fields")
        try:
            service_date = datetime.strptime(fields[13], "%Y%m%d").date()
        except ValueError as exc:
            raise RemoteSchemaError(
                f"left-ticket row {index} has an invalid service date"
            ) from exc
        if not all((fields[2], fields[3], fields[6], fields[7])):
            raise RemoteSchemaError(f"left-ticket row {index} lacks train identifiers")
        references.append(
            TrainReference(
                internal_train_no=fields[2],
                train_no=fields[3],
                from_code=fields[6],
                to_code=fields[7],
                service_date=service_date,
            )
        )
    return tuple(references)


def parse_transfer_stations(document: object) -> tuple[str, ...]:
    if not isinstance(document, dict) or document.get("status") is not True:
        raise RemoteSchemaError("12306 transfer query did not succeed")
    data = document.get("data")
    rows = data.get("middleList") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise RemoteSchemaError("12306 transfer response is missing data.middleList")
    stations: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("middle_station_code"), str):
            raise RemoteSchemaError("12306 transfer result lacks a station code")
        if row.get("same_station") == "0" and row.get("same_train") != "Y":
            stations.append(row["middle_station_code"])
    return tuple(dict.fromkeys(stations))


def _clock(value: object) -> time | None:
    if value in (None, "", "----"):
        return None
    if not isinstance(value, str):
        raise RemoteSchemaError("stop time must be HH:MM or ----")
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise RemoteSchemaError(f"invalid stop time: {value!r}") from exc


def parse_train_stops(document: object, reference: TrainReference) -> TrainService:
    if not isinstance(document, dict) or document.get("httpstatus") != 200:
        raise RemoteSchemaError("train-stop response does not report HTTP 200")
    outer_data = document.get("data")
    rows = outer_data.get("data") if isinstance(outer_data, dict) else None
    if not isinstance(rows, list) or len(rows) < 2:
        raise RemoteSchemaError("train-stop response must contain at least two stops")

    previous: datetime | None = None
    current_day = 0

    def advance(clock: time | None) -> datetime | None:
        nonlocal current_day, previous
        if clock is None:
            return None
        candidate = datetime.combine(
            reference.service_date + timedelta(days=current_day), clock
        )
        while previous is not None and candidate < previous:
            current_day += 1
            candidate = datetime.combine(
                reference.service_date + timedelta(days=current_day), clock
            )
        previous = candidate
        return candidate

    stops: list[Stop] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("station_name"), str):
            raise RemoteSchemaError(f"train-stop row {index} lacks station_name")
        arrival = advance(_clock(row.get("arrive_time")))
        departure_clock = None if index == len(rows) - 1 else _clock(row.get("start_time"))
        departure = advance(departure_clock)
        stops.append(
            Stop(
                station=row["station_name"].strip(),
                arrival=arrival,
                departure=departure,
            )
        )
    try:
        return TrainService(
            train_no=reference.train_no,
            service_date=reference.service_date,
            stops=tuple(stops),
            service_id=reference.internal_train_no,
        )
    except ValueError as exc:
        raise RemoteSchemaError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class DataSourceMetadata:
    fetched_at: datetime | None
    response_count: int
    cached_count: int
    stale: bool


class Rail12306Client:
    def __init__(self, http: CachedHttpClient):
        self.http = http
        self._responses: list[CachedResponse] = []
        self._session_initialized = False
        self._station_catalog: StationCatalog | None = None
        self._transfer_url: str | None = None

    def reset_metadata(self) -> None:
        self._responses.clear()

    @property
    def metadata(self) -> DataSourceMetadata:
        return DataSourceMetadata(
            fetched_at=(
                min(response.fetched_at for response in self._responses)
                if self._responses
                else None
            ),
            response_count=len(self._responses),
            cached_count=sum(response.from_cache for response in self._responses),
            stale=any(response.stale for response in self._responses),
        )

    def station_catalog(self) -> StationCatalog:
        if self._station_catalog is not None:
            return self._station_catalog
        response = self._get(
            STATION_URL,
            ttl=timedelta(days=7),
            validator=self._validate_station_script,
            accept="application/javascript, text/javascript, */*; q=0.1",
        )
        self._station_catalog = parse_station_names(response.body.decode("utf-8-sig"))
        return self._station_catalog

    def discover_left_ticket_url(self, *, force_refresh: bool = False) -> str:
        must_initialize_session = force_refresh or not self._session_initialized
        response = self._get(
            LEFT_TICKET_INIT_URL,
            ttl=timedelta(hours=6),
            validator=self._validate_left_ticket_init,
            accept="text/html, */*; q=0.1",
            force_refresh=must_initialize_session,
        )
        if must_initialize_session and response.from_cache:
            raise HttpFetchError("无法建立 12306 查询会话：初始化页网络请求失败")
        self._session_initialized = True
        html = response.body.decode("utf-8-sig")
        match = re.search(r"\bCLeftTicketUrl\s*=\s*['\"]([^'\"]+)['\"]", html)
        if match is None:
            raise RemoteSchemaError("left-ticket page does not expose CLeftTicketUrl")
        return urljoin(OTN_BASE_URL, match.group(1))

    def query_pair(
        self, travel_date: date, from_code: str, to_code: str
    ) -> tuple[TrainReference, ...]:
        endpoint = self.discover_left_ticket_url()
        query = urlencode(
            {
                "leftTicketDTO.train_date": travel_date.isoformat(),
                "leftTicketDTO.from_station": from_code,
                "leftTicketDTO.to_station": to_code,
                "purpose_codes": "ADULT",
            }
        )
        document = self._get_json(
            f"{endpoint}?{query}",
            ttl=timedelta(minutes=30),
            referer=LEFT_TICKET_INIT_URL,
            schema_validator=parse_left_ticket,
        )
        return parse_left_ticket(document)

    def query_transfer_stations(
        self, travel_date: date, from_code: str, to_code: str
    ) -> tuple[str, ...]:
        if self._transfer_url is None:
            def validate_init(body: bytes, content_type: str) -> None:
                if b"lc_search_url" not in body:
                    raise RemoteSchemaError("12306 transfer initialization page has changed")

            response = self._get(
                TRANSFER_INIT_URL,
                ttl=timedelta(hours=6),
                validator=validate_init,
                accept="text/html, */*; q=0.1",
                force_refresh=True,
            )
            match = re.search(
                rb"\blc_search_url\s*=\s*['\"](/lcquery/query[A-Za-z]+)['\"]",
                response.body,
            )
            if match is None:
                raise RemoteSchemaError("12306 transfer page does not expose its query endpoint")
            self._transfer_url = urljoin(TRANSFER_INIT_URL, match.group(1).decode("ascii"))
        query = urlencode({
            "train_date": travel_date.isoformat(),
            "from_station_telecode": from_code,
            "to_station_telecode": to_code,
            "middle_station": "",
            "result_index": "0",
            "can_query": "Y",
            "isShowWZ": "N",
            "purpose_codes": "00",
            "channel": "E",
        })
        document = self._get_json(
            f"{self._transfer_url}?{query}",
            ttl=timedelta(minutes=30),
            referer=TRANSFER_INIT_URL,
            schema_validator=parse_transfer_stations,
        )
        return parse_transfer_stations(document)

    def train_stops(self, reference: TrainReference) -> TrainService:
        query = urlencode(
            {
                "train_no": reference.internal_train_no,
                "from_station_telecode": reference.from_code,
                "to_station_telecode": reference.to_code,
                "depart_date": reference.service_date.isoformat(),
            }
        )
        document = self._get_json(
            f"{STOP_QUERY_URL}?{query}",
            ttl=timedelta(hours=6),
            referer=LEFT_TICKET_INIT_URL,
            schema_validator=lambda value: parse_train_stops(value, reference),
        )
        return parse_train_stops(document, reference)

    def _get_json(
        self,
        url: str,
        *,
        ttl: timedelta,
        referer: str,
        schema_validator: Callable[[object], object] | None = None,
        retry_session: bool = True,
    ) -> object:
        def validate(body: bytes, content_type: str) -> None:
            self._validate_json(body, content_type)
            if schema_validator is not None:
                schema_validator(json.loads(body.decode("utf-8-sig")))

        try:
            response = self._get(
                url,
                ttl=ttl,
                validator=validate,
                accept="application/json, text/javascript, */*; q=0.1",
                referer=referer,
            )
        except SessionRequiredError:
            if not retry_session:
                raise
            self.discover_left_ticket_url(force_refresh=True)
            return self._get_json(
                url,
                ttl=ttl,
                referer=referer,
                schema_validator=schema_validator,
                retry_session=False,
            )
        try:
            return json.loads(response.body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RemoteSchemaError(f"invalid JSON from {url}") from exc

    def _get(
        self,
        url: str,
        *,
        ttl: timedelta,
        validator: PayloadValidator,
        accept: str,
        referer: str | None = None,
        force_refresh: bool = False,
    ) -> CachedResponse:
        headers = {"Accept": accept}
        if referer:
            headers["Referer"] = referer
        response = self.http.get(
            url,
            ttl=ttl,
            validator=validator,
            headers=headers,
            force_refresh=force_refresh,
        )
        self._responses.append(response)
        return response

    @staticmethod
    def _validate_station_script(body: bytes, content_type: str) -> None:
        if b"station_names" not in body or b"@" not in body:
            raise RemoteSchemaError("station resource is not station_name.js")

    @staticmethod
    def _validate_left_ticket_init(body: bytes, content_type: str) -> None:
        if b"CLeftTicketUrl" not in body:
            raise RemoteSchemaError("left-ticket initialization page has changed")

    @staticmethod
    def _validate_json(body: bytes, content_type: str) -> None:
        lowered = content_type.lower()
        if "html" in lowered or body.lstrip().startswith((b"<!DOCTYPE", b"<html")):
            raise SessionRequiredError("12306 返回了登录页面，查询会话可能已失效或受到访问限制")
        try:
            document = json.loads(body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RemoteSchemaError("12306 returned invalid JSON") from exc
        if not isinstance(document, dict):
            raise RemoteSchemaError("12306 JSON response is not an object")


class Rail12306Provider:
    """Build a finite timetable snapshot from explicitly bounded station pairs."""

    def __init__(
        self,
        client: Rail12306Client,
        *,
        travel_date: date,
        origins: Sequence[str],
        destinations: Sequence[str],
        via_stations: Sequence[str] = (),
        max_pairs: int = 24,
        include_next_day: bool = True,
        exact_endpoints: bool = False,
        exact_vias: bool = False,
        endpoint_members: Mapping[str, Sequence[str]] | None = None,
        services_by_key: MutableMapping[tuple[date, str], TrainService] | None = None,
        on_service: Callable[[TrainService], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        if not origins or not destinations:
            raise ValueError("origins and destinations must not be empty")
        if max_pairs < 1:
            raise ValueError("max_pairs must be positive")
        self.client = client
        self.travel_date = travel_date
        self.origins = tuple(origins)
        self.destinations = tuple(destinations)
        self.via_stations = tuple(via_stations)
        self.max_pairs = max_pairs
        self.include_next_day = include_next_day
        self.exact_endpoints = exact_endpoints
        self.exact_vias = exact_vias
        self.endpoint_members = endpoint_members or {}
        self.services_by_key = services_by_key if services_by_key is not None else {}
        self.on_service = on_service
        self.should_stop = should_stop or (lambda: False)
        self.resolved_origins: tuple[str, ...] = ()
        self.resolved_destinations: tuple[str, ...] = ()
        self.resolved_vias: tuple[str, ...] = ()
        self.resolved_groups: dict[str, tuple[str, ...]] = {}

    @property
    def metadata(self) -> DataSourceMetadata:
        return self.client.metadata

    def load(self) -> tuple[TrainService, ...]:
        self.client.reset_metadata()
        catalog = self.client.station_catalog()
        vias = (
            catalog.expand_many(
                self.via_stations, prefer_station=self.exact_vias
            )
            if self.via_stations
            else ()
        )
        self.resolved_vias = tuple(station.name for station in vias)
        self.resolved_groups = {}
        for selector in dict.fromkeys((*self.origins, *self.destinations)):
            self.resolved_groups[selector] = tuple(self.endpoint_members.get(selector, ())) or tuple(
                station.name for station in catalog.expand(selector, prefer_station=self.exact_endpoints)
            )
        self.resolved_origins = tuple(dict.fromkeys(
            station for name in self.origins for station in self.resolved_groups[name]
        ))
        self.resolved_destinations = tuple(dict.fromkeys(
            station for name in self.destinations for station in self.resolved_groups[name]
        ))
        for selector in dict.fromkeys(self.via_stations):
            self.resolved_groups.setdefault(
                selector,
                tuple(
                    station.name
                    for station in catalog.expand(
                        selector, prefer_station=self.exact_vias
                    )
                ),
            )

        origin_codes = {
            station.code
            for station in catalog.query_points(
                self.origins, prefer_station=self.exact_endpoints
            )
        }
        destination_codes = {
            station.code
            for station in catalog.query_points(
                self.destinations, prefer_station=self.exact_endpoints
            )
        }
        via_codes = {
            station.code
            for station in catalog.query_points(
                self.via_stations, prefer_station=self.exact_vias
            )
        }

        allowed_codes = {
            catalog.expand(name, prefer_station=True)[0].code: {
                station.code for station in catalog.expand_many(members, prefer_station=True)
            }
            for name, members in self.endpoint_members.items()
            if name in self.origins or name in self.destinations
        }

        sources = origin_codes | via_codes
        targets = destination_codes | via_codes
        pairs = sorted(
            (source, target)
            for source in sources
            for target in targets
            if source != target
            and not (source in via_codes and target in origin_codes)
        )
        if len(pairs) > self.max_pairs:
            raise Rail12306Error(
                f"query expands to {len(pairs)} station pairs; max_pairs is {self.max_pairs}"
            )

        references: dict[tuple[date, str], TrainReference] = {}
        for source, target in pairs:
            if self.should_stop():
                break
            dates = [self.travel_date]
            if self.include_next_day and source in via_codes:
                dates.append(self.travel_date + timedelta(days=1))
            for query_date in dates:
                if self.should_stop():
                    break
                for reference in self.client.query_pair(query_date, source, target):
                    if self.exact_endpoints:
                        if (
                            source in origin_codes
                            and reference.from_code not in allowed_codes.get(source, (source,))
                        ):
                            continue
                        if (
                            self.exact_vias
                            and source in via_codes and source not in origin_codes
                            and reference.from_code != source
                        ):
                            continue
                        if (
                            target in destination_codes
                            and reference.to_code not in allowed_codes.get(target, (target,))
                        ):
                            continue
                        if (
                            self.exact_vias
                            and target in via_codes and target not in destination_codes
                            and reference.to_code != target
                        ):
                            continue
                    reference_key = (
                        reference.service_date,
                        reference.internal_train_no,
                    )
                    existing_reference = references.get(reference_key)
                    if existing_reference is None:
                        references[reference_key] = reference
                    else:
                        references[reference_key] = replace(
                            existing_reference,
                            train_no=merge_train_numbers(
                                existing_reference.train_no,
                                reference.train_no,
                            ),
                        )

        services: dict[tuple[date, str], TrainService] = {}
        for key, reference in references.items():
            if self.should_stop():
                break
            service = self.services_by_key.get(key)
            if service is None:
                service = self.client.train_stops(reference)
            else:
                service = replace(service, train_no=merge_train_numbers(service.train_no, reference.train_no))
            self.services_by_key[key] = service
            services[service.service_key] = service
            if self.on_service is not None:
                self.on_service(service)
        return tuple(
            sorted(
                services.values(),
                key=lambda service: (
                    service.stops[0].departure or datetime.min,
                    service.train_no,
                ),
            )
        )
