"""Start the existing Web UI inside an Android application process."""

from __future__ import annotations

import shutil
import threading
from datetime import date
from importlib import resources
from pathlib import Path

from ticket_plan.gtfs import (
    DownloadedArchive,
    LATEST_ASSET_URL,
    sha256_file,
    timetable_from_archive,
    validate_gtfs_zip,
)
from ticket_plan.webapp import CommunityDataService, create_server


_lock = threading.Lock()
_server = None
_server_thread: threading.Thread | None = None
_community_data: CommunityDataService | None = None
_refresh_thread: threading.Thread | None = None
_refresh_result: dict[str, object] | None = None
_refresh_error: Exception | None = None
_url: str | None = None


def _install_bootstrap_data(data_dir: Path, service: CommunityDataService) -> None:
    destination = data_dir / CommunityDataService.FILENAME
    if destination.is_file():
        return

    cache = data_dir / ".cache" / "gtfs" / "output_gtfs.zip"
    try:
        validate_gtfs_zip(cache)
    except Exception:
        cache.parent.mkdir(parents=True, exist_ok=True)
        bundled = resources.files("ticket_plan_mobile.bootstrap").joinpath(
            "output_gtfs.zip"
        )
        with bundled.open("rb") as source, cache.open("wb") as target:
            shutil.copyfileobj(source, target)
        validate_gtfs_zip(cache)

    digest = sha256_file(cache)
    archive = DownloadedArchive(
        path=cache,
        requested_url=LATEST_ASSET_URL,
        resolved_url=LATEST_ASSET_URL,
        release=None,
        sha256=digest,
        downloaded_at=None,
        from_cache=True,
    )
    document = timetable_from_archive(archive, date.today())
    service._atomic_document(destination, document)
    service._atomic_text(service._state_path, f"{digest}\n")
    service._source_hash = digest


def _refresh_static_worker(service: CommunityDataService) -> None:
    global _refresh_thread, _refresh_result, _refresh_error
    result = None
    error = None
    try:
        result = service.refresh_latest()
    except Exception as exc:
        error = exc
    finally:
        with _lock:
            if _refresh_thread is threading.current_thread():
                _refresh_result = result
                _refresh_error = error
                _refresh_thread = None


def _start_static_refresh_locked() -> bool:
    global _refresh_thread, _refresh_result, _refresh_error
    if _community_data is None:
        return False
    if _refresh_thread is not None and _refresh_thread.is_alive():
        return False
    _refresh_result = None
    _refresh_error = None
    _refresh_thread = threading.Thread(
        target=_refresh_static_worker,
        args=(_community_data,),
        name="ticket-plan-static-refresh",
        daemon=True,
    )
    _refresh_thread.start()
    return True


def refresh_static() -> bool:
    """Request one best-effort update when the app enters the foreground."""

    with _lock:
        return _start_static_refresh_locked()


def refresh_static_now() -> dict[str, object]:
    """Wait for the active refresh or start one for the in-app button."""

    with _lock:
        if _community_data is None:
            raise RuntimeError("静态数据服务尚未启动")
        _start_static_refresh_locked()
        thread = _refresh_thread
    if thread is not None:
        thread.join()
    with _lock:
        if _refresh_error is not None:
            raise RuntimeError(str(_refresh_error)) from _refresh_error
        if _refresh_result is None:
            raise RuntimeError("静态数据更新未返回结果")
        return dict(_refresh_result)


def start(files_dir: str) -> str:
    """Start once per Android process and return the loopback Web UI URL."""

    global _server, _server_thread, _community_data, _url
    with _lock:
        if _url is not None:
            _start_static_refresh_locked()
            return _url

        data_dir = Path(files_dir).resolve() / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        community_data = CommunityDataService(data_dir)
        _install_bootstrap_data(data_dir, community_data)
        _community_data = community_data

        _server = create_server(
            data_dir,
            host="127.0.0.1",
            port=0,
            static_refresh=refresh_static_now,
        )
        host, port = _server.server_address[:2]
        _server_thread = threading.Thread(
            target=_server.serve_forever,
            name="ticket-plan-http",
            daemon=True,
        )
        _server_thread.start()
        _start_static_refresh_locked()
        _url = f"http://{host}:{port}/"
        return _url
