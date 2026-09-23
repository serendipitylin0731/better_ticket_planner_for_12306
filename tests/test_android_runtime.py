import sys
import threading
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
ANDROID_PYTHON = ROOT / "android/app/src/main/python"
sys.path.insert(0, str(ANDROID_PYTHON))

from ticket_plan_mobile import runtime  # noqa: E402


class AndroidThemeTests(unittest.TestCase):
    def test_night_theme_uses_dark_parent_and_background(self) -> None:
        theme = ET.parse(
            ROOT / "android/app/src/main/res/values-night/styles.xml"
        ).getroot().find("style")
        self.assertIsNotNone(theme)
        self.assertEqual("android:style/Theme.Material.NoActionBar", theme.attrib["parent"])
        items = {item.attrib["name"]: item.text for item in theme.findall("item")}
        self.assertEqual("#111D2D", items["android:windowBackground"])
        self.assertEqual("false", items["android:windowLightStatusBar"])


class AndroidStaticRefreshTests(unittest.TestCase):
    def tearDown(self) -> None:
        thread = runtime._refresh_thread
        if thread is not None:
            thread.join(timeout=2)
        runtime._community_data = None
        runtime._refresh_thread = None
        runtime._refresh_result = None
        runtime._refresh_error = None

    def test_foreground_refresh_coalesces_concurrent_requests(self) -> None:
        started = threading.Event()
        release = threading.Event()

        class FakeService:
            def __init__(self) -> None:
                self.calls = 0

            def refresh_latest(self) -> dict[str, object]:
                self.calls += 1
                started.set()
                release.wait(timeout=2)
                return {"dataset": "community-gtfs-latest.json", "reused": False}

        service = FakeService()
        runtime._community_data = service

        first = runtime.refresh_static()
        self.assertTrue(started.wait(timeout=1))
        second = runtime.refresh_static()
        thread = runtime._refresh_thread
        refresh_joined = threading.Event()
        original_start = runtime._start_static_refresh_locked

        def observed_start() -> bool:
            result = original_start()
            refresh_joined.set()
            return result

        releaser = threading.Thread(
            target=lambda: (refresh_joined.wait(timeout=1), release.set())
        )
        releaser.start()
        with patch.object(runtime, "_start_static_refresh_locked", observed_start):
            immediate_result = runtime.refresh_static_now()
        self.assertIsNotNone(thread)
        thread.join(timeout=2)
        releaser.join(timeout=2)

        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(1, service.calls)
        self.assertEqual("community-gtfs-latest.json", immediate_result["dataset"])
        self.assertIsNone(runtime._refresh_thread)


if __name__ == "__main__":
    unittest.main()
