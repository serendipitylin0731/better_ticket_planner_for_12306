"""Time-aware direct and transfer journey search."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable, Sequence

from .models import EndpointOption, Journey, JourneyLeg, Query, TrainService


@dataclass(frozen=True, slots=True)
class _DepartureEvent:
    time: datetime
    service_index: int
    stop_index: int


@dataclass(frozen=True, slots=True)
class _Label:
    station: str
    arrival: datetime
    legs: tuple[JourneyLeg, ...]
    visited_stations: frozenset[str]
    used_services: frozenset[tuple[object, str]]


class JourneyPlanner:
    """Find feasible journeys in a finite timetable snapshot.

    The planner has no network or persistence concerns. Construct a fresh instance
    whenever the provider snapshot changes.
    """

    MAX_TRANSFER_HUBS = 256

    def __init__(self, services: Sequence[TrainService] | Iterable[TrainService]):
        self.services = tuple(services)
        self._services_by_key = {service.service_key: service for service in self.services}
        self._departures, self._departure_times = self._build_departure_index()
        self._transfer_hubs = self._build_transfer_hubs()

    def _build_transfer_hubs(self) -> frozenset[str]:
        """Select busy stations for bounded deep-transfer searches."""

        if len(self._departures) <= self.MAX_TRANSFER_HUBS:
            return frozenset(self._departures)
        ranked_counts = sorted(
            (len(events) for events in self._departures.values()), reverse=True
        )
        cutoff = ranked_counts[self.MAX_TRANSFER_HUBS - 1]
        return frozenset(
            station
            for station, events in self._departures.items()
            if len(events) >= cutoff
        )

    def _build_departure_index(
        self,
    ) -> tuple[
        dict[str, tuple[_DepartureEvent, ...]],
        dict[str, tuple[datetime, ...]],
    ]:
        mutable: dict[str, list[_DepartureEvent]] = {}
        for service_index, service in enumerate(self.services):
            for stop_index, stop in enumerate(service.stops[:-1]):
                if stop.departure is None:
                    continue
                mutable.setdefault(stop.station, []).append(
                    _DepartureEvent(stop.departure, service_index, stop_index)
                )
        events: dict[str, tuple[_DepartureEvent, ...]] = {}
        times: dict[str, tuple[datetime, ...]] = {}
        for station, station_events in mutable.items():
            station_events.sort(
                key=lambda event: (
                    event.time,
                    self.services[event.service_index].train_no,
                )
            )
            events[station] = tuple(station_events)
            times[station] = tuple(event.time for event in station_events)
        return events, times

    def plan(self, query: Query) -> list[Journey]:
        queue: deque[_Label] = deque()
        candidates: list[Journey] = []
        exact_candidates: set[tuple[object, ...]] = set()
        frontier: dict[tuple[object, ...], list[tuple[datetime, datetime]]] = {}
        transfer_hubs = self._transfer_hubs if query.max_transfers >= 2 else None
        phase_groups = (
            *query.effective_origin_station_groups,
            *query.required_station_groups,
            *query.effective_destination_station_groups,
        )
        if transfer_hubs is not None and (
            query.required_station_groups
            or query.origin_station_groups
            or query.destination_station_groups
        ):
            transfer_hubs = transfer_hubs | frozenset().union(
                *phase_groups
            )
        collapse_route_identity = (
            transfer_hubs is not None
            and not query.required_station_groups
            and not query.origin_station_groups
            and not query.destination_station_groups
        )

        origin_events = [
            event
            for origin in sorted(query.origins)
            for event in self._events_between(
                origin,
                query.effective_departure_start,
                query.effective_departure_end,
                include_end=False,
            )
        ]
        direct_service_keys = {
            service.service_key
            for event in origin_events
            if query.accepts_train(service := self.services[event.service_index])
            and self._service_completes_route(
                service, event.stop_index, (), event.time, query
            )
        }
        for event in origin_events:
            service = self.services[event.service_index]
            if not query.accepts_train(service):
                continue
            self._ride_and_collect(
                event=event,
                prior_legs=(),
                visited=frozenset({service.stops[event.stop_index].station}),
                query=query,
                queue=queue,
                candidates=candidates,
                exact_candidates=exact_candidates,
                frontier=frontier,
                transfer_hubs=transfer_hubs,
                collapse_route_identity=collapse_route_identity,
                direct_service_keys=direct_service_keys,
            )

        max_legs = query.max_transfers + 1
        while queue:
            label = queue.popleft()
            if transfer_hubs is not None:
                current_frontier = frontier.get(
                    self._frontier_key(label, collapse_route_identity), ()
                )
                label_value = (label.legs[0].departure, label.arrival)
                if label_value not in current_frontier:
                    continue
            if len(label.legs) >= max_legs:
                continue
            earliest = label.arrival + query.min_transfer
            latest = label.arrival + query.max_transfer
            for event in self._events_between(
                label.station, earliest, latest, include_end=True
            ):
                service = self.services[event.service_index]
                if service.service_key in label.used_services:
                    continue
                if service.service_key in direct_service_keys:
                    continue
                if not query.accepts_train(service):
                    continue
                self._ride_and_collect(
                    event=event,
                    prior_legs=label.legs,
                    visited=label.visited_stations,
                    query=query,
                    queue=queue,
                    candidates=candidates,
                    exact_candidates=exact_candidates,
                    frontier=frontier,
                    transfer_hubs=transfer_hubs,
                    collapse_route_identity=collapse_route_identity,
                    direct_service_keys=direct_service_keys,
                )

        merge_endpoints = (
            len(query.effective_origin_station_groups) == 1
            and len(query.effective_destination_station_groups) == 1
        )
        merged = self._merge_equivalent(candidates) if merge_endpoints else candidates
        ranked = sorted(merged, key=Journey.rank_key)
        selected = ranked[: query.limit]
        if query.max_transfers and query.limit > 1:
            direct = [journey for journey in ranked if journey.transfers == 0]
            transfer = [journey for journey in ranked if journey.transfers > 0]
            if direct and transfer:
                quota = max(1, query.limit // 2)
                selected = direct[:quota] + transfer[:quota]
                chosen = set(selected)
                for journey in ranked:
                    if len(selected) >= query.limit:
                        break
                    if journey not in chosen:
                        selected.append(journey)
                        chosen.add(journey)
        return sorted(
            selected,
            key=lambda journey: (
                journey.departure,
                journey.arrival,
                journey.transfers,
                journey.train_numbers,
            ),
        )

    def _events_between(
        self,
        station: str,
        start: datetime,
        end: datetime,
        *,
        include_end: bool,
    ) -> tuple[_DepartureEvent, ...]:
        station_times = self._departure_times.get(station, ())
        station_events = self._departures.get(station, ())
        left = bisect_left(station_times, start)
        right = (
            bisect_right(station_times, end)
            if include_end
            else bisect_left(station_times, end)
        )
        return station_events[left:right]

    def _ride_and_collect(
        self,
        *,
        event: _DepartureEvent,
        prior_legs: tuple[JourneyLeg, ...],
        visited: frozenset[str],
        query: Query,
        queue: deque[_Label],
        candidates: list[Journey],
        exact_candidates: set[tuple[object, ...]],
        frontier: dict[tuple[object, ...], list[tuple[datetime, datetime]]],
        transfer_hubs: frozenset[str] | None,
        collapse_route_identity: bool,
        direct_service_keys: set[tuple[date, str]],
    ) -> None:
        service = self.services[event.service_index]
        board = service.stops[event.stop_index]
        departure = board.departure
        if departure is None:  # Protected by the departure index invariant.
            return

        first_departure = prior_legs[0].departure if prior_legs else departure
        used_services = frozenset(
            {*(leg.service_key for leg in prior_legs), service.service_key}
        )
        service_completes_route = self._service_completes_route(
            service,
            event.stop_index,
            prior_legs,
            first_departure,
            query,
        )
        for alight in service.stops[event.stop_index + 1 :]:
            if alight.arrival is None or alight.station in visited:
                continue
            if alight.arrival - first_departure > query.max_journey_duration:
                break
            leg = JourneyLeg(
                service_date=service.service_date,
                train_no=service.train_no,
                origin=board.station,
                destination=alight.station,
                departure=departure,
                arrival=alight.arrival,
                service_id=service.service_id,
            )
            legs = prior_legs + (leg,)
            next_visited = visited | {alight.station}

            if alight.station in query.destinations:
                matches_route = self._matches_route_groups(legs, query)
                if self._arrival_allowed(alight.arrival, query):
                    exact_key = tuple(
                        (
                            item.service_key,
                            item.origin,
                            item.destination,
                            item.departure,
                            item.arrival,
                        )
                        for item in legs
                    )
                    if (
                        exact_key not in exact_candidates
                        and matches_route
                    ):
                        exact_candidates.add(exact_key)
                        candidates.append(Journey(legs))
                if matches_route:
                    continue

            if len(legs) >= query.max_transfers + 1:
                continue
            if service_completes_route or service.service_key in direct_service_keys:
                continue
            if transfer_hubs is not None and alight.station not in transfer_hubs:
                continue
            label = _Label(
                station=alight.station,
                arrival=alight.arrival,
                legs=legs,
                visited_stations=next_visited,
                used_services=used_services,
            )
            if self._accept_label(
                label,
                frontier,
                collapse_route_identity=collapse_route_identity,
            ):
                queue.append(label)

    def _service_completes_route(
        self,
        service: TrainService,
        board_index: int,
        prior_legs: tuple[JourneyLeg, ...],
        first_departure: datetime,
        query: Query,
    ) -> bool:
        board = service.stops[board_index]
        assert board.departure is not None
        for alight in service.stops[board_index + 1 :]:
            if alight.arrival is None:
                continue
            if alight.arrival - first_departure > query.max_journey_duration:
                break
            if alight.station not in query.destinations:
                continue
            if not self._arrival_allowed(alight.arrival, query):
                continue
            leg = JourneyLeg(
                service_date=service.service_date,
                train_no=service.train_no,
                origin=board.station,
                destination=alight.station,
                departure=board.departure,
                arrival=alight.arrival,
                service_id=service.service_id,
            )
            if self._matches_route_groups(prior_legs + (leg,), query):
                return True
        return False

    @staticmethod
    def _arrival_allowed(arrival: datetime, query: Query) -> bool:
        if query.arrival_start is not None and arrival < query.arrival_start:
            return False
        if query.arrival_end is not None and arrival > query.arrival_end:
            return False
        return True

    @staticmethod
    def _accept_label(
        label: _Label,
        frontier: dict[tuple[object, ...], list[tuple[datetime, datetime]]],
        *,
        collapse_route_identity: bool = False,
    ) -> bool:
        """Apply exact or hub-search Pareto pruning to a partial journey."""

        key = JourneyPlanner._frontier_key(label, collapse_route_identity)
        first_departure = label.legs[0].departure
        values = frontier.setdefault(key, [])
        if any(
            other_departure >= first_departure and other_arrival <= label.arrival
            for other_departure, other_arrival in values
        ):
            return False
        values[:] = [
            (other_departure, other_arrival)
            for other_departure, other_arrival in values
            if not (
                first_departure >= other_departure
                and label.arrival <= other_arrival
            )
        ]
        values.append((first_departure, label.arrival))
        return True

    @staticmethod
    def _frontier_key(
        label: _Label, collapse_route_identity: bool
    ) -> tuple[object, ...]:
        if collapse_route_identity:
            return label.station, len(label.legs)
        return (
            label.station,
            len(label.legs),
            label.legs[0].origin,
            tuple(leg.service_key for leg in label.legs),
            tuple(leg.destination for leg in label.legs[:-1]),
        )

    def _matches_route_groups(
        self,
        legs: tuple[JourneyLeg, ...],
        query: Query,
    ) -> bool:
        stations: list[str] = []
        for leg in legs:
            service = self._services_by_key.get(leg.service_key)
            if service is None:
                return False
            board_index = next(
                (
                    index
                    for index, stop in enumerate(service.stops[:-1])
                    if stop.station == leg.origin and stop.departure == leg.departure
                ),
                None,
            )
            if board_index is None:
                return False
            if not stations or stations[-1] != leg.origin:
                stations.append(leg.origin)
            for stop in service.stops[board_index + 1 :]:
                if stop.arrival is None or stop.arrival > leg.arrival:
                    break
                stations.append(stop.station)
                if stop.station == leg.destination and stop.arrival == leg.arrival:
                    break

        cursor = self._match_unordered_groups(
            stations, query.effective_origin_station_groups, 0
        )
        if cursor is None:
            return False
        for group in query.required_station_groups:
            cursor = next(
                (
                    index
                    for index in range(cursor + 1, len(stations))
                    if stations[index] in group
                ),
                None,
            )
            if cursor is None:
                return False
        return self._match_unordered_groups(
            stations, query.effective_destination_station_groups, cursor + 1
        ) is not None

    @staticmethod
    def _match_unordered_groups(
        stations: Sequence[str],
        groups: tuple[frozenset[str], ...],
        start: int,
    ) -> int | None:
        remaining = set(range(len(groups)))
        for index in range(start, len(stations)):
            station = stations[index]
            remaining.difference_update(
                group_index
                for group_index in tuple(remaining)
                if station in groups[group_index]
            )
            if not remaining:
                return index
        return None

    @staticmethod
    def _merge_equivalent(candidates: Iterable[Journey]) -> list[Journey]:
        groups: dict[
            tuple[tuple[tuple[object, str], ...], tuple[str, ...]], list[Journey]
        ] = {}
        for journey in candidates:
            groups.setdefault(journey.identity, []).append(journey)

        result: list[Journey] = []
        for variants in groups.values():
            representative = min(variants, key=Journey.rank_key)
            origin_options = tuple(
                sorted(
                    {
                        EndpointOption(item.departure, item.legs[0].origin)
                        for item in variants
                    }
                )
            )
            destination_options = tuple(
                sorted(
                    {
                        EndpointOption(item.arrival, item.legs[-1].destination)
                        for item in variants
                    }
                )
            )
            result.append(
                Journey(
                    representative.legs,
                    origin_options=origin_options,
                    destination_options=destination_options,
                )
            )
        return result
