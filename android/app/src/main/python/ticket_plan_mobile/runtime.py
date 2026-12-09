"""Start the Web UI inside an Android application process."""

from __future__ import annotations

import threading
from pathlib import Path

from ticket_plan.webapp import create_server


_lock = threading.Lock()
_url: str | None = None


def start(files_dir: str) -> str:
    """Start once per Android process and return the loopback Web UI URL."""

    global _url
    with _lock:
        if _url is None:
            data_dir = Path(files_dir).resolve() / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            server = create_server(data_dir, host="127.0.0.1", port=0)
            host, port = server.server_address[:2]
            threading.Thread(
                target=server.serve_forever,
                name="ticket-plan-http",
                daemon=True,
            ).start()
            _url = f"http://{host}:{port}/"
        return _url
