"""Timetable provider boundary and deterministic JSON implementation."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Iterable, Protocol, Sequence

from .models import Stop, TrainService


class TimetableDataError(ValueError):
    """Raised when provider input cannot be normalized safely."""


class TimetableProvider(Protocol):
    def load(self) -> Sequence[TrainService]: ...


def _event_time(service_date: date, day: int, value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TimetableDataError("arrival/departure must be HH:MM or null")
    try:
        parsed = time.fromisoformat(value)
    except ValueError as exc:
        raise TimetableDataError(f"invalid time {value!r}; expected HH:MM") from exc
    if day < 0:
        raise TimetableDataError("day must not be negative")
    return datetime.combine(service_date + timedelta(days=day), parsed)


class JsonTimetableProvider:
    """Load the normalized, versionable timetable format described in DESIGN.md."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> tuple[TrainService, ...]:
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise TimetableDataError(f"cannot read timetable: {self.path}") from exc
        except json.JSONDecodeError as exc:
            raise TimetableDataError(f"invalid JSON in {self.path}: {exc}") from exc

        if not isinstance(document, dict) or not isinstance(
            document.get("services"), list
        ):
            raise TimetableDataError("top-level JSON must contain a services array")

        services: list[TrainService] = []
        seen: set[tuple[date, str]] = set()
        for service_index, raw_service in enumerate(document["services"]):
            try:
                service = self._parse_service(raw_service)
            except (KeyError, TypeError, ValueError) as exc:
                if isinstance(exc, TimetableDataError):
                    raise
                raise TimetableDataError(
                    f"invalid service at index {service_index}: {exc}"
                ) from exc
            if service.service_key in seen:
                raise TimetableDataError(
                    f"duplicate service {service.train_no} on {service.service_date}"
                )
            seen.add(service.service_key)
            services.append(service)
        return tuple(services)

    @staticmethod
    def _parse_service(raw: object) -> TrainService:
        if not isinstance(raw, dict):
            raise TimetableDataError("service must be an object")
        train_no = raw["train_no"]
        if not isinstance(train_no, str):
            raise TimetableDataError("train_no must be a string")
        service_id = raw.get("service_id")
        if service_id is not None and not isinstance(service_id, str):
            raise TimetableDataError("service_id must be a string or null")
        try:
            service_date = date.fromisoformat(raw["service_date"])
        except (TypeError, ValueError) as exc:
            raise TimetableDataError("service_date must be YYYY-MM-DD") from exc
        raw_stops = raw["stops"]
        if not isinstance(raw_stops, list):
            raise TimetableDataError("stops must be an array")

        stops: list[Stop] = []
        for raw_stop in raw_stops:
            if not isinstance(raw_stop, dict):
                raise TimetableDataError("stop must be an object")
            day = raw_stop.get("day", 0)
            arrival_day = raw_stop.get("arrival_day", day)
            departure_day = raw_stop.get("departure_day", day)
            if any(
                not isinstance(value, int) or isinstance(value, bool)
                for value in (arrival_day, departure_day)
            ):
                raise TimetableDataError("day values must be integers")
            station = raw_stop["station"]
            if not isinstance(station, str):
                raise TimetableDataError("station must be a string")
            stops.append(
                Stop(
                    station=station.strip(),
                    arrival=_event_time(
                        service_date, arrival_day, raw_stop.get("arrival")
                    ),
                    departure=_event_time(
                        service_date, departure_day, raw_stop.get("departure")
                    ),
                )
            )
        try:
            return TrainService(
                train_no=train_no.strip(),
                service_date=service_date,
                stops=tuple(stops),
                service_id=service_id.strip() if service_id else None,
            )
        except ValueError as exc:
            raise TimetableDataError(str(exc)) from exc


def timetable_document(
    services: Iterable[TrainService], *, metadata: dict[str, object] | None = None
) -> dict[str, object]:
    """Serialize normalized services without losing cross-midnight dwell times."""

    result: dict[str, object] = {}
    if metadata:
        result["metadata"] = metadata
    encoded_services: list[dict[str, object]] = []
    for service in services:
        stops: list[dict[str, object]] = []
        for stop in service.stops:
            arrival_day = (
                (stop.arrival.date() - service.service_date).days
                if stop.arrival is not None
                else 0
            )
            departure_day = (
                (stop.departure.date() - service.service_date).days
                if stop.departure is not None
                else arrival_day
            )
            encoded: dict[str, object] = {
                "station": stop.station,
                "arrival": (
                    stop.arrival.strftime("%H:%M") if stop.arrival is not None else None
                ),
                "departure": (
                    stop.departure.strftime("%H:%M")
                    if stop.departure is not None
                    else None
                ),
            }
            if arrival_day == departure_day:
                encoded["day"] = arrival_day
            else:
                encoded["arrival_day"] = arrival_day
                encoded["departure_day"] = departure_day
            stops.append(encoded)
        encoded_service: dict[str, object] = {
            "train_no": service.train_no,
            "service_date": service.service_date.isoformat(),
            "stops": stops,
        }
        if service.service_id:
            encoded_service["service_id"] = service.service_id
        encoded_services.append(encoded_service)
    result["services"] = encoded_services
    return result
