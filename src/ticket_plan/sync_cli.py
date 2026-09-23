"""CLI that materializes a bounded 12306 query as normalized JSON."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Sequence

from .providers import timetable_document
from .rail12306 import (
    CachedHttpClient,
    Rail12306Client,
    Rail12306Error,
    Rail12306Provider,
)


def _selectors(value: str) -> tuple[str, ...]:
    result = tuple(item.strip() for item in value.split(",") if item.strip())
    if not result:
        raise argparse.ArgumentTypeError("expected at least one station or city")
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从 12306 官方网页查询生成规范化时刻表（实验性）"
    )
    parser.add_argument("--date", type=date.fromisoformat, required=True, help="乘车日期")
    parser.add_argument(
        "--from", dest="origins", type=_selectors, required=True, help="出发城市/车站"
    )
    parser.add_argument(
        "--to", dest="destinations", type=_selectors, required=True, help="到达城市/车站"
    )
    parser.add_argument(
        "--via", type=_selectors, default=(), help="候选换乘城市/车站，逗号分隔"
    )
    parser.add_argument("--output", type=Path, required=True, help="输出 JSON 文件")
    parser.add_argument(
        "--cache-dir", type=Path, default=Path(".cache/12306"), help="响应缓存目录"
    )
    parser.add_argument("--max-pairs", type=int, default=24, help="站点对安全上限")
    parser.add_argument(
        "--request-interval", type=float, default=1.0, help="请求最小间隔（秒）"
    )
    parser.add_argument("--timeout", type=float, default=10.0, help="单次请求超时（秒）")
    parser.add_argument(
        "--no-stale-cache", action="store_true", help="网络失败时禁止使用过期缓存"
    )
    parser.add_argument(
        "--same-day-only", action="store_true", help="候选换乘站不查询次日车次"
    )
    return parser


def _atomic_json_write(path: Path, document: object) -> None:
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


def run(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        http = CachedHttpClient(
            args.cache_dir,
            min_interval=args.request_interval,
            timeout=args.timeout,
            allow_stale=not args.no_stale_cache,
        )
        provider = Rail12306Provider(
            Rail12306Client(http),
            travel_date=args.date,
            origins=args.origins,
            destinations=args.destinations,
            via_stations=args.via,
            max_pairs=args.max_pairs,
            include_next_day=not args.same_day_only,
        )
        services = provider.load()
        metadata = provider.metadata
        document = timetable_document(
            services,
            metadata={
                "source": "12306 experimental web adapter",
                "queried_for": args.date.isoformat(),
                "fetched_at": (
                    metadata.fetched_at.isoformat() if metadata.fetched_at else None
                ),
                "response_count": metadata.response_count,
                "cached_count": metadata.cached_count,
                "stale": metadata.stale,
                "origin_stations": list(provider.resolved_origins),
                "destination_stations": list(provider.resolved_destinations),
                "via_stations": list(provider.resolved_vias),
                "station_groups": {
                    name: list(stations)
                    for name, stations in provider.resolved_groups.items()
                },
                "notice": "查询结果仅供参考，准确信息以铁路车站公告为准。",
            },
        )
        _atomic_json_write(args.output, document)
    except (ValueError, OSError, Rail12306Error) as exc:
        parser.error(str(exc))

    cache_note = "，含过期缓存" if metadata.stale else ""
    print(
        f"已写入 {len(services)} 个车次到 {args.output}；"
        f"使用 {metadata.response_count} 个响应，其中 {metadata.cached_count} 个来自缓存"
        f"{cache_note}。"
    )
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
