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

from ops import autonomy_check, self_heal  # noqa: E402

BASE = time.mktime(time.strptime("2026-12-27 21:00:00", "%Y-%m-%d %H:%M:%S"))
SOURCES = ("moegirl", "wikipedia", "cnbing", "baidu", "sogou", "duckduckgo")


def _line(ts, level, message):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    return f"{stamp} {level} {message}\n"


def _disconnect(ts):
    return _line(ts, "WARNING", "gateway disconnected; immediate reconnect")


def _close_4009(ts):
    return _line(ts, "WARNING", "WebSocket closed, close code 4009 session timeout")


def _connected(ts):
    return _line(ts, "INFO", "gateway connected")


def _counts(**overrides):
    counts = {name: 3 for name in SOURCES}
    counts.update(overrides)
    return counts


def _search_info(ts, counts, returned=3, suffix=""):
    return _line(ts, "INFO",
                 f"web_search sources={counts} returned={returned}{suffix}")


def _search_failed(ts, counts, reasons):
    return _line(ts, "WARNING",
                 f"web_search failed sources={counts} reasons={reasons}")


class GatewayWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        (self.project / "logs").mkdir()
        self.log = self.project / "logs" / "daemon.log"
        self.log.write_text(
            _line(BASE - 3600, "INFO", "startup")
            + _search_info(BASE - 1800, _counts(moegirl="error"), 3),
            encoding="utf-8",
        )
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


class SearchWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        (self.project / "logs").mkdir()
        self.log = self.project / "logs" / "daemon.log"
        self.log.write_text(
            _line(BASE - 3600, "INFO", "startup")
            + _search_info(BASE - 1800, _counts(moegirl="error"), 3),
            encoding="utf-8",
        )
        self.state = {}
        self.heal = self_heal
        # First sight baselines existing history without counting it.
        self.heal._scan_logs(self.project, self.state, BASE)
        self.heal._update_search_window(self.state, BASE)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, text, now):
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(text)
        self.heal._scan_logs(self.project, self.state, now)
        return self.heal._update_search_window(self.state, now)

    def test_baseline_history_is_not_counted_for_search(self):
        metrics, notices = self.heal._update_search_window(self.state, BASE)
        self.assertEqual(metrics["calls"], 0)
        self.assertEqual(metrics["failed_sources"], [])
        self.assertEqual(metrics["full_failures"], 0)
        self.assertFalse(metrics["alerted"])
        self.assertEqual(notices, [])
        self.assertEqual(self.state["search_window"]["events"], [])

    def test_single_source_streak_alerts_once_and_recovers(self):
        for index in range(4):
            ts = BASE + 10 + index * 10
            metrics, notices = self.scan(
                _search_info(ts, _counts(moegirl="error"), 3,
                             " query=SECRET_QUERY_XYZ"),
                ts + 1,
            )
            if index < 2:
                self.assertEqual(notices, [])
                self.assertEqual(metrics["failed_sources"], [])
                self.assertFalse(metrics["alerted"])
            elif index == 2:
                self.assertEqual(
                    [(n["type"], n["source"]) for n in notices],
                    [("source_degraded", "moegirl")],
                )
                self.assertEqual(metrics["failed_sources"], ["moegirl"])
                self.assertEqual(metrics["sources"]["moegirl"]["consecutive_failures"], 3)
                self.assertEqual(metrics["sources"]["moegirl"]["last_error"], "other")
                self.assertEqual(metrics["alerted_sources"], ["moegirl"])
                self.assertTrue(metrics["alerted"])
            else:
                # Continued source failures in the same active window do not re-alert.
                self.assertEqual(notices, [])
                self.assertTrue(metrics["alerted"])
                self.assertEqual(metrics["sources"]["moegirl"]["consecutive_failures"], 4)
        recovery_ts = BASE + 100
        metrics, notices = self.scan(
            _search_info(recovery_ts, _counts(), 18), recovery_ts + 1)
        self.assertEqual(
            [(n["type"], n["source"]) for n in notices],
            [("source_recovered", "moegirl")],
        )
        self.assertEqual(metrics["failed_sources"], [])
        self.assertEqual(metrics["sources"]["moegirl"]["consecutive_failures"], 0)
        self.assertIsNone(metrics["sources"]["moegirl"]["last_error"])
        self.assertEqual(metrics["alerted_sources"], [])
        self.assertFalse(metrics["alerted"])
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("SECRET_QUERY_XYZ", dumped)
        self.assertNotIn("moegirl=", dumped)
        for event in self.state["search_window"]["events"]:
            self.assertEqual(set(event), {"at", "sources"})
            self.assertTrue(set(event["sources"]) <= set(SOURCES))

    def test_failed_warning_merges_codes_and_normalizes_unknown_error(self):
        ts = BASE + 10
        counts = {name: "error" for name in SOURCES}
        reasons = {name: "timeout" for name in SOURCES}
        reasons["moegirl"] = "http_503"
        reasons["wikipedia"] = "secret_exception_detail"
        text = (
            _search_info(ts, counts, 0, " query=SECRET_QUERY_XYZ")
            + _search_failed(ts, counts, reasons)
        )
        metrics, notices = self.scan(text, ts + 30)
        self.assertEqual(metrics["calls"], 1)
        self.assertEqual(metrics["full_failures"], 1)
        self.assertTrue(metrics["full_failure_active"])
        self.assertEqual(
            [n["type"] for n in notices], ["all_sources_failed"])
        events = self.state["search_window"]["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["at"], float(ts))
        self.assertEqual(events[0]["sources"]["moegirl"], "http_503")
        self.assertEqual(events[0]["sources"]["wikipedia"], "other")
        self.assertEqual(events[0]["sources"]["cnbing"], "timeout")
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("secret_exception_detail", dumped)
        self.assertNotIn("SECRET_QUERY_XYZ", dumped)
        for event in events:
            self.assertEqual(set(event), {"at", "sources"})
            for code in event["sources"].values():
                self.assertNotIn(code, {"error", "http_999", "secret_exception_detail"})

    def test_all_sources_failure_alerts_once_and_recovery_resets(self):
        counts = {name: "error" for name in SOURCES}
        reasons = {name: "timeout" for name in SOURCES}
        for index in range(2):
            ts = BASE + 10 + index * 10
            metrics, notices = self.scan(
                _search_info(ts, counts, 0) + _search_failed(ts, counts, reasons),
                ts + 1,
            )
            self.assertTrue(metrics["full_failure_active"])
            self.assertTrue(metrics["full_alerted"])
            self.assertEqual(metrics["full_failures"], index + 1)
            if index == 0:
                self.assertEqual(
                    [n["type"] for n in notices], ["all_sources_failed"])
            else:
                self.assertEqual(notices, [])
        recovery_ts = BASE + 60
        metrics, notices = self.scan(
            _search_info(recovery_ts, _counts(), 18), recovery_ts + 1)
        self.assertEqual(
            [n["type"] for n in notices], ["search_recovered"])
        self.assertFalse(metrics["full_failure_active"])
        self.assertFalse(metrics["full_alerted"])
        self.assertEqual(metrics["full_failures"], 2)
        metrics, notices = self.scan("", recovery_ts + 2)
        self.assertEqual(notices, [])
        self.assertFalse(metrics["full_failure_active"])
        # A new full failure after recovery alerts again.
        repeat_ts = BASE + 80
        metrics, notices = self.scan(
            _search_info(repeat_ts, counts, 0)
            + _search_failed(repeat_ts, counts, reasons),
            repeat_ts + 1,
        )
        self.assertEqual(
            [n["type"] for n in notices if n["type"] == "all_sources_failed"],
            ["all_sources_failed"],
        )
        self.assertTrue(metrics["full_alerted"])
        self.assertEqual(metrics["full_failures"], 3)

    def test_window_expiry_prunes_and_resets_alerts(self):
        counts = {name: "error" for name in SOURCES}
        reasons = {name: "timeout" for name in SOURCES}
        last_ts = BASE + 10
        for index in range(3):
            ts = BASE + 10 + index * 10
            last_ts = ts
            metrics, notices = self.scan(
                _search_info(ts, counts, 0) + _search_failed(ts, counts, reasons),
                ts + 1,
            )
        self.assertEqual(metrics["calls"], 3)
        self.assertTrue(metrics["alerted"])
        self.assertEqual(sorted(metrics["failed_sources"]), sorted(SOURCES))
        later = last_ts + self.heal.SEARCH_WINDOW_SECONDS + 60
        metrics, notices = self.scan("", later)
        self.assertEqual(metrics["calls"], 0)
        self.assertEqual(metrics["failed_sources"], [])
        self.assertEqual(metrics["full_failures"], 0)
        self.assertFalse(metrics["full_failure_active"])
        self.assertFalse(metrics["full_alerted"])
        self.assertFalse(metrics["alerted"])
        for name in SOURCES:
            self.assertEqual(metrics["sources"][name]["consecutive_failures"], 0)
            self.assertEqual(metrics["sources"][name]["ok"], 0)
            self.assertEqual(metrics["sources"][name]["failed"], 0)
        types = [notice["type"] for notice in notices]
        self.assertEqual(types.count("source_recovered"), len(SOURCES))
        self.assertIn("search_recovered", types)
        self.assertEqual(self.state["search_window"]["events"], [])
        self.assertEqual(self.state["search_window"]["alerted_sources"], [])
        metrics, notices = self.scan("", later + 60)
        self.assertEqual(notices, [])

    def test_health_summary_exposes_search_window(self):
        payload = {
            "status": "healthy",
            "at": BASE,
            "observed": {
                "bridge": {}, "openchamber": {},
                "logs": {
                    "files": {}, "journal": {},
                    "web_search": {
                        "calls": 4,
                        "failed_sources": ["moegirl"],
                        "full_failures": 1,
                        "alerted": True,
                    },
                    "plugins": {
                        "events": 3,
                        "categories": {
                            "manifest_invalid": 3,
                            "incompatible": 0,
                            "import_failed": 0,
                            "register_failed": 0,
                            "other": 0,
                        },
                        "failed_plugins": ["vision"],
                        "alerted": True,
                    },
                    "vision": {
                        "events": 4,
                        "categories": {
                            "http_4xx": 0,
                            "http_5xx": 0,
                            "timeout": 4,
                            "invalid_json": 0,
                            "bad_structure": 0,
                            "empty_result": 0,
                            "low_quality": 0,
                            "connection": 0,
                            "other": 0,
                        },
                        "alerted": True,
                    },
                },
            },
        }
        fields = json.loads(autonomy_check.health_summary(payload))
        self.assertEqual(fields["搜索源窗口"], {
            "calls": 4,
            "failed_sources": ["moegirl"],
            "full_failures": 1,
            "alerted": True,
        })
        self.assertEqual(fields["插件失败窗口"], {
            "events": 3,
            "categories": {
                "manifest_invalid": 3,
                "incompatible": 0,
                "import_failed": 0,
                "register_failed": 0,
                "other": 0,
            },
            "failed_plugins": ["vision"],
            "alerted": True,
        })
        self.assertEqual(fields["视觉接口窗口"], {
            "events": 4,
            "categories": {
                "http_4xx": 0,
                "http_5xx": 0,
                "timeout": 4,
                "invalid_json": 0,
                "bad_structure": 0,
                "empty_result": 0,
                "low_quality": 0,
                "connection": 0,
                "other": 0,
            },
            "alerted": True,
        })


class PluginWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        (self.project / "logs").mkdir()
        self.log = self.project / "logs" / "daemon.log"
        self.log.write_text(
            _line(BASE - 3600, "INFO", "startup")
            + _plugin_event(BASE - 1800, "load", "import_failed", "vision"),
            encoding="utf-8",
        )
        self.state = {}
        self.heal = self_heal
        # First sight baselines existing history without counting it.
        self.heal._scan_logs(self.project, self.state, BASE)
        self.heal._update_plugin_window(self.state, BASE)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, text, now):
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(text)
        self.heal._scan_logs(self.project, self.state, now)
        return self.heal._update_plugin_window(self.state, now)

    def test_baseline_history_is_not_counted_for_plugins(self):
        metrics, notices = self.heal._update_plugin_window(self.state, BASE)
        self.assertEqual(metrics["events"], 0)
        self.assertEqual(metrics["failed_plugins"], [])
        self.assertFalse(metrics["alerted"])
        self.assertEqual(notices, [])
        self.assertEqual(self.state["plugin_window"]["events"], [])

    def test_repeated_category_failure_alerts_once_and_keeps_state_redacted(self):
        for index in range(4):
            ts = BASE + 10 + index * 10
            metrics, notices = self.scan(
                _plugin_event(ts, "discover", "manifest_invalid", "vision")
                + _line(ts, "WARNING", "raw /srv/secret/path SECRET_EXC_BODY"),
                ts + 1,
            )
            if index < 2:
                self.assertEqual(notices, [])
                self.assertEqual(metrics["categories"]["manifest_invalid"], index + 1)
                self.assertFalse(metrics["alerted"])
            elif index == 2:
                self.assertEqual(
                    [(n["type"], n["category"], n["count"]) for n in notices],
                    [("plugin_failure", "manifest_invalid", 3)],
                )
                self.assertTrue(metrics["alerted"])
                self.assertEqual(metrics["failed_plugins"], ["vision"])
            else:
                self.assertEqual(notices, [])
                self.assertTrue(metrics["alerted"])
                self.assertEqual(metrics["categories"]["manifest_invalid"], 4)
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("SECRET_EXC_BODY", dumped)
        self.assertNotIn("/srv/secret/path", dumped)
        self.assertNotIn("plugin_event", dumped)
        for event in self.state["plugin_window"]["events"]:
            self.assertEqual(set(event), {"at", "category", "plugin"})

    def test_categories_and_ordinal_plugin_keys_are_normalized(self):
        ts = BASE + 10
        metrics, notices = self.scan(
            _plugin_event(ts, "load", "import_failed", "-", index=7)
            + _plugin_event(ts + 1, "load", "secret_detail", "vision", index=2)
            + _line(ts + 2, "WARNING",
                    "plugin_event stage=load category=import_failed "
                    "plugin=../SECRET_PATH index=3"),
            ts + 30,
        )
        self.assertEqual(metrics["events"], 2)
        self.assertEqual(metrics["categories"]["import_failed"], 1)
        self.assertEqual(metrics["categories"]["other"], 1)
        self.assertEqual(metrics["categories"]["manifest_invalid"], 0)
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("SECRET_PATH", dumped)
        self.assertNotIn("secret_detail", dumped)
        plugins = {event["plugin"] for event in self.state["plugin_window"]["events"]}
        self.assertEqual(plugins, {"idx-7", "vision"})

    def test_window_expiry_recovers_once_and_resets_counts(self):
        for index in range(3):
            ts = BASE + 10 + index * 10
            self.scan(
                _plugin_event(ts, "load", "register_failed", "vision"),
                ts + 1,
            )
        metrics, notices = self.scan("", BASE + 60)
        self.assertTrue(metrics["alerted"])
        self.assertEqual(notices, [])
        later = BASE + 60 + self.heal.PLUGIN_WINDOW_SECONDS + 120
        metrics, notices = self.scan("", later)
        self.assertEqual(metrics["events"], 0)
        self.assertTrue(all(count == 0 for count in metrics["categories"].values()))
        self.assertEqual(metrics["failed_plugins"], [])
        self.assertFalse(metrics["alerted"])
        self.assertEqual(notices, [
            {"type": "plugin_recovered", "category": "register_failed"}])
        self.assertEqual(self.state["plugin_window"]["events"], [])
        self.assertEqual(self.state["plugin_window"]["alerted_categories"], [])
        metrics, notices = self.scan("", later + 60)
        self.assertEqual(notices, [])


class VisionWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        (self.project / "logs").mkdir()
        self.log = self.project / "logs" / "daemon.log"
        self.log.write_text(
            _line(BASE - 3600, "INFO", "startup")
            + _vision_event(BASE - 1800, "call", "timeout"),
            encoding="utf-8",
        )
        self.state = {}
        self.heal = self_heal
        # First sight baselines existing history without counting it.
        self.heal._scan_logs(self.project, self.state, BASE)
        self.heal._update_vision_window(self.state, BASE)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, text, now):
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(text)
        self.heal._scan_logs(self.project, self.state, now)
        return self.heal._update_vision_window(self.state, now)

    def test_baseline_history_is_not_counted_for_vision(self):
        metrics, notices = self.heal._update_vision_window(self.state, BASE)
        self.assertEqual(metrics["events"], 0)
        self.assertTrue(all(count == 0 for count in metrics["categories"].values()))
        self.assertFalse(metrics["alerted"])
        self.assertEqual(notices, [])
        self.assertEqual(self.state["vision_window"]["events"], [])

    def test_repeated_category_failure_alerts_once_and_keeps_state_redacted(self):
        for index in range(4):
            ts = BASE + 10 + index * 10
            metrics, notices = self.scan(
                _vision_event(ts, "call", "timeout")
                + _line(ts, "WARNING", "raw /srv/secret/path SECRET_VISION_BODY"),
                ts + 1,
            )
            if index < 2:
                self.assertEqual(notices, [])
                self.assertEqual(metrics["categories"]["timeout"], index + 1)
                self.assertFalse(metrics["alerted"])
            elif index == 2:
                self.assertEqual(
                    [(n["type"], n["category"], n["count"]) for n in notices],
                    [("vision_failure", "timeout", 3)],
                )
                self.assertTrue(metrics["alerted"])
            else:
                self.assertEqual(notices, [])
                self.assertEqual(metrics["categories"]["timeout"], 4)
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("SECRET_VISION_BODY", dumped)
        self.assertNotIn("/srv/secret/path", dumped)
        self.assertNotIn("vision_event", dumped)
        for event in self.state["vision_window"]["events"]:
            self.assertEqual(set(event), {"at", "category"})

    def test_categories_and_corrupt_events_are_normalized(self):
        ts = BASE + 10
        metrics, notices = self.scan(
            _vision_event(ts, "call", "http_4xx")
            + _vision_event(ts + 1, "parse", "secret_detail")
            + _line(ts + 2, "WARNING",
                    "vision_event stage=call category=bad category=other"),
            ts + 30,
        )
        self.assertEqual(metrics["events"], 3)
        self.assertEqual(metrics["categories"]["http_4xx"], 1)
        self.assertEqual(metrics["categories"]["other"], 2)
        self.assertEqual(metrics["categories"]["timeout"], 0)
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("secret_detail", dumped)
        self.state["vision_window"]["events"].extend([
            "corrupt", {"at": "bad", "category": "timeout"},
            {"at": ts + 3, "category": "unknown_category"},
        ])
        metrics, notices = self.heal._update_vision_window(self.state, ts + 30)
        self.assertEqual(metrics["events"], 4)
        self.assertEqual(metrics["categories"]["other"], 3)
        self.assertEqual(
            [(n["type"], n["category"], n["count"]) for n in notices],
            [("vision_failure", "other", 3)],
        )

    def test_window_expiry_recovers_once_and_resets_counts(self):
        for index in range(3):
            ts = BASE + 10 + index * 10
            self.scan(
                _vision_event(ts, "parse", "low_quality"),
                ts + 1,
            )
        metrics, notices = self.scan("", BASE + 60)
        self.assertTrue(metrics["alerted"])
        self.assertEqual(notices, [])
        later = BASE + 60 + self.heal.VISION_WINDOW_SECONDS + 120
        metrics, notices = self.scan("", later)
        self.assertEqual(metrics["events"], 0)
        self.assertTrue(all(count == 0 for count in metrics["categories"].values()))
        self.assertFalse(metrics["alerted"])
        self.assertEqual(notices, [
            {"type": "vision_recovered", "category": "low_quality"}])
        self.assertEqual(self.state["vision_window"]["events"], [])
        self.assertEqual(self.state["vision_window"]["alerted_categories"], [])
        metrics, notices = self.scan("", later + 60)
        self.assertEqual(notices, [])


def _vision_event(ts, stage, category):
    return _line(
        ts, "WARNING",
        f"vision_event stage={stage} category={category}",
    )


def _plugin_event(ts, stage, category, plugin, index=0):
    return _line(
        ts, "WARNING",
        f"plugin_event stage={stage} category={category} "
        f"plugin={plugin} index={index}",
    )


if __name__ == "__main__":
    unittest.main()
