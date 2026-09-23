"""CLI for importing a local or fixed-source community GTFS snapshot."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Sequence

from .gtfs import (
    LICENSE_NOTICE,
    DownloadedArchive,
    GtfsDataError,
    download_latest,
    sha256_file,
    timetable_from_archive,
    validate_gtfs_zip,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="导入社区维护的中国铁路 GTFS 静态时刻表"
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path, help="本地 GTFS ZIP 文件")
    source.add_argument(
        "--latest",
        action="store_true",
        help="从固定的 GitHub 社区仓库下载最新 output_gtfs.zip",
    )
    parser.add_argument("--date", required=True, type=date.fromisoformat, help="服务日期")
    parser.add_argument("--output", required=True, type=Path, help="输出规范 JSON")
    parser.add_argument(
        "--cache",
        type=Path,
        default=Path(".cache/gtfs/output_gtfs.zip"),
        help="最新发布包缓存位置",
    )
    parser.add_argument("--timeout", type=float, default=45.0, help="下载超时（秒）")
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


def _local_archive(path: Path) -> DownloadedArchive:
    validate_gtfs_zip(path)
    return DownloadedArchive(
        path=path,
        requested_url=str(path),
        resolved_url=str(path.resolve()),
        release=None,
        sha256=sha256_file(path),
        downloaded_at=None,
        from_cache=False,
    )


def run(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout 必须大于 0")
    try:
        archive = (
            download_latest(args.cache, timeout=args.timeout)
            if args.latest
            else _local_archive(args.input)
        )
        document = timetable_from_archive(archive, args.date)
        _atomic_json_write(args.output, document)
    except (GtfsDataError, OSError, ValueError) as exc:
        parser.error(str(exc))

    metadata = document["metadata"]
    cache_note = "（下载失败，使用已校验缓存）" if archive.from_cache else ""
    print(
        f"已导入 {metadata['service_count']} 个车次到 {args.output}{cache_note}。\n"
        f"源文件 SHA-256：{archive.sha256}\n"
        f"许可提示：{LICENSE_NOTICE}"
    )
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
