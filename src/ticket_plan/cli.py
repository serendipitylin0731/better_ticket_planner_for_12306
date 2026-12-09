"""Command-line interface for the deterministic planner."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Sequence

from .models import Journey, Query, normalized_station_set
from .planner import JourneyPlanner
from .providers import JsonTimetableProvider
from .rail12306 import Rail12306Error
from .webapp import LiveDataService


def _boundary(value: str | None, travel_date: date) -> datetime | None:
    if value is None:
        return None
    if value == "24:00":
        return datetime.combine(travel_date + timedelta(days=1), time.min)
    if "T" in value:
        try:
            return datetime.fromisoformat(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"invalid date-time {value!r}; expected YYYY-MM-DDTHH:MM"
            ) from exc
    try:
        clock = time.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid time {value!r}; expected HH:MM"
        ) from exc
    return datetime.combine(travel_date, clock)


def _minutes(value: str) -> timedelta:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a whole number of minutes") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("minutes must not be negative")
    return timedelta(minutes=number)


def _duration_text(value: timedelta) -> str:
    minutes = int(value.total_seconds() // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}小时{minutes:02d}分"


def _journey_dict(journey: Journey) -> dict[str, object]:
    return {
        "departure": journey.departure.isoformat(timespec="minutes"),
        "arrival": journey.arrival.isoformat(timespec="minutes"),
        "duration_minutes": int(journey.duration.total_seconds() // 60),
        "transfers": journey.transfers,
        "origin_options": [
            {"station": option.station, "departure": option.time.isoformat(timespec="minutes")}
            for option in journey.origin_options
        ],
        "destination_options": [
            {"station": option.station, "arrival": option.time.isoformat(timespec="minutes")}
            for option in journey.destination_options
        ],
        "legs": [
            {
                "train_no": leg.train_no,
                "service_date": leg.service_date.isoformat(),
                "origin": leg.origin,
                "destination": leg.destination,
                "departure": leg.departure.isoformat(timespec="minutes"),
                "arrival": leg.arrival.isoformat(timespec="minutes"),
            }
            for leg in journey.legs
        ],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="使用 12306 车次规划直达或换乘的铁路行程")
    parser.add_argument("--data", type=Path, help="使用 ticket-plan-sync 生成的 12306 快照")
    parser.add_argument("--data-dir", type=Path, default=Path("data"), help="12306 缓存与查询快照目录")
    parser.add_argument("--date", type=date.fromisoformat, required=True, help="出发日期")
    parser.add_argument("--from", dest="origins", required=True, help="逗号分隔的出发站")
    parser.add_argument("--to", dest="destinations", required=True, help="逗号分隔的到达站")
    parser.add_argument("--via", help="逗号分隔的候选换乘车站，最多 3 个")
    parser.add_argument("--max-transfers", type=int, default=0, help="最多换乘次数，0-3")
    parser.add_argument("--types", help="允许的车次首字母，如 G,D,C")
    parser.add_argument("--depart-after", help="HH:MM 或 YYYY-MM-DDTHH:MM")
    parser.add_argument("--depart-before", help="HH:MM、24:00 或完整日期时间")
    parser.add_argument("--arrive-after", help="HH:MM 或 YYYY-MM-DDTHH:MM")
    parser.add_argument("--arrive-before", help="HH:MM 或 YYYY-MM-DDTHH:MM")
    parser.add_argument("--min-transfer", type=_minutes, default=timedelta(minutes=15))
    parser.add_argument("--max-transfer", type=_minutes, default=timedelta(minutes=60))
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        allowed_types = (
            frozenset(
                item.strip().upper()
                for item in args.types.split(",")
                if item.strip()
            )
            if args.types
            else None
        )
        query = Query(
            travel_date=args.date,
            origins=normalized_station_set(args.origins.split(",")),
            destinations=normalized_station_set(args.destinations.split(",")),
            departure_start=_boundary(args.depart_after, args.date),
            departure_end=_boundary(args.depart_before, args.date),
            arrival_start=_boundary(args.arrive_after, args.date),
            arrival_end=_boundary(args.arrive_before, args.date),
            max_transfers=args.max_transfers,
            allowed_train_types=allowed_types,
            min_transfer=args.min_transfer,
            max_transfer=args.max_transfer,
            limit=args.limit,
        )
        snapshot = args.data
        if snapshot is None:
            synced = LiveDataService(args.data_dir).sync({
                "date": args.date.isoformat(),
                "origins": sorted(query.origins),
                "destinations": sorted(query.destinations),
                "max_transfers": query.max_transfers,
                "vias": args.via.split(",") if args.via else [],
            })
            snapshot = args.data_dir / str(synced["dataset"])
        else:
            document = json.loads(snapshot.read_text(encoding="utf-8"))
            metadata = document.get("metadata") if isinstance(document, dict) else None
            if not isinstance(metadata, dict) or metadata.get("source") != "12306 experimental web adapter":
                raise ValueError("--data 必须是 ticket-plan-sync 生成的 12306 快照")
        journeys = JourneyPlanner(JsonTimetableProvider(snapshot).load()).plan(query)
    except (ValueError, OSError, Rail12306Error, argparse.ArgumentTypeError) as exc:
        parser.error(str(exc))

    if args.json:
        print(
            json.dumps(
                [_journey_dict(journey) for journey in journeys],
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not journeys:
        print("没有找到满足条件的行程。")
        return 0
    print(f"找到 {len(journeys)} 条方案（选优后按出发时间显示）：")
    for index, journey in enumerate(journeys, start=1):
        route = " → ".join(
            [journey.legs[0].origin]
            + [leg.destination for leg in journey.legs]
        )
        trains = " / ".join(journey.train_numbers)
        print(
            f"{index:>2}. {journey.departure:%m-%d %H:%M} - "
            f"{journey.arrival:%m-%d %H:%M}  {trains}  "
            f"{_duration_text(journey.duration)}  换乘{journey.transfers}次"
        )
        print(f"    {route}")
        if len(journey.origin_options) > 1:
            origins = "、".join(
                f"{item.station}({item.time:%H:%M})"
                for item in journey.origin_options
            )
            print(f"    可选出发站：{origins}")
        if len(journey.destination_options) > 1:
            destinations = "、".join(
                f"{item.station}({item.time:%H:%M})"
                for item in journey.destination_options
            )
            print(f"    可选到达站：{destinations}")
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
