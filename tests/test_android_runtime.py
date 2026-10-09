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


class AndroidBackgroundPlanningTests(unittest.TestCase):
    def test_manifest_declares_notification_foreground_service(self) -> None:
        manifest = ET.parse(
            ROOT / "android/app/src/main/AndroidManifest.xml"
        ).getroot()
        android = "{http://schemas.android.com/apk/res/android}"
        permissions = {
            item.attrib[f"{android}name"]
            for item in manifest.findall("uses-permission")
        }
        self.assertIn("android.permission.POST_NOTIFICATIONS", permissions)
        self.assertIn("android.permission.FOREGROUND_SERVICE", permissions)
        self.assertIn("android.permission.FOREGROUND_SERVICE_DATA_SYNC", permissions)
        service = manifest.find("application/service")
        self.assertIsNotNone(service)
        self.assertEqual(".PlanningForegroundService", service.attrib[f"{android}name"])
        self.assertEqual("dataSync", service.attrib[f"{android}foregroundServiceType"])

    def test_android_bridge_and_completion_notification_are_wired(self) -> None:
        java_root = ROOT / "android/app/src/main/java/com/ticketplan/rail"
        activity = (java_root / "MainActivity.java").read_text(encoding="utf-8")
        foreground = (java_root / "PlanningForegroundService.java").read_text(
            encoding="utf-8"
        )
        self.assertIn('addJavascriptInterface(new PlanningBridge()', activity)
        self.assertIn("beginBackgroundSearch", activity)
        self.assertIn("completeBackgroundSearch", activity)
        self.assertIn("failBackgroundSearch", activity)
        self.assertIn("protected void onResume()", activity)
        self.assertIn("protected void onStop()", activity)
        self.assertIn("if (appVisible)", activity)
        self.assertIn("if (backgroundPlanningActive)", activity)
        self.assertIn("remainingEstimatedSeconds()", activity)
        self.assertIn("PlanningForegroundService.cancel(this);", activity)
        self.assertIn("manager.cancel(ACTIVE_NOTIFICATION_ID);", foreground)
        self.assertIn("startForeground(ACTIVE_NOTIFICATION_ID", foreground)
        self.assertIn('title = "铁路行程规划完成"', foreground)
        self.assertIn('title = "铁路行程规划失败"', foreground)
        self.assertIn("manager.notify(ACTIVE_NOTIFICATION_ID", foreground)
        self.assertIn("STOP_FOREGROUND_DETACH", foreground)
        self.assertIn("NotificationManager.IMPORTANCE_HIGH", foreground)
        self.assertIn('new SimpleDateFormat("HH:mm", Locale.CHINA)', foreground)
        self.assertIn('"预计 " + estimatedCompletionTime(estimatedSeconds) + " 完成"', foreground)
        self.assertIn("planningStartedAtMillis + estimatedSeconds * 1000L", foreground)
        self.assertNotIn("预计约 ", foreground)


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
