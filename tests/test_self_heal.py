#!/usr/bin/env python3
"""Offline regression tests for guardian gateway reconnect window aggregation."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ops import self_heal  # noqa: E402

BASE = time.mktime(time.strptime("2026-12-27 21:00:00", "%Y-%m-%d %H:%M:%S"))


def _line(ts, level, message):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    return f"{stamp} {level} {message}\n"


def _disconnect(ts):
    return _line(ts, "WARNING", "gateway disconnected; immediate reconnect")


def _close_4009(ts):
    return _line(ts, "WARNING", "WebSocket closed, close code 4009 session timeout")


def _connected(ts):
    return _line(ts, "INFO", "gateway connected")


class GatewayWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        (self.project / "logs").mkdir()
        self.log = self.project / "logs" / "daemon.log"
        self.log.write_text(_line(BASE - 3600, "INFO", "startup"), encoding="utf-8")
        self.state = {}
        self.heal = self_heal
        # First sight baselines existing history without counting it.
        self.heal._scan_logs(self.project, self.state, BASE)
        self.heal._update_gateway_window(self.state, BASE)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, text, now):
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(text)
        counts, _ = self.heal._scan_logs(self.project, self.state, now)
        return counts

    def update(self, now):
        return self.heal._update_gateway_window(self.state, now)

    def test_baseline_history_is_not_counted(self):
        # The baseline line above predates the scan; no events were recorded.
        metrics, alert = self.update(BASE)
        self.assertEqual(metrics["reconnects"], 0)
        self.assertFalse(alert)
        self.assertFalse(metrics["alerted"])

    def test_single_fast_reconnect_does_not_alert_and_keeps_state_redacted(self):
        self.scan(_disconnect(BASE + 10) + _close_4009(BASE + 10)
                  + _connected(BASE + 11), BASE + 60)
        metrics, alert = self.update(BASE + 60)
        self.assertEqual(metrics["reconnects"], 1)
        self.assertEqual(metrics["slow_recoveries"], 0)
        self.assertEqual(metrics["max_recovery_s"], 1.0)
        self.assertFalse(metrics["alerted"])
        self.assertFalse(alert)
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("gateway disconnected", dumped)
        self.assertNotIn("close code", dumped)
        events = self.state["gateway_window"]["events"]
        self.assertEqual(set(events[0]), {"at", "recovery_s"})

    def test_repeated_reconnects_alert_once_within_window(self):
        for index in range(3):
            start = BASE + 100 + index * 120
            self.scan(_disconnect(start) + _connected(start + 1), start + 60)
            metrics, alert = self.update(start + 60)
            if index < 2:
                self.assertFalse(alert)
                self.assertFalse(metrics["alerted"])
            else:
                self.assertTrue(alert)
                self.assertTrue(metrics["alerted"])
                self.assertEqual(metrics["reconnects"], 3)
        # No new event: the same active window must not re-emit the alert.
        metrics, alert = self.update(BASE + 500)
        self.assertFalse(alert)
        self.assertTrue(metrics["alerted"])
        self.assertEqual(metrics["reconnects"], 3)

    def test_slow_recovery_alerts(self):
        self.scan(_disconnect(BASE + 10) + _connected(BASE + 45), BASE + 60)
        metrics, alert = self.update(BASE + 60)
        self.assertTrue(alert)
        self.assertEqual(metrics["slow_recoveries"], 1)
        self.assertEqual(metrics["max_recovery_s"], 35.0)
        self.assertTrue(metrics["alerted"])

    def test_unresolved_disconnect_times_out_as_slow(self):
        self.scan(_disconnect(BASE + 10), BASE + 15)
        metrics, alert = self.update(BASE + 15)
        self.assertFalse(alert)
        self.assertTrue(metrics["pending"])
        metrics, alert = self.update(BASE + 40)
        self.assertTrue(alert)
        self.assertEqual(metrics["slow_recoveries"], 1)
        self.assertEqual(metrics["reconnects"], 1)
        self.assertFalse(metrics["pending"])
        self.assertIsNone(self.state["gateway_window"]["events"][0]["recovery_s"])

    def test_old_events_pruned_and_alert_reset(self):
        for index in range(3):
            start = BASE + 100 + index * 10
            self.scan(_disconnect(start) + _connected(start + 1), start + 60)
            self.update(start + 60)
        metrics, alert = self.update(BASE + 60)
        self.assertTrue(metrics["alerted"])
        self.assertFalse(alert)
        later = BASE + 60 + self.heal.GATEWAY_WINDOW_SECONDS + 120
        metrics, alert = self.update(later)
        self.assertEqual(metrics["reconnects"], 0)
        self.assertFalse(metrics["alerted"])
        self.assertFalse(alert)


if __name__ == "__main__":
    unittest.main()
