"""Domain objects used by providers, planners, and presentation layers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Iterable


TRAIN_TYPES_BY_MODE = {
    "old": frozenset({"G", "D", "C", "Z", "T", "K"}),
    "new": frozenset({"X", "G", "T", "K", "D", "C", "S", "Z", "N", "V", "Y"}),
    "current": frozenset({"G", "D", "C", "Z", "N", "V", "Y"}),
}


@dataclass(frozen=True, slots=True)
class Stop:
    station: str
    arrival: datetime | None
    departure: datetime | None

    def __post_init__(self) -> None:
        if not self.station.strip():
            raise ValueError("station must not be empty")
        if self.arrival and self.departure and self.arrival > self.departure:
            raise ValueError(f"arrival is after departure at {self.station}")


@dataclass(frozen=True, slots=True)
class TrainService:
    train_no: str
    service_date: date
    stops: tuple[Stop, ...]
    service_id: str | None = None

    def __post_init__(self) -> None:
        if not self.train_no.strip():
            raise ValueError("train_no must not be empty")
        if self.service_id is not None and not self.service_id.strip():
            raise ValueError("service_id must not be empty")
        if len(self.stops) < 2:
            raise ValueError(f"{self.train_no} must have at least two stops")
        previous: datetime | None = None
        for index, stop in enumerate(self.stops):
            if index > 0 and stop.arrival is None:
                raise ValueError(
                    f"{self.train_no} stop {stop.station} is missing arrival"
                )
            if index < len(self.stops) - 1 and stop.departure is None:
                raise ValueError(
                    f"{self.train_no} stop {stop.station} is missing departure"
                )
            for event in (stop.arrival, stop.departure):
                if event is not None and previous is not None and event < previous:
                    raise ValueError(f"{self.train_no} stop times are not monotonic")
                if event is not None:
                    previous = event

    @property
    def service_key(self) -> tuple[date, str]:
        return self.service_date, self.service_id or self.train_no

    @property
    def train_type(self) -> str:
        for character in self.train_no.upper():
            if character.isalpha():
                return character
        return "OTHER"


@dataclass(frozen=True, slots=True)
class Query:
    travel_date: date
    origins: frozenset[str]
    destinations: frozenset[str]
    required_station_groups: tuple[frozenset[str], ...] = ()
    origin_station_groups: tuple[frozenset[str], ...] = ()
    destination_station_groups: tuple[frozenset[str], ...] = ()
    departure_start: datetime | None = None
    departure_end: datetime | None = None
    arrival_start: datetime | None = None
    arrival_end: datetime | None = None
    max_transfers: int = 0
    allowed_train_types: frozenset[str] | None = None
    train_type_mode: str = "current"
    min_transfer: timedelta = timedelta(minutes=15)
    max_transfer: timedelta = timedelta(minutes=60)
    max_journey_duration: timedelta = timedelta(hours=48)
    limit: int = 50

    def __post_init__(self) -> None:
        if self.train_type_mode not in TRAIN_TYPES_BY_MODE:
            raise ValueError("train_type_mode must be old, new or current")
        if not self.origins or not self.destinations:
            raise ValueError("origins and destinations must not be empty")
        if self.origins & self.destinations:
            raise ValueError("origins and destinations must not overlap")
        origin_groups = self.origin_station_groups or (self.origins,)
        destination_groups = self.destination_station_groups or (self.destinations,)
        route_groups = (*origin_groups, *self.required_station_groups, *destination_groups)
        if any(not group for group in route_groups):
            raise ValueError("required station groups must not be empty")
        if frozenset().union(*origin_groups) != self.origins:
            raise ValueError("origin station groups must exactly cover origins")
        if frozenset().union(*destination_groups) != self.destinations:
            raise ValueError("destination station groups must exactly cover destinations")
        for index, group in enumerate(route_groups):
            if any(group & following for following in route_groups[index + 1 :]):
                raise ValueError("station groups must not overlap")
        if not 0 <= self.max_transfers <= 3:
            raise ValueError("max_transfers must be between 0 and 3")
        if self.min_transfer < timedelta(0):
            raise ValueError("min_transfer must not be negative")
        if self.max_transfer < self.min_transfer:
            raise ValueError("max_transfer must not be shorter than min_transfer")
        if self.max_journey_duration <= timedelta(0):
            raise ValueError("max_journey_duration must be positive")
        if not 1 <= self.limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        if self.departure_start and self.departure_end:
            if self.departure_start >= self.departure_end:
                raise ValueError("departure window must be non-empty")
        if self.arrival_start and self.arrival_end:
            if self.arrival_start > self.arrival_end:
                raise ValueError("arrival window must be non-empty")

    @property
    def effective_departure_start(self) -> datetime:
        return self.departure_start or datetime.combine(
            self.travel_date, datetime.min.time()
        )

    @property
    def effective_departure_end(self) -> datetime:
        return self.departure_end or datetime.combine(
            self.travel_date + timedelta(days=1), datetime.min.time()
        )

    @property
    def effective_origin_station_groups(self) -> tuple[frozenset[str], ...]:
        return self.origin_station_groups or (self.origins,)

    @property
    def effective_destination_station_groups(self) -> tuple[frozenset[str], ...]:
        return self.destination_station_groups or (self.destinations,)

    def accepts_train(self, service: TrainService) -> bool:
        if not self.allowed_train_types:
            return True
        if service.train_type in self.allowed_train_types:
            return True
        standard_types = TRAIN_TYPES_BY_MODE[self.train_type_mode]
        return "OTHER" in self.allowed_train_types and service.train_type not in standard_types


@dataclass(frozen=True, slots=True)
class JourneyLeg:
    service_date: date
    train_no: str
    origin: str
    destination: str
    departure: datetime
    arrival: datetime
    service_id: str | None = None

    @property
    def duration(self) -> timedelta:
        return self.arrival - self.departure

    @property
    def service_key(self) -> tuple[date, str]:
        return self.service_date, self.service_id or self.train_no


def merge_train_numbers(*numbers: str) -> str:
    aliases = tuple(
        dict.fromkeys(
            alias.strip()
            for number in numbers
            for alias in number.split("/")
            if alias.strip()
        )
    )
    if not aliases:
        raise ValueError("train number aliases must not be empty")
    return "/".join(aliases)


@dataclass(frozen=True, order=True, slots=True)
class EndpointOption:
    time: datetime
    station: str


@dataclass(frozen=True, slots=True)
class Journey:
    legs: tuple[JourneyLeg, ...]
    origin_options: tuple[EndpointOption, ...] = field(default_factory=tuple)
    destination_options: tuple[EndpointOption, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.legs:
            raise ValueError("journey must contain at least one leg")
        for previous, following in zip(self.legs, self.legs[1:]):
            if previous.destination != following.origin:
                raise ValueError("journey legs must connect at the same station")
            if previous.arrival > following.departure:
                raise ValueError("journey legs must move forward in time")
        if not self.origin_options:
            object.__setattr__(
                self,
                "origin_options",
                (EndpointOption(self.legs[0].departure, self.legs[0].origin),),
            )
        if not self.destination_options:
            object.__setattr__(
                self,
                "destination_options",
                (
                    EndpointOption(
                        self.legs[-1].arrival, self.legs[-1].destination
                    ),
                ),
            )

    @property
    def departure(self) -> datetime:
        return self.legs[0].departure

    @property
    def arrival(self) -> datetime:
        return self.legs[-1].arrival

    @property
    def duration(self) -> timedelta:
        return self.arrival - self.departure

    @property
    def transfers(self) -> int:
        return len(self.legs) - 1

    @property
    def train_numbers(self) -> tuple[str, ...]:
        return tuple(leg.train_no for leg in self.legs)

    @property
    def transfer_stations(self) -> tuple[str, ...]:
        return tuple(leg.destination for leg in self.legs[:-1])

    @property
    def identity(self) -> tuple[tuple[tuple[date, str], ...], tuple[str, ...]]:
        return (
            tuple(leg.service_key for leg in self.legs),
            self.transfer_stations,
        )

    def rank_key(self) -> tuple[timedelta, int, datetime, datetime]:
        return self.duration, self.transfers, self.arrival, self.departure


def normalized_station_set(stations: Iterable[str]) -> frozenset[str]:
    """Trim a station collection and reject an effectively empty value."""

    result = frozenset(station.strip() for station in stations if station.strip())
    if not result:
        raise ValueError("station collection must not be empty")
    return result
