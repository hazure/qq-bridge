#!/usr/bin/env python3
"""Offline regression tests for guardian gateway reconnect window aggregation."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ops import autonomy_check, self_heal  # noqa: E402

BASE = time.mktime(time.strptime("2026-12-27 21:00:00", "%Y-%m-%d %H:%M:%S"))
SOURCES = (
    "moegirl", "wikipedia", "cnbing", "bing_rss", "baidu", "sogou",
    "duckduckgo", "mwmbl",
)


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


def _search_info(ts, counts, returned=3, suffix="", reasons=None):
    reason_suffix = "" if reasons is None else f" reasons={reasons}"
    return _line(ts, "INFO",
                 f"web_search sources={counts} returned={returned}"
                 f"{reason_suffix}{suffix}")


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

    def test_info_partial_failure_preserves_fixed_reasons_and_redacts(self):
        counts = _counts(moegirl="error", wikipedia="error", sogou="error")
        reasons = {"moegirl": "timeout", "wikipedia": "http_503",
                   "sogou": "SECRET_EXCEPTION_TEXT"}
        for index in range(3):
            ts = BASE + 10 + index * 10
            metrics, notices = self.scan(
                _search_info(ts, counts, 3,
                             " query=SECRET_QUERY_XYZ", reasons=reasons),
                ts + 1)
            if index < 2:
                self.assertEqual(notices, [])
            else:
                self.assertEqual(
                    [(n["type"], n["source"], n["error"]) for n in notices],
                    [("source_degraded", "moegirl", "timeout"),
                     ("source_degraded", "wikipedia", "http_503"),
                     ("source_degraded", "sogou", "other")])
        self.assertEqual(metrics["calls"], 3)
        self.assertEqual(metrics["failed_sources"],
                         ["moegirl", "wikipedia", "sogou"])
        self.assertEqual(metrics["sources"]["moegirl"]["last_error"], "timeout")
        self.assertEqual(metrics["sources"]["wikipedia"]["last_error"],
                         "http_503")
        self.assertEqual(metrics["sources"]["sogou"]["last_error"], "other")
        self.assertEqual(metrics["full_failures"], 0)
        self.assertFalse(metrics["full_alerted"])
        self.assertTrue(metrics["alerted"])
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("SECRET_QUERY_XYZ", dumped)
        self.assertNotIn("SECRET_EXCEPTION_TEXT", dumped)
        self.assertEqual(self.state["search_window"]["events"][-1]["sources"], {
            "moegirl": "timeout", "wikipedia": "http_503", "sogou": "other",
            "cnbing": "ok", "bing_rss": "ok", "baidu": "ok",
            "duckduckgo": "ok", "mwmbl": "ok"})

    def test_legacy_info_without_reasons_still_maps_counts(self):
        counts = _counts(moegirl="error", wikipedia=0)
        for index in range(3):
            ts = BASE + 10 + index * 10
            metrics, notices = self.scan(
                _search_info(ts, counts, 3), ts + 1)
        self.assertEqual(
            [(n["type"], n["source"], n["error"]) for n in notices],
            [("source_degraded", "moegirl", "other"),
             ("source_degraded", "wikipedia", "empty")])
        self.assertEqual(metrics["sources"]["moegirl"]["last_error"], "other")
        self.assertEqual(metrics["sources"]["wikipedia"]["last_error"], "empty")
        self.assertEqual(metrics["full_failures"], 0)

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
            self.assertEqual(metrics["sources"][name]["anti_bot"], 0)
            self.assertEqual(metrics["sources"][name]["parse_error"], 0)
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
            "healthy_sources": [],
            "failed_sources": ["moegirl"],
            "anti_bot_sources": [],
            "parse_error_sources": [],
            "local_fault_sources": [],
            "full_failures": 1,
            "alerted": True,
            "trend_window_seconds": 0,
            "trend_calls": 0,
            "trend_healthy_sources": [],
            "trend_healthy_providers": [],
            "trend_degraded_sources": [],
            "trend_unstable_sources": [],
            "trend_stable_providers": [],
            "trend_unstable_providers": [],
            "trend_degraded_providers": [],
            "trend_anti_bot_sources": [],
            "trend_parse_error_sources": [],
            "trend_local_fault_sources": [],
            "trend_single_source_dependency": False,
            "trend_single_provider_dependency": False,
            "trend_single_stable_provider_dependency": False,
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


class SearchTrendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        (self.project / "logs").mkdir()
        self.log = self.project / "logs" / "daemon.log"
        self.log.write_text(
            _line(BASE - 3600, "INFO", "startup"),
            encoding="utf-8",
        )
        self.state = {}
        self.heal = self_heal
        self.heal._scan_logs(self.project, self.state, BASE)
        self.heal._update_search_window(self.state, BASE)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, text, now):
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(text)
        self.heal._scan_logs(self.project, self.state, now)
        return self.heal._update_search_window(self.state, now)

    def test_trend_persists_beyond_window_and_flags_single_source(self):
        counts = _counts(moegirl=0, wikipedia="error", bing_rss=0, baidu=0,
                         sogou=0, duckduckgo="error", mwmbl="error")
        reasons = {"wikipedia": "timeout", "duckduckgo": "timeout",
                   "mwmbl": "http_503"}
        metrics, _ = self.scan(
            _search_info(BASE + 10, counts, 3, " query=SECRET_QUERY_XYZ",
                         reasons=reasons), BASE + 11)
        self.assertEqual(metrics["calls"], 1)
        self.assertEqual(metrics["healthy_sources"], ["cnbing"])
        self.assertEqual(metrics["trend_calls"], 1)
        self.assertEqual(metrics["trend_healthy_sources"], ["cnbing"])
        self.assertEqual(metrics["trend_healthy_providers"], ["bing"])
        self.assertEqual(
            metrics["trend_degraded_sources"],
            ["moegirl", "wikipedia", "bing_rss", "baidu", "sogou",
             "duckduckgo", "mwmbl"])
        self.assertEqual(metrics["trend_sources"]["wikipedia"],
                         {"ok": 0, "failed": 1, "last_error": "timeout",
                          "anti_bot": 0, "parse_error": 0,
                          "local_fault": 0})
        self.assertTrue(metrics["trend_single_source_dependency"])
        self.assertTrue(metrics["trend_single_provider_dependency"])
        self.assertFalse(metrics["trend_truncated"])
        # Beyond the 900s window: old event pruned from window but kept in trend.
        later = BASE + 10 + self.heal.SEARCH_WINDOW_SECONDS + 60
        metrics, _ = self.scan(
            _search_info(later, counts, 3, reasons=reasons), later + 1)
        self.assertEqual(metrics["calls"], 1)
        self.assertEqual(metrics["trend_calls"], 2)
        self.assertEqual(metrics["trend_sources"]["cnbing"]["ok"], 2)
        self.assertEqual(metrics["trend_sources"]["wikipedia"]["failed"], 2)
        self.assertTrue(metrics["trend_single_source_dependency"])
        # Beyond 24h: first event pruned, second remains.
        expired_one = BASE + 10 + self.heal.SEARCH_TREND_WINDOW_SECONDS + 5
        metrics, _ = self.scan("", expired_one)
        self.assertEqual(metrics["trend_calls"], 1)
        self.assertEqual(metrics["trend_sources"]["cnbing"]["ok"], 1)
        # Beyond 24h for both: trend resets.
        expired_all = later + self.heal.SEARCH_TREND_WINDOW_SECONDS + 5
        metrics, _ = self.scan("", expired_all)
        self.assertEqual(metrics["trend_calls"], 0)
        self.assertEqual(metrics["trend_healthy_sources"], [])
        self.assertEqual(metrics["trend_healthy_providers"], [])
        self.assertEqual(metrics["trend_degraded_sources"], [])
        self.assertFalse(metrics["trend_single_source_dependency"])
        self.assertFalse(metrics["trend_single_provider_dependency"])
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("SECRET_QUERY_XYZ", dumped)

    def test_intermittent_failure_marks_unstable_provider(self):
        # Bing stays clean while Baidu alternates anti-bot failures and
        # success, and Sogou alternates parse errors and success.  Healthy
        # provider names still include Baidu (any success), but only Bing is
        # a stable provider and the flapping providers are surfaced.
        counts_bad = _counts(
            moegirl="error", wikipedia="error", cnbing=3, bing_rss=3,
            baidu="error", sogou="error", duckduckgo="error",
            mwmbl="error")
        reasons_bad = {
            "moegirl": "empty", "wikipedia": "non_public",
            "baidu": "http_302", "sogou": "parse_error",
            "duckduckgo": "timeout", "mwmbl": "http_503",
        }
        ts = BASE + 10
        metrics, _ = self.scan(
            _search_info(ts, counts_bad, 6, reasons=reasons_bad), ts + 1)
        self.assertEqual(metrics["trend_unstable_sources"], [])
        self.assertEqual(metrics["trend_stable_providers"], ["bing"])
        self.assertEqual(metrics["trend_unstable_providers"], [])
        self.assertEqual(
            metrics["trend_degraded_providers"],
            ["moegirl", "wikipedia", "baidu", "sogou", "duckduckgo",
             "mwmbl"])
        self.assertTrue(metrics["trend_single_stable_provider_dependency"])

        counts_mixed = _counts(
            moegirl="error", wikipedia="error", cnbing=3, bing_rss=3,
            baidu=4, sogou=2, duckduckgo="error", mwmbl="error")
        reasons_mixed = {
            "moegirl": "empty", "wikipedia": "non_public",
            "duckduckgo": "timeout", "mwmbl": "http_503",
        }
        metrics, _ = self.scan(
            _search_info(ts + 10, counts_mixed, 8, reasons=reasons_mixed),
            ts + 11)
        self.assertEqual(
            metrics["trend_healthy_providers"], ["bing", "baidu", "sogou"])
        self.assertEqual(metrics["trend_stable_providers"], ["bing"])
        self.assertEqual(
            metrics["trend_unstable_sources"], ["baidu", "sogou"])
        self.assertEqual(
            metrics["trend_unstable_providers"], ["baidu", "sogou"])
        self.assertEqual(
            metrics["trend_parse_error_sources"], ["sogou"])
        self.assertEqual(metrics["trend_anti_bot_sources"], ["baidu"])
        self.assertTrue(metrics["trend_single_stable_provider_dependency"])

    def test_two_clean_providers_clear_stable_dependency(self):
        counts = _counts(
            moegirl="error", wikipedia="error", cnbing=3, bing_rss=3,
            baidu=4, sogou="error", duckduckgo="error", mwmbl="error")
        reasons = {
            "moegirl": "empty", "wikipedia": "non_public",
            "sogou": "anti_bot", "duckduckgo": "timeout",
            "mwmbl": "http_503",
        }
        ts = BASE + 10
        metrics, _ = self.scan(
            _search_info(ts, counts, 8, reasons=reasons), ts + 1)
        self.assertEqual(metrics["trend_healthy_providers"],
                         ["bing", "baidu"])
        self.assertEqual(metrics["trend_stable_providers"],
                         ["bing", "baidu"])
        self.assertEqual(metrics["trend_unstable_sources"], [])
        self.assertEqual(metrics["trend_unstable_providers"], [])
        self.assertFalse(metrics["trend_single_provider_dependency"])
        self.assertFalse(
            metrics["trend_single_stable_provider_dependency"])

    def test_shared_host_sources_count_as_single_provider(self):
        # cnbing and bing_rss share cn.bing.com: two healthy source names
        # must still warn about single upstream provider dependency.
        counts = _counts(
            moegirl="error", wikipedia="error", cnbing=3, bing_rss=3,
            baidu="error", sogou="error", duckduckgo="error", mwmbl="error")
        reasons = {
            "moegirl": "empty", "wikipedia": "non_public",
            "baidu": "http_302", "sogou": "anti_bot",
            "duckduckgo": "timeout", "mwmbl": "http_503",
        }
        ts = BASE + 10
        metrics, _ = self.scan(
            _search_info(ts, counts, 6, reasons=reasons), ts + 1)
        self.assertEqual(
            metrics["trend_healthy_sources"], ["cnbing", "bing_rss"])
        self.assertEqual(metrics["trend_healthy_providers"], ["bing"])
        self.assertFalse(metrics["trend_single_source_dependency"])
        self.assertTrue(metrics["trend_single_provider_dependency"])
        # A second independent healthy provider clears the warning.
        counts = _counts(
            moegirl="error", wikipedia="error", cnbing=3, bing_rss=3,
            baidu=2, sogou="error", duckduckgo="error", mwmbl="error")
        reasons = {
            "moegirl": "empty", "wikipedia": "non_public",
            "sogou": "anti_bot", "duckduckgo": "timeout",
            "mwmbl": "http_503",
        }
        metrics, _ = self.scan(
            _search_info(ts + 10, counts, 4, reasons=reasons), ts + 11)
        self.assertEqual(
            metrics["trend_healthy_providers"], ["bing", "baidu"])
        self.assertFalse(metrics["trend_single_source_dependency"])
        self.assertFalse(metrics["trend_single_provider_dependency"])

    def test_local_policy_faults_classified_separately_from_anti_bot(self):
        counts = _counts(
            moegirl="error", wikipedia="error", cnbing=3, bing_rss=3,
            baidu="error", sogou="error", duckduckgo="error", mwmbl="error")
        reasons = {
            "moegirl": "allowlist", "wikipedia": "non_public",
            "baidu": "http_302", "sogou": "parse_error",
            "duckduckgo": "timeout", "mwmbl": "http_503",
        }
        ts = BASE + 10
        metrics, notices = self.scan(
            _search_info(ts, counts, 6, reasons=reasons), ts + 1)
        self.assertEqual(notices, [])
        self.assertEqual(
            metrics["local_fault_sources"], ["moegirl", "wikipedia"])
        self.assertEqual(
            metrics["trend_local_fault_sources"], ["moegirl", "wikipedia"])
        self.assertEqual(metrics["anti_bot_sources"], ["baidu"])
        self.assertEqual(metrics["parse_error_sources"], ["sogou"])
        self.assertEqual(
            metrics["sources"]["wikipedia"]["local_fault"], 1)
        self.assertEqual(metrics["sources"]["wikipedia"]["anti_bot"], 0)
        self.assertEqual(metrics["sources"]["wikipedia"]["parse_error"], 0)
        self.assertEqual(metrics["sources"]["wikipedia"]["last_error"],
                         "non_public")
        self.assertEqual(
            metrics["trend_sources"]["moegirl"]["local_fault"], 1)
        self.assertEqual(
            metrics["trend_sources"]["moegirl"]["anti_bot"], 0)
        # Intermittent success clears last_error but keeps local_fault count
        # in the 24h trend, distinguishing it from upstream anti-bot noise.
        counts_ok = _counts(
            moegirl="error", wikipedia=4, cnbing=3, bing_rss=3,
            baidu="error", sogou=2, duckduckgo="error", mwmbl=5)
        reasons_ok = {
            "moegirl": "fake_ip_denied", "baidu": "http_302",
            "duckduckgo": "connection_failed",
        }
        metrics, notices = self.scan(
            _search_info(ts + 10, counts_ok, 8, reasons=reasons_ok),
            ts + 11)
        # The 900s window still contains the first wikipedia fault event;
        # the 24h trend keeps the local-fault count after the success.
        self.assertEqual(
            metrics["local_fault_sources"], ["moegirl", "wikipedia"])
        self.assertEqual(
            metrics["trend_local_fault_sources"], ["moegirl", "wikipedia"])
        self.assertEqual(
            metrics["trend_sources"]["wikipedia"]["local_fault"], 1)
        self.assertEqual(metrics["trend_sources"]["wikipedia"]["failed"], 1)
        self.assertEqual(metrics["trend_sources"]["wikipedia"]["ok"], 1)
        self.assertEqual(metrics["trend_sources"]["wikipedia"]["last_error"],
                         None)
        self.assertEqual(notices, [])
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("SECRET", dumped)

    def test_trend_capacity_truncation_and_state_normalization(self):
        window = self.heal._search_window(self.state)
        window["trend_events"] = [
            "bad", {"at": "bad", "sources": {"cnbing": "ok"}},
            {"at": BASE + 4, "sources": {"evil": "timeout", "cnbing": "ok"},
             "query": "SECRET_QUERY_XYZ"},
            {"at": BASE + 5, "sources": {"cnbing": "ok"}},
            {"at": BASE + 6, "sources": {"cnbing": "SECRET_EXCEPTION_TEXT"}},
        ]
        with mock.patch.object(self.heal, "SEARCH_TREND_MAX_EVENTS", 2):
            metrics, _ = self.heal._update_search_window(self.state, BASE + 10)
        self.assertEqual(metrics["trend_calls"], 2)
        self.assertTrue(metrics["trend_truncated"])
        self.assertEqual(metrics["trend_healthy_sources"], ["cnbing"])
        self.assertEqual(metrics["trend_sources"]["cnbing"],
                         {"ok": 1, "failed": 1, "last_error": "other",
                          "anti_bot": 0, "parse_error": 0,
                          "local_fault": 0})
        self.assertEqual(metrics["trend_degraded_sources"], [])
        for event in self.state["search_window"]["trend_events"]:
            self.assertEqual(set(event), {"at", "sources"})
            self.assertTrue(set(event["sources"]) <= set(SOURCES))
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("SECRET_QUERY_XYZ", dumped)
        self.assertNotIn("SECRET_EXCEPTION_TEXT", dumped)
        self.assertNotIn("evil", dumped)
        # Truncation flag resets once the trend empties.
        metrics, _ = self.heal._update_search_window(
            self.state, BASE + self.heal.SEARCH_TREND_WINDOW_SECONDS + 100)
        self.assertEqual(metrics["trend_calls"], 0)
        self.assertFalse(metrics["trend_truncated"])

    def test_trend_classifies_anti_bot_and_parse_errors(self):
        ts = BASE + 10
        metrics, notices = self.scan(
            _search_info(ts, _counts(baidu="error", sogou="error"), 3,
                         reasons={"baidu": "http_302",
                                  "sogou": "parse_error"}), ts + 1)
        self.assertEqual(notices, [])
        self.assertEqual(metrics["anti_bot_sources"], ["baidu"])
        self.assertEqual(metrics["parse_error_sources"], ["sogou"])

        metrics, notices = self.scan(
            _search_info(
                ts + 10, _counts(baidu="error", sogou="error"), 3,
                reasons={"baidu": "anti_bot", "sogou": "parse_error"}),
            ts + 11)
        self.assertEqual(notices, [])
        self.assertEqual(metrics["sources"]["baidu"]["anti_bot"], 2)
        self.assertEqual(metrics["sources"]["sogou"]["parse_error"], 2)

        metrics, notices = self.scan(
            _search_info(
                ts + 20, _counts(baidu=5, sogou="error"), 3,
                reasons={"sogou": "parse_error"}), ts + 21)
        self.assertEqual(
            [(n["type"], n["source"]) for n in notices],
            [("source_degraded", "sogou")])
        self.assertEqual(metrics["alerted_sources"], ["sogou"])
        self.assertIsNone(metrics["sources"]["baidu"]["last_error"])
        self.assertEqual(metrics["sources"]["baidu"]["anti_bot"], 2)
        self.assertEqual(metrics["sources"]["sogou"]["parse_error"], 3)
        self.assertEqual(metrics["sources"]["sogou"]["last_error"],
                         "parse_error")
        self.assertEqual(metrics["anti_bot_sources"], ["baidu"])
        self.assertEqual(metrics["parse_error_sources"], ["sogou"])
        self.assertEqual(metrics["trend_sources"]["baidu"], {
            "ok": 1, "failed": 2, "last_error": None,
            "anti_bot": 2, "parse_error": 0, "local_fault": 0})
        self.assertEqual(metrics["trend_sources"]["sogou"], {
            "ok": 0, "failed": 3, "last_error": "parse_error",
            "anti_bot": 0, "parse_error": 3, "local_fault": 0})
        self.assertEqual(metrics["trend_anti_bot_sources"], ["baidu"])
        self.assertEqual(metrics["trend_parse_error_sources"], ["sogou"])
        self.assertNotIn("baidu", metrics["trend_degraded_sources"])
        self.assertIn("sogou", metrics["trend_degraded_sources"])
        self.assertEqual(
            self.state["search_window"]["events"][-1]["sources"]["baidu"],
            "ok")
        self.assertEqual(
            self.state["search_window"]["events"][0]["sources"]["baidu"],
            "http_302")
        self.assertEqual(
            self.state["search_window"]["events"][1]["sources"]["baidu"],
            "anti_bot")

    def test_health_summary_search_trend_whitelist(self):
        payload = {
            "status": "healthy",
            "at": BASE,
            "observed": {
                "bridge": {}, "openchamber": {},
                "logs": {
                    "files": {}, "journal": {},
                    "web_search": {
                        "calls": 2,
                        "healthy_sources": [
                            "cnbing", "mwmbl", "evil", {"x": 1}, "cnbing"],
                        "failed_sources": [
                            "wikipedia", "evil", {"x": 1},
                            "SECRET_SOURCE", "wikipedia",
                        ],
                        "anti_bot_sources": ["baidu", "evil", "baidu"],
                        "parse_error_sources": ["sogou", "secret_source"],
                        "local_fault_sources": [
                            "wikipedia", "evil", "secret_source", "wikipedia"],
                        "full_failures": 0,
                        "alerted": True,
                        "trend_window_seconds": "999999999",
                        "trend_calls": True,
                        "trend_healthy_sources": [
                            "cnbing", "mwmbl", "secret_source"],
                        "trend_healthy_providers": [
                            "bing", "mwmbl", "evil", {"x": 1}, "bing",
                            "SECRET_PROVIDER"],
                        "trend_degraded_sources": ["wikipedia", "secret_source"],
                        "trend_unstable_sources": ["baidu", "evil"],
                        "trend_stable_providers": [
                            "bing", "mwmbl", "evil", {"x": 1}, "bing",
                            "SECRET_PROVIDER"],
                        "trend_unstable_providers": [
                            "baidu", "secret_provider"],
                        "trend_degraded_providers": [
                            "wikipedia", "evil", "SECRET_PROVIDER"],
                        "trend_anti_bot_sources": ["baidu", "evil"],
                        "trend_parse_error_sources": ["sogou", "secret_source"],
                        "trend_local_fault_sources": [
                            "wikipedia", "evil", "SECRET_SOURCE"],
                        "trend_single_source_dependency": "yes",
                        "trend_single_provider_dependency": "yes",
                        "trend_single_stable_provider_dependency": "yes",
                    },
                },
            },
        }
        fields = json.loads(autonomy_check.health_summary(payload))
        search = fields["搜索源窗口"]
        self.assertEqual(search["healthy_sources"], ["cnbing", "mwmbl"])
        self.assertEqual(search["failed_sources"], ["wikipedia"])
        self.assertEqual(search["anti_bot_sources"], ["baidu"])
        self.assertEqual(search["parse_error_sources"], ["sogou"])
        self.assertEqual(search["local_fault_sources"], ["wikipedia"])
        self.assertEqual(search["trend_window_seconds"], 86400)
        self.assertEqual(search["trend_calls"], 0)
        self.assertEqual(search["trend_healthy_sources"],
                         ["cnbing", "mwmbl"])
        self.assertEqual(search["trend_healthy_providers"],
                         ["bing", "mwmbl"])
        self.assertEqual(search["trend_degraded_sources"], ["wikipedia"])
        self.assertEqual(search["trend_unstable_sources"], ["baidu"])
        self.assertEqual(search["trend_stable_providers"],
                         ["bing", "mwmbl"])
        self.assertEqual(search["trend_unstable_providers"], ["baidu"])
        self.assertEqual(search["trend_degraded_providers"], ["wikipedia"])
        self.assertEqual(search["trend_anti_bot_sources"], ["baidu"])
        self.assertEqual(search["trend_parse_error_sources"], ["sogou"])
        self.assertEqual(search["trend_local_fault_sources"], ["wikipedia"])
        self.assertFalse(search["trend_single_source_dependency"])
        self.assertFalse(search["trend_single_provider_dependency"])
        self.assertFalse(
            search["trend_single_stable_provider_dependency"])
        summary = autonomy_check.health_summary(payload)
        self.assertNotIn("evil", summary)
        self.assertNotIn("secret_source", summary)
        self.assertNotIn("SECRET_PROVIDER", summary)
        self.assertNotIn("SECRET_SOURCE", summary)
        payload["observed"]["logs"]["web_search"][
            "trend_single_source_dependency"] = True
        payload["observed"]["logs"]["web_search"][
            "trend_single_provider_dependency"] = True
        payload["observed"]["logs"]["web_search"][
            "trend_single_stable_provider_dependency"] = True
        fields = json.loads(autonomy_check.health_summary(payload))
        self.assertTrue(
            fields["搜索源窗口"]["trend_single_source_dependency"])
        self.assertTrue(
            fields["搜索源窗口"]["trend_single_provider_dependency"])
        self.assertTrue(
            fields["搜索源窗口"][
                "trend_single_stable_provider_dependency"])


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


class GitConfigAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "ops-state"
        self.state_dir.mkdir(parents=True)
        self.state = {}

    def tearDown(self):
        self.tmp.cleanup()

    def write_deploy_state(self, payload):
        (self.state_dir / "deploy_state.json").write_text(
            json.dumps(payload), encoding="utf-8")

    def test_stale_lock_alerts_once_and_recovers_once(self):
        self.write_deploy_state({"git_config": {
            "warnings": [
                "stale_global_gitconfig_lock",
                "resolve_update_blocked_by_lock",
            ],
            "global_lock": True,
        }})
        metrics, notices = self_heal._update_git_config_alerts(
            self.state, self.state_dir, BASE)
        self.assertEqual(
            [(n["type"], n["code"]) for n in notices],
            [("git_config_alert", "resolve_update_blocked_by_lock"),
             ("git_config_alert", "stale_global_gitconfig_lock")])
        self.assertTrue(metrics["alerted"])
        self.assertEqual(metrics["warnings"], [
            "resolve_update_blocked_by_lock",
            "stale_global_gitconfig_lock"])
        self.assertEqual(self.state["git_config_alerts"]["active"], [
            "resolve_update_blocked_by_lock",
            "stale_global_gitconfig_lock"])
        # Persistent warning is deduplicated on subsequent samples.
        _, notices = self_heal._update_git_config_alerts(
            self.state, self.state_dir, BASE + 60)
        self.assertEqual(notices, [])
        # One warning clearing emits recovery for only that code.
        self.write_deploy_state({"git_config": {
            "warnings": ["resolve_update_blocked_by_lock"],
        }})
        _, notices = self_heal._update_git_config_alerts(
            self.state, self.state_dir, BASE + 120)
        self.assertEqual(
            [(n["type"], n["code"]) for n in notices],
            [("git_config_recovered", "stale_global_gitconfig_lock")])
        # Full recovery clears state and alerts again if the lock returns.
        self.write_deploy_state({"git_config": {"warnings": []}})
        _, notices = self_heal._update_git_config_alerts(
            self.state, self.state_dir, BASE + 180)
        self.assertEqual(
            [(n["type"], n["code"]) for n in notices],
            [("git_config_recovered", "resolve_update_blocked_by_lock")])
        self.assertEqual(self.state["git_config_alerts"]["active"], [])
        self.write_deploy_state({"git_config": {
            "warnings": ["stale_local_gitconfig_lock"],
        }})
        _, notices = self_heal._update_git_config_alerts(
            self.state, self.state_dir, BASE + 240)
        self.assertEqual(
            [(n["type"], n["code"]) for n in notices],
            [("git_config_alert", "stale_local_gitconfig_lock")])

    def test_unknown_warnings_ignored_and_missing_state_preserves_active(self):
        self.write_deploy_state({"git_config": {"warnings": [
            "stale_global_gitconfig_lock",
            "unexpected_raw_thing",
            "github.com:443:203.0.113.9",
        ]}})
        metrics, notices = self_heal._update_git_config_alerts(
            self.state, self.state_dir, BASE)
        self.assertEqual(len(notices), 1)
        self.assertEqual(metrics["warnings"], ["stale_global_gitconfig_lock"])
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("unexpected_raw_thing", dumped)
        self.assertNotIn("203.0.113.9", dumped)
        # Missing deploy_state or git_config must not fake a recovery.
        (self.state_dir / "deploy_state.json").unlink()
        metrics, notices = self_heal._update_git_config_alerts(
            self.state, self.state_dir, BASE + 60)
        self.assertEqual(notices, [])
        self.assertFalse(metrics["available"])
        self.assertEqual(metrics["warnings"], ["stale_global_gitconfig_lock"])
        self.write_deploy_state({"last_result": "idle"})
        metrics, notices = self_heal._update_git_config_alerts(
            self.state, self.state_dir, BASE + 120)
        self.assertEqual(notices, [])
        self.assertEqual(self.state["git_config_alerts"]["active"],
                         ["stale_global_gitconfig_lock"])

    def test_observe_emits_deduped_and_recovery_warnings(self):
        self.write_deploy_state({"git_config": {
            "warnings": ["stale_global_gitconfig_lock"],
        }})
        project = Path(self.tmp.name) / "project"
        project.mkdir()
        state = self_heal._load_state(self.state_dir / "missing.json")
        inactive = {"active": False, "state": "inactive", "pid": 0}
        with mock.patch.object(self_heal, "_unit", return_value=inactive), \
             mock.patch.object(self_heal, "_scan_journal",
                               return_value={"error": 0, "retry": 0}):
            _, observation, warnings = self_heal._observe(
                project, state, BASE, self.state_dir)
            alert = "git 配置告警：stale_global_gitconfig_lock（只读自检，未自动删除锁）"
            self.assertIn(alert, warnings)
            self.assertTrue(
                observation["deploy"]["git_config"]["alerted"])
            _, _, warnings = self_heal._observe(
                project, state, BASE + 60, self.state_dir)
            self.assertNotIn(alert, warnings)
            self.write_deploy_state({"git_config": {"warnings": []}})
            _, observation, warnings = self_heal._observe(
                project, state, BASE + 120, self.state_dir)
        self.assertIn(
            "git 配置告警已恢复：stale_global_gitconfig_lock", warnings)
        self.assertFalse(observation["deploy"]["git_config"]["alerted"])


class WorkOrderLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        self.state = {"work_orders": {}, "work_order_lifecycle": {}}
        self.issue = self_heal._issue(
            "qq-bridge", "runtime_traceback", "warning", False,
            "新增日志中检测到 1 条 traceback/critical，待代码复核")

    def tearDown(self):
        self.tmp.cleanup()

    def update(self, issues, now, state=None):
        return self_heal._update_work_orders(
            issues, self.state if state is None else state, now)

    def test_open_dedupe_confirm_and_resolve_once(self):
        orders = self.update([self.issue], BASE)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["event"], "opened")
        self.assertEqual(orders[0]["status"], "open")
        self.assertEqual(orders[0]["signature"], "qq-bridge:runtime_traceback")
        self.assertEqual(orders[0]["service"], "qq-bridge")
        # Re-emission inside the 300s window is suppressed.
        self.assertEqual(self.update([self.issue], BASE + 60), [])
        # After the window a persistent issue emits one new open event.
        orders = self.update([self.issue], BASE + 301)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["event"], "opened")
        # First healthy sample moves to pending_resolution and notifies once.
        orders = self.update([], BASE + 361)
        self.assertEqual(
            [(o["event"], o["status"]) for o in orders],
            [("pending_resolution", "pending_resolution")])
        summary = self_heal._summarize_work_orders(
            self.state, BASE + 361)
        self.assertEqual(summary["unresolved"], 1)
        self.assertEqual(summary["counts"], {
            "open": 0, "pending_resolution": 1, "resolved": 0})
        # Second healthy sample stays pending without a duplicate event.
        self.assertEqual(self.update([], BASE + 421), [])
        # Third healthy sample archives the work order once.
        orders = self.update([], BASE + 481)
        self.assertEqual(
            [(o["event"], o["status"]) for o in orders],
            [("resolved", "resolved")])
        summary = self_heal._summarize_work_orders(
            self.state, BASE + 481)
        self.assertEqual(summary["counts"], {
            "open": 0, "pending_resolution": 0, "resolved": 1})
        self.assertEqual(summary["unresolved"], 0)
        self.assertEqual(summary["unresolved_signatures"], [])
        # Further healthy samples do not re-notify.
        self.assertEqual(self.update([], BASE + 541), [])
        # State keeps only compact metadata, no raw issue detail or log text.
        dumped = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn("新增日志", dumped)
        self.assertNotIn("traceback/critical", dumped)
        entry = self.state["work_order_lifecycle"]["qq-bridge:runtime_traceback"]
        self.assertTrue(
            set(entry) <= self_heal._WORK_ORDER_ENTRY_KEYS)

    def test_recurrence_reopens_and_resets_confirmation(self):
        self.update([self.issue], BASE)
        orders = self.update([], BASE + 60)
        self.assertEqual(orders[0]["status"], "pending_resolution")
        orders = self.update([self.issue], BASE + 360)
        self.assertEqual(
            [(o["event"], o["status"]) for o in orders],
            [("reopened", "open")])
        entry = self.state["work_order_lifecycle"]["qq-bridge:runtime_traceback"]
        self.assertEqual(entry["healthy_samples"], 0)
        summary = self_heal._summarize_work_orders(
            self.state, BASE + 360)
        self.assertEqual(summary["unresolved"], 1)
        self.assertEqual(summary["counts"]["open"], 1)
        # Needs a fresh run of confirmations before resolving.
        self.assertEqual(self.update([], BASE + 420)[0]["status"],
                         "pending_resolution")
        self.assertEqual(self.update([], BASE + 480), [])
        self.assertEqual(self.update([], BASE + 540)[0]["status"], "resolved")

    def test_legacy_timestamp_migrates_and_resolved_entries_expire(self):
        legacy = {"work_orders": {
            "qq-bridge:runtime_traceback": BASE - 1000,
            "bad-signature": BASE - 1000,
            "qq-bridge:runtime_traceback:extra": BASE - 1000,
        }}
        orders = self.update([], BASE, state=legacy)
        self.assertEqual(
            [(o["event"], o["status"]) for o in orders],
            [("pending_resolution", "pending_resolution")])
        entry = legacy["work_order_lifecycle"]["qq-bridge:runtime_traceback"]
        self.assertIsInstance(entry, dict)
        self.assertEqual(entry["status"], "pending_resolution")
        # Legacy numeric map stays readable for rollback compatibility.
        self.assertIsInstance(legacy["work_orders"]["qq-bridge:runtime_traceback"],
                              float)
        # Invalid/legacy malformed signatures are dropped on normalization.
        self.assertNotIn("bad-signature", legacy["work_orders"])
        self.assertNotIn("qq-bridge:runtime_traceback:extra",
                         legacy["work_orders"])
        self.assertNotIn("bad-signature", legacy["work_order_lifecycle"])
        self.assertEqual(self.update([], BASE + 60, state=legacy), [])
        self.assertEqual(self.update([], BASE + 120, state=legacy),
                         [{"service": "qq-bridge", "code": "runtime_traceback",
                           "severity": "warning", "repairable": False,
                           "detail": "连续 3 次健康采样未复发，工单归档",
                           "at": BASE + 120,
                           "signature": "qq-bridge:runtime_traceback",
                           "status": "resolved", "event": "resolved",
                           "suggested_plan": self_heal._WORK_ORDER_SUGGESTED_PLAN}])
        later = BASE + 120 + self_heal.WORK_ORDER_RETENTION_SECONDS + 1
        self.assertEqual(self.update([], later, state=legacy), [])
        self.assertEqual(legacy["work_orders"], {})
        self.assertEqual(legacy["work_order_lifecycle"], {})
        summary = self_heal._summarize_work_orders(legacy, later)
        self.assertEqual(summary["unresolved"], 0)

    def test_run_report_unresolved_count_matches_work_order_file(self):
        state_dir = self.project / "ops-state"
        args = argparse.Namespace(
            project_dir=str(self.project), state_dir=str(state_dir),
            dry_run=False)
        observation = {"bridge": {}, "openchamber": {}, "logs": {}}

        def run_once(issues, now):
            with mock.patch.object(
                    self_heal, "_observe",
                    return_value=(issues, observation, [])), \
                 mock.patch.object(self_heal.time, "time", return_value=now):
                return self_heal.run(args)

        report = run_once([self.issue], BASE)
        self.assertEqual(report["work_order_summary"]["unresolved"], 1)
        latest = json.loads((state_dir / "latest.json").read_text())
        self.assertEqual(latest["work_order_summary"]["unresolved"], 1)
        for now in (BASE + 60, BASE + 120, BASE + 180):
            report = run_once([], now)
        self.assertEqual(report["work_order_summary"]["unresolved"], 0)
        latest = json.loads((state_dir / "latest.json").read_text())
        self.assertEqual(latest["work_order_summary"]["unresolved"], 0)
        lines = [
            json.loads(line) for line in
            (state_dir / "work_orders.jsonl").read_text().splitlines()
            if line.strip()
        ]
        events = [line["event"] for line in lines]
        self.assertEqual(events, ["opened", "pending_resolution", "resolved"])
        last_status = {}
        for line in lines:
            last_status[line["signature"]] = line["status"]
        unresolved = sum(
            1 for status in last_status.values()
            if status in ("open", "pending_resolution"))
        self.assertEqual(unresolved, latest["work_order_summary"]["unresolved"])
        persisted_state = json.loads(
            (state_dir / "guardian_state.json").read_text())
        self.assertNotIn("新增日志", json.dumps(
            persisted_state["work_order_lifecycle"], ensure_ascii=False))
        self.assertNotIn("traceback/critical", json.dumps(
            persisted_state["work_order_lifecycle"], ensure_ascii=False))
        self.assertIsInstance(
            persisted_state["work_orders"]["qq-bridge:runtime_traceback"],
            float)

    def test_work_order_file_rotation_keeps_index_and_latest_status(self):
        state_dir = self.project / "ops-state"
        args = argparse.Namespace(
            project_dir=str(self.project), state_dir=str(state_dir),
            dry_run=False)
        observation = {"bridge": {}, "openchamber": {}, "logs": {}}
        issue2 = self_heal._issue(
            "qq-bridge", "send_failure", "warning", False,
            "发送失败待代码复核")

        def run_once(issues, now):
            with mock.patch.object(
                    self_heal, "_observe",
                    return_value=(issues, observation, [])), \
                 mock.patch.object(self_heal.time, "time", return_value=now), \
                 mock.patch.object(
                     self_heal, "WORK_ORDER_ROTATE_BYTES", 120):
                return self_heal.run(args)

        report = run_once([self.issue, issue2], BASE)
        self.assertEqual(report["work_order_summary"]["unresolved"], 2)
        self.assertEqual(
            report["work_order_summary"]["file"]["rotation_count"], 0)
        self.assertFalse(report["work_order_summary"]["file"]["rotated"])
        self.assertEqual(
            report["work_order_summary"]["file"]["index_signatures"], 2)
        # Healthy sample rotates the existing file before appending new events.
        report = run_once([], BASE + 60)
        self.assertTrue(report["work_order_summary"]["file"]["rotated"])
        self.assertEqual(
            report["work_order_summary"]["file"]["rotation_count"], 1)
        self.assertTrue(
            report["work_order_summary"]["file"]["archive_present"])
        self.assertEqual(report["work_order_summary"]["unresolved"], 2)
        # Extra healthy sample rotates again without losing latest statuses.
        report = run_once([], BASE + 120)
        self.assertTrue(report["work_order_summary"]["file"]["rotated"])
        self.assertEqual(
            report["work_order_summary"]["file"]["rotation_count"], 2)
        self.assertEqual(report["work_order_summary"]["unresolved"], 2)
        # Resolution events land in the fresh current file.
        report = run_once([], BASE + 180)
        self.assertEqual(report["work_order_summary"]["unresolved"], 0)
        index_text = (state_dir / "work_orders_index.json").read_text()
        index = json.loads(index_text)
        self.assertEqual(index["rotation_count"], 2)
        self.assertEqual(index["last_rotated_at"], BASE + 120)
        self.assertEqual(set(index["signatures"]), {
            "qq-bridge:runtime_traceback", "qq-bridge:send_failure"})
        for entry in index["signatures"].values():
            self.assertTrue(
                set(entry) <= self_heal._WORK_ORDER_INDEX_ENTRY_KEYS)
            self.assertEqual(entry["status"], "resolved")
            self.assertEqual(entry["event"], "resolved")
        self.assertNotIn("detail", index_text)
        self.assertNotIn("suggested_plan", index_text)
        self.assertNotIn("新增日志", index_text)
        self.assertNotIn("发送失败待代码复核", index_text)
        # Replaying archive + current reproduces latest statuses and summary.
        lines = []
        for name in ("work_orders.jsonl.1", "work_orders.jsonl"):
            path = state_dir / name
            if path.exists():
                lines.extend(
                    json.loads(line) for line in
                    path.read_text().splitlines() if line.strip())
        last_status = {}
        for line in lines:
            last_status[line["signature"]] = line["status"]
        unresolved = sum(
            1 for status in last_status.values()
            if status in ("open", "pending_resolution"))
        self.assertEqual(unresolved, 0)
        self.assertEqual(unresolved, report["work_order_summary"]["unresolved"])

    def test_seeded_existing_events_write_index_without_rotation(self):
        state_dir = self.project / "seed-state"
        state_dir.mkdir()
        path = state_dir / "work_orders.jsonl"
        event = {
            "service": "qq-bridge", "code": "runtime_traceback",
            "severity": "warning", "repairable": False,
            "detail": "既有脱敏摘要", "at": BASE - 10,
            "signature": "qq-bridge:runtime_traceback",
            "status": "open", "event": "opened",
            "suggested_plan": "在隔离工作树复核",
        }
        path.write_text(json.dumps(event) + "\n", encoding="utf-8")
        info = self_heal._persist_work_order_events(state_dir, [], BASE)
        self.assertFalse(info["rotated"])
        self.assertEqual(info["index_signatures"], 1)
        index_path = state_dir / "work_orders_index.json"
        self.assertTrue(index_path.exists())
        index = json.loads(index_path.read_text())
        self.assertEqual(
            index["signatures"]["qq-bridge:runtime_traceback"]["status"],
            "open")
        self.assertNotIn("既有脱敏摘要", index_path.read_text())

    def test_work_order_age_rotation_seeds_and_rebuilds_index(self):
        state_dir = self.project / "age-state"
        state_dir.mkdir()
        path = state_dir / "work_orders.jsonl"
        event = {
            "service": "qq-bridge", "code": "runtime_traceback",
            "severity": "warning", "repairable": False,
            "detail": "既有脱敏摘要", "at": BASE - 1000,
            "signature": "qq-bridge:runtime_traceback",
            "status": "open", "event": "opened",
            "suggested_plan": "在隔离工作树复核",
        }
        path.write_text(json.dumps(event) + "\n", encoding="utf-8")
        old = BASE - self_heal.WORK_ORDER_ROTATE_MAX_AGE_SECONDS - 10
        os.utime(path, (old, old))
        info = self_heal._persist_work_order_events(state_dir, [], BASE + 1)
        self.assertTrue(info["rotated"])
        self.assertEqual(info["rotation_count"], 1)
        self.assertEqual(info["index_signatures"], 1)
        self.assertTrue(info["archive_present"])
        self.assertFalse(path.exists())
        index = json.loads(
            (state_dir / "work_orders_index.json").read_text())
        self.assertEqual(index["last_rotated_at"], BASE + 1)
        self.assertEqual(
            index["signatures"]["qq-bridge:runtime_traceback"]["status"],
            "open")
        self.assertEqual(
            set(index["signatures"]["qq-bridge:runtime_traceback"]),
            self_heal._WORK_ORDER_INDEX_ENTRY_KEYS)
        # Second run without new events is idempotent for rotation count.
        info = self_heal._persist_work_order_events(state_dir, [], BASE + 2)
        self.assertFalse(info["rotated"])
        self.assertEqual(info["rotation_count"], 1)
        self.assertEqual(info["index_signatures"], 1)
        # Corrupt index is rebuilt from the retained archive event file.
        (state_dir / "work_orders_index.json").write_text(
            "{broken", encoding="utf-8")
        info = self_heal._persist_work_order_events(state_dir, [], BASE + 3)
        self.assertFalse(info["rotated"])
        self.assertEqual(info["index_signatures"], 1)
        rebuilt = json.loads(
            (state_dir / "work_orders_index.json").read_text())
        self.assertEqual(
            rebuilt["signatures"]["qq-bridge:runtime_traceback"]["status"],
            "open")
        self.assertNotIn("既有脱敏摘要", json.dumps(rebuilt, ensure_ascii=False))

    def test_health_summary_exposes_work_order_summary(self):
        payload = {
            "status": "degraded",
            "work_order_summary": {
                "counts": {"open": 1, "pending_resolution": 1, "resolved": 2},
                "unresolved": 2,
                "unresolved_signatures": [
                    "qq-bridge:runtime_traceback",
                    "openchamber:service_inactive",
                ],
                "file": {
                    "rotated": True,
                    "rotation_count": 3,
                    "index_signatures": 2,
                    "archive_present": True,
                    "detail": "不应出现在简报中的原始内容",
                    "path": "/home/hazure/qq-bridge/logs/daemon.log",
                },
            },
        }
        fields = json.loads(autonomy_check.health_summary(payload))
        self.assertEqual(fields["工单状态"], {
            "open": 1,
            "pending_resolution": 1,
            "resolved": 2,
            "unresolved": 2,
            "unresolved_signatures": [
                "qq-bridge:runtime_traceback",
                "openchamber:service_inactive",
            ],
            "file": {
                "rotated": True,
                "rotation_count": 3,
                "index_signatures": 2,
                "archive_present": True,
            },
        })
        summary = autonomy_check.health_summary(payload)
        self.assertNotIn("不应出现在简报中的原始内容", summary)
        self.assertNotIn("/home/hazure/qq-bridge/logs/daemon.log", summary)
        defaults = json.loads(autonomy_check.health_summary({}))
        self.assertEqual(defaults["工单状态"], {
            "open": 0, "pending_resolution": 0, "resolved": 0,
            "unresolved": 0, "unresolved_signatures": [],
            "file": {
                "rotated": False,
                "rotation_count": 0,
                "index_signatures": 0,
                "archive_present": False,
            },
        })


class StateTmpCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "ops-state"
        self.state_dir.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def touch(self, name, age):
        path = self.state_dir / name
        path.write_text("{}", encoding="utf-8")
        stamp = BASE - age
        os.utime(path, (stamp, stamp))
        return path

    def test_only_stale_known_tmp_is_removed(self):
        stale = [
            self.touch(".latest.json.100.tmp", 7200),
            self.touch(".guardian_state.json.200.tmp", 7200),
            self.touch(".deploy_state.json.300.tmp", 7200),
        ]
        fresh = self.touch(".latest.json.101.tmp", 60)
        current = self.touch(f".latest.json.{os.getpid()}.tmp", 7200)
        unknown = self.touch(".other.json.102.tmp", 7200)
        malformed = self.touch(".latest.json.abc.tmp", 7200)
        state_file = self.touch("latest.json", 7200)
        directory = self.state_dir / ".evolution_state.json.103.tmp"
        directory.mkdir()
        os.utime(directory, (BASE - 7200, BASE - 7200))
        target = self.state_dir / "target.json"
        target.write_text("{}", encoding="utf-8")
        symlink = self.state_dir / ".dispatch_state.json.104.tmp"
        symlink.symlink_to(target)
        os.utime(symlink, (BASE - 7200, BASE - 7200), follow_symlinks=False)

        result = self_heal._cleanup_stale_state_tmp(self.state_dir, BASE)

        self.assertEqual(result, {
            "removed": 3, "kept_recent": 1, "kept_current": 1,
            "failed": 0, "error": "",
        })
        for path in stale:
            self.assertFalse(path.exists())
        for path in (fresh, current, unknown, malformed, state_file,
                     directory, symlink, target):
            self.assertTrue(path.exists())
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(".tmp", dumped)
        self.assertNotIn("latest.json", dumped)
        self.assertNotIn(str(os.getpid()), dumped)

    def test_dry_run_skips_cleanup_and_live_run_reports_counts(self):
        stale = self.touch(".latest.json.500.tmp", 7200)
        fresh = self.touch(".guardian_state.json.501.tmp", 30)
        project = self.root / "project"
        project.mkdir()
        observation = {"bridge": {}, "openchamber": {}, "logs": {}}
        args = argparse.Namespace(
            project_dir=str(project), state_dir=str(self.state_dir),
            dry_run=True)
        with mock.patch.object(
                self_heal, "_observe",
                return_value=([], observation, [])), \
             mock.patch.object(self_heal.time, "time", return_value=BASE):
            report = self_heal.run(args)
        self.assertTrue(stale.exists())
        self.assertEqual(report["tmp_cleanup"], {
            "removed": 0, "kept_recent": 0, "kept_current": 0,
            "failed": 0, "error": "",
        })

        args.dry_run = False
        with mock.patch.object(
                self_heal, "_observe",
                return_value=([], observation, [])), \
             mock.patch.object(self_heal.time, "time", return_value=BASE):
            report = self_heal.run(args)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())
        self.assertEqual(report["tmp_cleanup"], {
            "removed": 1, "kept_recent": 1, "kept_current": 0,
            "failed": 0, "error": "",
        })
        latest = json.loads((self.state_dir / "latest.json").read_text())
        self.assertEqual(latest["tmp_cleanup"], report["tmp_cleanup"])
        dumped = json.dumps(report, ensure_ascii=False)
        self.assertNotIn(".tmp", dumped)
        self.assertNotIn("guardian_state.json.501", dumped)


class StateWriteLivenessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "ops-state"
        self.state_dir.mkdir(parents=True)
        self.project = self.root / "project"
        self.project.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_atomic_write_default_skips_fsync_and_leaves_no_tmp(self):
        target = self.state_dir / "guardian_state.json"
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(self_heal.os, "fsync") as fsync:
            self_heal._atomic_write(target, '{"ok": true}\n')
        fsync.assert_not_called()
        self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')
        self.assertEqual(
            [entry.name for entry in self.state_dir.iterdir()],
            ["guardian_state.json"])

    def test_atomic_write_fsync_is_explicit_opt_in(self):
        target = self.state_dir / "latest.json"
        with mock.patch.dict(os.environ,
                             {self_heal.OPS_FSYNC_ENV: "1"}, clear=True), \
             mock.patch.object(self_heal.os, "fsync") as fsync:
            self_heal._atomic_write(target, '{"v": 1}\n')
        fsync.assert_called_once()
        self.assertEqual(target.read_text(encoding="utf-8"), '{"v": 1}\n')
        self.assertFalse(
            (self.state_dir / f".latest.json.{os.getpid()}.tmp").exists())

    def test_run_persists_state_before_latest_and_history(self):
        events = []
        original_atomic = self_heal._atomic_write
        original_open = Path.open

        def tracking_atomic(path, text):
            events.append(path.name)
            original_atomic(path, text)

        def tracking_open(path, *args, **kwargs):
            if path.name == "history.jsonl":
                events.append("history.jsonl")
            return original_open(path, *args, **kwargs)

        args = argparse.Namespace(
            project_dir=str(self.project), state_dir=str(self.state_dir),
            dry_run=False)
        observation = {"bridge": {}, "openchamber": {}, "logs": {}}
        with mock.patch.object(
                self_heal, "_observe",
                return_value=([], observation, [])), \
             mock.patch.object(self_heal.time, "time", return_value=BASE), \
             mock.patch.object(self_heal, "_atomic_write",
                               side_effect=tracking_atomic), \
             mock.patch.object(Path, "open", new=tracking_open):
            report = self_heal.run(args)
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(
            events, ["guardian_state.json", "latest.json", "history.jsonl"])
        for name in ("guardian_state.json", "latest.json", "history.jsonl"):
            self.assertTrue((self.state_dir / name).exists())
        dumped = json.dumps(report, ensure_ascii=False)
        self.assertNotIn(str(self.state_dir), dumped)
        self.assertNotIn(".tmp", dumped)

    def test_unit_timeout_and_oserror_degrade_safely(self):
        with mock.patch.object(
                self_heal, "_run",
                side_effect=subprocess.TimeoutExpired(["systemctl"], 4)):
            result = self_heal._unit("qq-bridge.service")
        self.assertFalse(result["active"])
        self.assertEqual(result["state"], "unavailable")
        self.assertEqual(result["error"], "systemctl_timeout")
        self.assertEqual(result["pid"], 0)

        with mock.patch.object(
                self_heal, "_run", side_effect=OSError("missing")):
            result = self_heal._unit("qq-bridge.service")
        self.assertFalse(result["active"])
        self.assertEqual(result["error"], "systemctl_unavailable")

    def test_scan_journal_timeout_and_oserror_return_zero_counts(self):
        zero = {key: 0 for key in self_heal.JOURNAL_PATTERNS}
        for exc in (
                subprocess.TimeoutExpired(["journalctl"], 4),
                OSError("missing")):
            with mock.patch.object(self_heal, "_run", side_effect=exc):
                counts = self_heal._scan_journal(BASE, {"last_run": BASE - 60})
            self.assertEqual(counts, zero)

    def test_repair_command_timeout_records_bounded_failure(self):
        state = self_heal._load_state(self.state_dir / "guardian_state.json")
        active_unit = {
            "service": "qq-bridge.service", "active": True,
            "state": "active", "substate": "running", "pid": 123,
            "uptime_s": 100.0, "restarts": 0, "error": "",
        }
        reset_ok = subprocess.CompletedProcess(["systemctl"], 0, "", "")
        timeout = subprocess.TimeoutExpired(["systemctl"], 30)
        with mock.patch.object(self_heal, "_unit", return_value=active_unit), \
             mock.patch.object(self_heal, "_root_systemctl",
                               side_effect=[reset_ok, timeout]), \
             mock.patch.object(self_heal, "_wait_healthy") as wait, \
             mock.patch.object(self_heal.time, "time", return_value=BASE):
            record = self_heal._repair(
                "qq-bridge", "http_unhealthy", self.project, state)
        wait.assert_not_called()
        self.assertTrue(record["executed"])
        self.assertFalse(record["ok"])
        self.assertEqual(record["rc"], -1)
        self.assertEqual(record["proof"], "command_timeout")
        self.assertEqual(state["repair_failures"]["qq-bridge"], 1)


class ProblemConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = self.root / "repo"
        self.project.mkdir()
        self.patches = self.root / "patches"
        self.patches.mkdir()
        self.problem = self.root / "Problem.md"
        self.git("init", "-b", "production")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        (self.project / "features.py").write_text(
            "def existing():\n"
            "    return 'baseline'\n"
            "def landed_feature_marker_one():\n"
            "    return 'landed-marker-one'\n"
            "def landed_feature_marker_two():\n"
            "    return 'landed-marker-two'\n",
            encoding="utf-8",
        )
        self.git("add", "features.py")
        self.git("commit", "-m", "feat: landed sample change (#12)")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.git("update-ref", "refs/remotes/origin/production", self.head)
        (self.patches / "landed.patch").write_text(
            "diff --git a/features.py b/features.py\n"
            "--- a/features.py\n"
            "+++ b/features.py\n"
            "@@ -1,2 +1,6 @@\n"
            "+def landed_feature_marker_one():\n"
            "+    return 'landed-marker-one'\n"
            "+def landed_feature_marker_two():\n"
            "+    return 'landed-marker-two'\n",
            encoding="utf-8",
        )
        (self.patches / "unmerged.patch").write_text(
            "diff --git a/features.py b/features.py\n"
            "--- a/features.py\n"
            "+++ b/features.py\n"
            "@@ -1,2 +1,5 @@\n"
            "+def missing_feature_marker_alpha():\n"
            "+    return 'missing-marker-alpha'\n"
            "+def missing_feature_marker_beta():\n"
            "+    return 'missing-marker-beta'\n",
            encoding="utf-8",
        )
        self.problem.write_text(
            "# QQ Bridge Problem.md\n\n"
            "### [x] fb-1001aa — SECRET_TITLE_SHOULD_NOT_LEAK\n"
            "- 状态: done\n"
            "- 验收/修复: 补丁 patches/landed.patch\n\n"
            "### [x] fb-1002bb — PR merge evidence\n"
            "- 状态: done\n"
            "- 验收/修复: 已通过 PR #12 合并\n\n"
            "### [x] fb-1003cc — SHA evidence\n"
            "- 状态: done\n"
            f"- 验收/修复: 合并为 `{self.head}`\n\n"
            "### [x] fb-1004dd — pending merge\n"
            "- 状态: done\n"
            "- 验收/修复: 补丁 patches/unmerged.patch\n\n"
            "### [x] fb-1005ee — missing patch file\n"
            "- 状态: done\n"
            "- 验收/修复: 补丁 patches/absent.patch\n\n"
            "### [x] fb-1006ff — no evidence tokens\n"
            "- 状态: done\n"
            "- 验收/修复: 只有文字说明\n\n"
            "### [ ] fb-1007aa — still open\n"
            "- 状态: open\n"
            "- 详情: 待处理\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.project), *args], text=True)

    def test_detects_unmerged_done_entries_and_accepts_landed(self):
        summary = autonomy_check.problem_consistency(
            self.problem, project=self.project, ref="origin/production",
            patches_dir=self.patches)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["total"], 6)
        self.assertEqual(summary["consistent"], 3)
        self.assertEqual(summary["gaps"], 3)
        self.assertEqual(summary["unmerged"], ["fb-1004dd"])
        self.assertEqual(summary["missing_patch"], ["fb-1005ee"])
        self.assertEqual(summary["unverified"], ["fb-1006ff"])
        dumped = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn("SECRET_TITLE_SHOULD_NOT_LEAK", dumped)
        self.assertNotIn("landed.patch", dumped)
        self.assertNotIn("unmerged.patch", dumped)
        self.assertNotIn(self.head, dumped)

    def test_missing_git_or_ref_is_reported_not_raised(self):
        no_git = self.root / "empty-project"
        no_git.mkdir()
        summary = autonomy_check.problem_consistency(
            self.problem, project=no_git, ref="origin/production",
            patches_dir=self.patches)
        self.assertFalse(summary["available"])
        self.assertEqual(summary["error"], "git_unavailable")
        summary = autonomy_check.problem_consistency(
            self.problem, project=self.project, ref="origin/nope",
            patches_dir=self.patches)
        self.assertFalse(summary["available"])
        self.assertEqual(summary["error"], "ref_unavailable")
        empty_problem = self.root / "Empty.md"
        empty_problem.write_text("# empty\n", encoding="utf-8")
        summary = autonomy_check.problem_consistency(
            empty_problem, project=no_git, ref="origin/production",
            patches_dir=self.patches)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["total"], 0)
        self.assertEqual(summary["gaps"], 0)

    def test_brief_exposes_consistency_gaps_without_raw_titles(self):
        ops = self.root / "ops"
        ops.mkdir()
        (ops / "latest.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(autonomy_check, "OPS", ops), \
             mock.patch.object(autonomy_check, "PROBLEM_FILE", self.problem), \
             mock.patch.object(autonomy_check, "PROJECT", self.project), \
             mock.patch.object(autonomy_check, "PATCHES", self.patches), \
             mock.patch.object(autonomy_check, "ROADMAP",
                               ops / "ROADMAP.md"), \
             mock.patch.object(autonomy_check, "BACKLOG",
                               ops / "BACKLOG.md"):
            brief = autonomy_check.build_brief("feature", 0.0, BASE, {})
        self.assertIn("Problem.md 完成项与 production 落地一致性", brief)
        self.assertIn('"unmerged": ["fb-1004dd"]', brief)
        self.assertIn('"missing_patch": ["fb-1005ee"]', brief)
        self.assertNotIn("SECRET_TITLE_SHOULD_NOT_LEAK", brief)
        self.assertNotIn("landed.patch", brief)


class FeedbackNotifyObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = self.root / "project"
        (self.project / "state").mkdir(parents=True)
        self.state_file = self.project / "state" / "feedback_notify.json"
        self.obs_state = self.root / "ops-state"
        self.obs_state.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write_state(self, payload):
        self.state_file.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_metrics_whitelists_counts_and_rejects_leak_fields(self):
        self.write_state({
            "notified": {"fb-leak": {"mode": "direct"}},
            "chat_sends": {"digest": [1.0]},
            "observability": {
                "updated_at": "2026-12-28T01:00:00+00:00",
                "updated_ts": 1000.5,
                "runs": 3,
                "target": "GROUPOIDLEAK001",
                "title": "敏感标题",
                "last": {
                    "messages_sent": 2,
                    "merged_messages": 1,
                    "merged_entries": 3,
                    "delayed_entries": 4,
                    "delayed_per_message": 1,
                    "delayed_rate_limit": 3,
                    "chats_sent": 2,
                    "chats_failed": 1,
                    "entries_sent": 3,
                    "entries_failed": 1,
                    "skipped_no_recipient": 2,
                    "target": "GROUPOIDLEAK001",
                    "title": "敏感标题",
                    "text": "消息正文",
                },
            },
        })
        metrics = self_heal._feedback_notify_metrics(self.project)
        self.assertTrue(metrics["available"])
        self.assertEqual(metrics["updated_at"],
                         "2026-12-28T01:00:00+00:00")
        self.assertEqual(metrics["updated_ts"], 1000.5)
        self.assertEqual(metrics["runs"], 3)
        self.assertEqual(set(metrics["last"]),
                         set(self_heal.FEEDBACK_NOTIFY_COUNTERS))
        self.assertEqual(metrics["last"]["merged_entries"], 3)
        self.assertEqual(metrics["last"]["delayed_rate_limit"], 3)
        self.assertEqual(metrics["last"]["chats_failed"], 1)
        dumped = json.dumps(metrics, ensure_ascii=False)
        self.assertNotIn("GROUPOIDLEAK001", dumped)
        self.assertNotIn("敏感标题", dumped)
        self.assertNotIn("消息正文", dumped)
        self.assertNotIn("fb-leak", dumped)

    def test_metrics_defaults_on_missing_corrupt_or_bad_timestamp(self):
        missing = self_heal._feedback_notify_metrics(self.project)
        self.assertFalse(missing["available"])
        self.assertEqual(missing["runs"], 0)
        self.assertTrue(all(v == 0 for v in missing["last"].values()))
        self.state_file.write_text("{bad json", encoding="utf-8")
        corrupt = self_heal._feedback_notify_metrics(self.project)
        self.assertFalse(corrupt["available"])
        self.write_state({"observability": {
            "updated_at": "GROUPOIDLEAK001",
            "runs": -2,
            "last": {
                "messages_sent": -1,
                "chats_sent": "bad",
                "delayed_entries": 10 ** 9,
            },
        }})
        metrics = self_heal._feedback_notify_metrics(self.project)
        self.assertTrue(metrics["available"])
        self.assertEqual(metrics["updated_at"], "")
        self.assertEqual(metrics["runs"], 0)
        self.assertEqual(metrics["last"]["messages_sent"], 0)
        self.assertEqual(metrics["last"]["chats_sent"], 0)
        self.assertEqual(metrics["last"]["delayed_entries"], 1_000_000)
        self.assertNotIn("GROUPOIDLEAK001",
                         json.dumps(metrics, ensure_ascii=False))

    def test_observe_and_brief_expose_redacted_feedback_notify(self):
        self.write_state({"observability": {
            "updated_at": "2026-12-28T01:00:00+00:00",
            "updated_ts": BASE,
            "runs": 2,
            "last": {
                "messages_sent": 1,
                "merged_messages": 1,
                "merged_entries": 2,
                "delayed_entries": 1,
                "delayed_per_message": 1,
                "chats_sent": 1,
                "entries_sent": 2,
                "target": "GROUPOIDLEAK001",
            },
        }})
        state = self_heal._load_state(self.obs_state / "missing.json")
        inactive = {"active": False, "state": "inactive", "pid": 0}
        with mock.patch.object(self_heal, "_unit", return_value=inactive), \
             mock.patch.object(self_heal, "_scan_journal",
                               return_value={"error": 0, "retry": 0}):
            _, observation, _ = self_heal._observe(
                self.project, state, BASE, self.obs_state)
        feedback = observation["feedback_notify"]
        self.assertTrue(feedback["available"])
        self.assertEqual(feedback["runs"], 2)
        self.assertEqual(feedback["last"]["merged_entries"], 2)
        self.assertEqual(feedback["last"]["delayed_per_message"], 1)
        fields = json.loads(autonomy_check.health_summary({
            "status": "healthy", "observed": observation,
        }))
        expected_last = {
            name: feedback["last"][name]
            for name in self_heal.FEEDBACK_NOTIFY_COUNTERS
        }
        self.assertEqual(fields["反馈通知观测"], {
            "available": True,
            "updated_at": "2026-12-28T01:00:00+00:00",
            "runs": 2,
            "last": expected_last,
        })
        summary = autonomy_check.health_summary({
            "observed": {"feedback_notify": {
                "available": True,
                "updated_at": "GROUPOIDLEAK001",
                "runs": 1,
                "last": {
                    "messages_sent": 4,
                    "delayed_entries": 2,
                    "target": "GROUPOIDLEAK001",
                    "title": "敏感标题",
                    "text": "消息正文",
                },
            }},
        })
        parsed = json.loads(summary)
        self.assertEqual(parsed["反馈通知观测"]["updated_at"], "")
        self.assertEqual(
            set(parsed["反馈通知观测"]["last"]),
            set(self_heal.FEEDBACK_NOTIFY_COUNTERS))
        self.assertEqual(parsed["反馈通知观测"]["last"]["messages_sent"], 4)
        self.assertEqual(parsed["反馈通知观测"]["last"]["delayed_entries"], 2)
        self.assertNotIn("GROUPOIDLEAK001", summary)
        self.assertNotIn("敏感标题", summary)
        self.assertNotIn("消息正文", summary)
        defaults = json.loads(autonomy_check.health_summary({}))
        self.assertEqual(
            set(defaults["反馈通知观测"]["last"]),
            set(self_heal.FEEDBACK_NOTIFY_COUNTERS))
        self.assertFalse(defaults["反馈通知观测"]["available"])


class ProbeObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = self.root / "project"
        (self.project / "state").mkdir(parents=True)
        self.obs_state = self.root / "ops-state"
        self.obs_state.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def state(self):
        return self_heal._load_state(self.obs_state / "missing.json")

    @staticmethod
    def heartbeat(counts, pid=100):
        return {"ts": BASE, "pid": pid, "probe_stats": counts}

    def test_probe_metrics_whitelists_clamps_and_defaults(self):
        defaults = self_heal._probe_metrics(None)
        self.assertFalse(defaults["available"])
        self.assertEqual(set(defaults["counts"]),
                         set(self_heal.PROBE_SOURCES))
        for source in self_heal.PROBE_SOURCES:
            self.assertEqual(set(defaults["counts"][source]),
                             set(self_heal.PROBE_CATEGORIES))
            self.assertTrue(all(
                value == 0
                for value in defaults["counts"][source].values()))
        self.assertFalse(self_heal._probe_metrics(
            {"probe_stats": "bad"})["available"])
        metrics = self_heal._probe_metrics(self.heartbeat({
            "bot_role": {
                "ok": 2,
                "permission_denied": 3,
                "http_5xx": "bad",
                "target": "GROUPOIDLEAK001",
                "raw_path": "SECRET-RAW-PATH",
            },
            "member_info": {
                "ok": -1,
                "timeout": -7,
                "permission_denied": 10 ** 9,
                "title": "敏感标题",
            },
            "extra_source": {"permission_denied": 99},
        }))
        self.assertTrue(metrics["available"])
        self.assertEqual(set(metrics["counts"]),
                         set(self_heal.PROBE_SOURCES))
        self.assertEqual(metrics["counts"]["bot_role"]["ok"], 2)
        self.assertEqual(
            metrics["counts"]["bot_role"]["permission_denied"], 3)
        self.assertEqual(metrics["counts"]["bot_role"]["http_5xx"], 0)
        self.assertEqual(metrics["counts"]["member_info"]["ok"], 0)
        self.assertEqual(metrics["counts"]["member_info"]["timeout"], 0)
        self.assertEqual(
            metrics["counts"]["member_info"]["permission_denied"],
            1_000_000)
        dumped = json.dumps(metrics, ensure_ascii=False)
        for leaked in ("GROUPOIDLEAK001", "SECRET-RAW-PATH",
                       "敏感标题", "extra_source"):
            self.assertNotIn(leaked, dumped)

    def test_window_delta_alerts_once_and_recovers(self):
        state = self.state()
        metrics, notices = self_heal._update_probe_window(
            state, self.heartbeat({
                "bot_role": {"ok": 1},
                "member_info": {},
            }), BASE)
        self.assertEqual(notices, [])
        self.assertTrue(metrics["available"])
        self.assertEqual(metrics["events"], 0)
        self.assertFalse(metrics["alerted"])

        metrics, notices = self_heal._update_probe_window(
            state, self.heartbeat({
                "bot_role": {"ok": 1},
                "member_info": {"permission_denied": 4},
            }), BASE + 30)
        self.assertEqual(notices, [])
        self.assertEqual(metrics["events"], 4)
        self.assertEqual(metrics["window_counts"]["permission_denied"], 4)
        self.assertFalse(metrics["alerted"])

        heartbeat = self.heartbeat({
            "bot_role": {"ok": 1},
            "member_info": {"permission_denied": 5},
        })
        metrics, notices = self_heal._update_probe_window(
            state, heartbeat, BASE + 60)
        self.assertEqual([(n["type"], n["category"], n["count"],
                           n["threshold"]) for n in notices],
                         [("probe_frequency", "permission_denied",
                           5, self_heal.PROBE_ALERT_THRESHOLD)])
        self.assertTrue(metrics["alerted"])
        self.assertEqual(metrics["window_counts"]["permission_denied"], 5)
        # Persistent failure is deduplicated.
        heartbeat = self.heartbeat({
            "bot_role": {"ok": 1},
            "member_info": {"permission_denied": 6},
        })
        metrics, notices = self_heal._update_probe_window(
            state, heartbeat, BASE + 120)
        self.assertEqual(notices, [])
        self.assertTrue(metrics["alerted"])
        # Window expiry emits one recovery notice.
        metrics, notices = self_heal._update_probe_window(
            state, heartbeat,
            BASE + 121 + self_heal.PROBE_WINDOW_SECONDS)
        self.assertEqual([(n["type"], n["category"]) for n in notices],
                         [("probe_recovered", "permission_denied")])
        self.assertFalse(metrics["alerted"])
        self.assertEqual(metrics["window_counts"]["permission_denied"], 0)
        # A later spike alerts again.
        heartbeat = self.heartbeat({
            "bot_role": {"ok": 1},
            "member_info": {"permission_denied": 11},
        })
        metrics, notices = self_heal._update_probe_window(
            state, heartbeat,
            BASE + 120 + self_heal.PROBE_WINDOW_SECONDS + 30)
        self.assertEqual([n["type"] for n in notices],
                         ["probe_frequency"])
        self.assertTrue(metrics["alerted"])

    def test_pid_change_and_counter_regression_reset_baseline(self):
        state = self.state()
        self_heal._update_probe_window(
            state, self.heartbeat({
                "bot_role": {},
                "member_info": {"permission_denied": 10},
            }, pid=100), BASE)
        metrics, notices = self_heal._update_probe_window(
            state, self.heartbeat({
                "bot_role": {},
                "member_info": {"permission_denied": 0},
            }, pid=101), BASE + 30)
        self.assertEqual(notices, [])
        self.assertEqual(metrics["events"], 0)
        self.assertEqual(metrics["window_counts"]["permission_denied"], 0)
        self.assertEqual(state["probe_window"]["last_pid"], 101)

        self_heal._update_probe_window(
            state, self.heartbeat({
                "bot_role": {},
                "member_info": {"permission_denied": 4},
            }, pid=101), BASE + 60)
        metrics, notices = self_heal._update_probe_window(
            state, self.heartbeat({
                "bot_role": {},
                "member_info": {"permission_denied": 2},
            }, pid=101), BASE + 90)
        self.assertEqual(notices, [])
        self.assertEqual(metrics["events"], 4)
        self.assertEqual(metrics["window_counts"]["permission_denied"], 4)
        self.assertEqual(
            state["probe_window"]["last_totals"]["member_info"][
                "permission_denied"], 2)
        metrics, _ = self_heal._update_probe_window(
            state, self.heartbeat({
                "bot_role": {},
                "member_info": {"permission_denied": 7},
            }, pid=101), BASE + 120)
        self.assertEqual(metrics["window_counts"]["permission_denied"], 9)

    def test_observe_and_brief_expose_redacted_probes(self):
        heartbeat_path = self.project / "state" / "heartbeat.json"

        def write_heartbeat(member_permission):
            heartbeat = self.heartbeat({
                "bot_role": {
                    "ok": 1,
                    "target": "GROUPOIDLEAK001",
                },
                "member_info": {
                    "permission_denied": member_permission,
                    "message": "敏感消息正文",
                },
            }, pid=4321)
            heartbeat["ts"] = BASE
            heartbeat_path.write_text(
                json.dumps(heartbeat, ensure_ascii=False),
                encoding="utf-8")

        bridge_unit = {
            "service": "qq-bridge.service", "active": True,
            "state": "active", "pid": 4321, "uptime_s": 1200,
        }
        chamber_inactive = {
            "active": False, "state": "inactive", "pid": 0,
        }

        def units(name):
            return bridge_unit if name == "qq-bridge.service" \
                else chamber_inactive

        write_heartbeat(0)
        state = self.state()
        with mock.patch.object(self_heal, "_unit", side_effect=units), \
                mock.patch.object(
                    self_heal, "_port_for", return_value=8000), \
                mock.patch.object(
                    self_heal, "_probe_http",
                    return_value={"ok": True, "attempts": 1,
                                  "error": ""}), \
                mock.patch.object(
                    self_heal, "_scan_journal",
                    return_value={"error": 0, "retry": 0}):
            _, observation, _ = self_heal._observe(
                self.project, state, BASE, self.obs_state)
            self.assertTrue(observation["probes"]["available"])
            self.assertFalse(observation["probes"]["alerted"])
            write_heartbeat(5)
            _, observation, warnings = self_heal._observe(
                self.project, state, BASE + 60, self.obs_state)
        self.assertTrue(observation["probes"]["alerted"])
        self.assertEqual(
            observation["probes"]["window_counts"]["permission_denied"], 5)
        self.assertTrue(any(
            "预期权限探测失败告警" in warning for warning in warnings))
        dumped = json.dumps(observation, ensure_ascii=False)
        for leaked in ("GROUPOIDLEAK001", "敏感消息正文"):
            self.assertNotIn(leaked, dumped)
        fields = json.loads(autonomy_check.health_summary({
            "status": "healthy", "observed": observation,
        }))
        probe_brief = fields["预期权限探测"]
        self.assertTrue(probe_brief["available"])
        self.assertTrue(probe_brief["alerted"])
        self.assertEqual(probe_brief["window_seconds"], 900)
        self.assertEqual(probe_brief["threshold"], 5)
        self.assertEqual(probe_brief["events"], 5)
        self.assertEqual(
            probe_brief["counts"]["bot_role"]["ok"], 1)
        self.assertEqual(
            probe_brief["counts"]["member_info"]["permission_denied"], 5)
        self.assertEqual(
            probe_brief["window_counts"]["permission_denied"], 5)
        summary = autonomy_check.health_summary({
            "observed": {"probes": {
                "available": True,
                "alerted": True,
                "window_seconds": -5,
                "threshold": 10 ** 9,
                "events": "bad",
                "counts": {
                    "bot_role": {
                        "ok": 4,
                        "permission_denied": 10 ** 9,
                        "target": "GROUPOIDLEAK001",
                    },
                    "extra": {"ok": 9},
                },
                "window_counts": {
                    "http_5xx": -1,
                    "timeout": 3,
                    "bogus": 8,
                },
            }},
        })
        parsed = json.loads(summary)
        probe_summary = parsed["预期权限探测"]
        self.assertEqual(probe_summary["window_seconds"], 0)
        self.assertEqual(probe_summary["threshold"], 1_000_000)
        self.assertEqual(probe_summary["events"], 0)
        self.assertEqual(
            probe_summary["counts"]["bot_role"]["ok"], 4)
        self.assertEqual(
            probe_summary["counts"]["bot_role"]["permission_denied"],
            1_000_000)
        self.assertEqual(
            probe_summary["counts"]["member_info"]["ok"], 0)
        self.assertEqual(probe_summary["window_counts"]["http_5xx"], 0)
        self.assertEqual(probe_summary["window_counts"]["timeout"], 3)
        self.assertNotIn("GROUPOIDLEAK001", summary)
        self.assertNotIn("bogus", summary)
        self.assertNotIn("extra", summary)
        defaults = json.loads(autonomy_check.health_summary({}))
        self.assertFalse(defaults["预期权限探测"]["available"])
        self.assertFalse(defaults["预期权限探测"]["alerted"])
        self.assertEqual(
            set(defaults["预期权限探测"]["counts"]),
            set(self_heal.PROBE_SOURCES))
        self.assertEqual(
            set(defaults["预期权限探测"]["window_counts"]),
            set(self_heal.PROBE_CATEGORIES))


class HealthTrendTests(unittest.TestCase):
    def state(self):
        return self_heal._load_state(
            Path(tempfile.gettempdir()) / "nonexistent-trend-state.json")

    def test_healthy_sequence_metrics(self):
        state = self.state()
        metrics, notices = self_heal._update_health_trend(
            state, "healthy", BASE)
        self.assertEqual(notices, [])
        self.assertEqual(metrics["runs"], 1)
        self.assertEqual(metrics["healthy"], 1)
        self.assertEqual(metrics["abnormal"], 0)
        self.assertEqual(metrics["last_gap_s"], 0.0)
        self.assertFalse(metrics["alerted"])
        metrics, notices = self_heal._update_health_trend(
            state, "repaired", BASE + 60)
        self.assertEqual(notices, [])
        self.assertEqual(metrics["runs"], 2)
        self.assertEqual(metrics["healthy"], 1)
        self.assertEqual(metrics["repaired"], 1)
        self.assertEqual(metrics["abnormal"], 1)
        self.assertEqual(metrics["consecutive_abnormal"], 1)
        self.assertEqual(metrics["abnormal_episodes"], 1)
        self.assertEqual(metrics["last_gap_s"], 60.0)
        metrics, notices = self_heal._update_health_trend(
            state, "healthy", BASE + 120)
        self.assertEqual(notices, [])
        self.assertEqual(metrics["runs"], 3)
        self.assertEqual(metrics["consecutive_abnormal"], 0)
        self.assertEqual(metrics["abnormal_episodes"], 1)
        self.assertEqual(metrics["max_gap_s"], 60.0)

    def test_sustained_abnormal_alerts_once_and_recovers(self):
        state = self.state()
        for index in range(2):
            _, notices = self_heal._update_health_trend(
                state, "degraded", BASE + index * 60)
            self.assertEqual(notices, [])
        metrics, notices = self_heal._update_health_trend(
            state, "degraded", BASE + 120)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["type"], "trend_degraded")
        self.assertEqual(notices[0]["consecutive"], 3)
        self.assertEqual(notices[0]["episodes"], 1)
        self.assertTrue(metrics["degraded_alerted"])
        self.assertTrue(metrics["alerted"])
        metrics, notices = self_heal._update_health_trend(
            state, "repair_failed", BASE + 180)
        self.assertEqual(notices, [])
        self.assertEqual(metrics["consecutive_abnormal"], 4)
        self.assertTrue(metrics["alerted"])
        metrics, notices = self_heal._update_health_trend(
            state, "healthy", BASE + 240)
        self.assertEqual(
            [notice["type"] for notice in notices], ["trend_recovered"])
        self.assertFalse(metrics["degraded_alerted"])
        self.assertFalse(metrics["alerted"])
        self.assertEqual(metrics["consecutive_abnormal"], 0)
        self.assertEqual(metrics["abnormal_episodes"], 1)
        metrics, notices = self_heal._update_health_trend(
            state, "healthy", BASE + 300)
        self.assertEqual(notices, [])
        self.assertFalse(metrics["alerted"])

    def test_flapping_alerts_once_and_recovers_after_window_slides(self):
        state = self.state()
        sequence = ["degraded", "healthy", "degraded", "healthy", "degraded"]
        notices_seen = []
        for index, status in enumerate(sequence):
            _, notices = self_heal._update_health_trend(
                state, status, BASE + index * 60)
            notices_seen.extend(notices)
        self.assertEqual(len(notices_seen), 1)
        self.assertEqual(notices_seen[0]["type"], "trend_degraded")
        self.assertEqual(notices_seen[0]["consecutive"], 1)
        self.assertEqual(notices_seen[0]["episodes"], 3)
        _, notices = self_heal._update_health_trend(
            state, "healthy", BASE + 300)
        self.assertEqual(notices, [])
        recovery_at = None
        for offset in range(360, 1200, 60):
            _, notices = self_heal._update_health_trend(
                state, "healthy", BASE + offset)
            if notices:
                self.assertEqual(
                    [notice["type"] for notice in notices],
                    ["trend_recovered"])
                recovery_at = offset
        self.assertEqual(recovery_at, 960)
        notices = []
        for index, status in enumerate(
                ["degraded", "healthy", "degraded", "healthy", "degraded"]):
            _, batch = self_heal._update_health_trend(
                state, status, BASE + 1200 + index * 60)
            notices.extend(batch)
        self.assertEqual(
            [notice["type"] for notice in notices], ["trend_degraded"])
        self.assertEqual(notices[0]["episodes"], 3)

    def test_gap_alerts_once_and_recovers(self):
        state = self.state()
        _, notices = self_heal._update_health_trend(
            state, "healthy", BASE)
        self.assertEqual(notices, [])
        metrics, notices = self_heal._update_health_trend(
            state, "healthy", BASE + 160)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["type"], "trend_gap")
        self.assertEqual(notices[0]["gap_s"], 160.0)
        self.assertEqual(notices[0]["missed_runs"], 1)
        self.assertEqual(metrics["last_gap_s"], 160.0)
        self.assertEqual(metrics["missed_runs"], 1)
        self.assertTrue(metrics["gap_alerted"])
        self.assertTrue(metrics["alerted"])
        metrics, notices = self_heal._update_health_trend(
            state, "healthy", BASE + 220)
        self.assertEqual(
            [notice["type"] for notice in notices], ["trend_gap_recovered"])
        self.assertFalse(metrics["gap_alerted"])
        self.assertFalse(metrics["alerted"])
        metrics, notices = self_heal._update_health_trend(
            state, "healthy", BASE + 400)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["type"], "trend_gap")
        self.assertEqual(notices[0]["gap_s"], 180.0)
        self.assertEqual(notices[0]["missed_runs"], 2)
        self.assertTrue(metrics["gap_alerted"])

    def test_state_whitelist_normalization_and_dry_run(self):
        state = {
            "health_trend": {
                "entries": [
                    "bad",
                    {"at": "bad", "status": "healthy"},
                    {"at": True, "status": "healthy"},
                    {"at": float("nan"), "status": "healthy"},
                    {"at": BASE - 60, "status": "repaired",
                     "raw": "SECRET-RAW-LOG-LINE"},
                    {"at": BASE, "status": "healthy",
                     "note": "SENTINEL-USER-001"},
                    {"at": BASE - 120, "status": "custom_secret"},
                    {"at": BASE + 60, "status": "degraded"},
                    {"at": BASE + 500, "status": "healthy"},
                ],
                "last_at": "bad",
                "degraded_alerted": "yes",
                "gap_alerted": 1,
                "leaked": "SENTINEL-TOP-LEVEL",
            },
        }
        metrics, notices = self_heal._update_health_trend(
            state, "healthy", BASE + 120)
        self.assertEqual(notices, [])
        self.assertFalse(metrics["alerted"])
        trend = state["health_trend"]
        self.assertEqual(
            set(trend),
            {"entries", "last_at", "degraded_alerted", "gap_alerted"})
        self.assertEqual(
            [entry["status"] for entry in trend["entries"]],
            ["repaired", "healthy", "degraded", "healthy"])
        for entry in trend["entries"]:
            self.assertEqual(set(entry), {"at", "status"})
        self.assertFalse(trend["degraded_alerted"])
        self.assertFalse(trend["gap_alerted"])
        self.assertEqual(trend["last_at"], BASE + 120)
        dumped = json.dumps(state, ensure_ascii=False)
        for sentinel in ("SECRET-RAW-LOG-LINE", "SENTINEL-USER-001",
                         "SENTINEL-TOP-LEVEL", "custom_secret"):
            self.assertNotIn(sentinel, dumped)
        before = json.dumps(state, sort_keys=True)
        snapshot, notices = self_heal._update_health_trend(
            state, "degraded", BASE + 180, dry_run=True)
        self.assertEqual(notices, [])
        self.assertEqual(snapshot["runs"], 4)
        self.assertEqual(json.dumps(state, sort_keys=True), before)

    def test_run_emits_deduped_trend_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            state_dir = root / "ops-state"
            state_dir.mkdir()
            args = argparse.Namespace(
                project_dir=str(project), state_dir=str(state_dir),
                dry_run=False)
            issue = {
                "service": "qq-bridge", "code": "bridge_http_down",
                "severity": "critical", "repairable": False, "detail": "",
            }
            reports = []
            for offset in (0, 60, 120, 180):
                observation = {
                    "bridge": {}, "openchamber": {}, "logs": {},
                }
                with mock.patch.object(
                        self_heal, "_observe",
                        return_value=([issue], observation, [])), \
                     mock.patch.object(
                        self_heal.time, "time",
                        return_value=BASE + offset):
                    reports.append(self_heal.run(args))
            trend_warnings = [
                warning for report in reports
                for warning in report["warnings"]
                if warning.startswith("健康趋势告警")
            ]
            self.assertEqual(len(trend_warnings), 1)
            self.assertIn("连续 3 次", trend_warnings[0])
            self.assertIn("异常片段 1 段", trend_warnings[0])
            latest = json.loads(
                (state_dir / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(latest["observed"]["trend"]["runs"], 4)
            self.assertEqual(
                latest["observed"]["trend"]["consecutive_abnormal"], 4)
            self.assertTrue(latest["observed"]["trend"]["alerted"])

    def test_autonomy_summary_whitelists_health_trend(self):
        expected_keys = {
            "window_seconds", "runs", "healthy", "repaired", "degraded",
            "repair_failed", "abnormal", "consecutive_abnormal",
            "abnormal_episodes", "missed_runs", "max_gap_s", "last_gap_s",
            "degraded_alerted", "gap_alerted", "alerted",
        }
        defaults = json.loads(
            autonomy_check.health_summary({}))["健康趋势"]
        self.assertEqual(set(defaults), expected_keys)
        for key in expected_keys:
            if key in ("max_gap_s", "last_gap_s"):
                self.assertEqual(defaults[key], 0.0)
            elif key in ("degraded_alerted", "gap_alerted", "alerted"):
                self.assertFalse(defaults[key])
            else:
                self.assertEqual(defaults[key], 0)
        payload = {"observed": {"trend": {
            "window_seconds": 900, "runs": 5, "healthy": 2, "repaired": 1,
            "degraded": 1, "repair_failed": 1, "abnormal": 3,
            "consecutive_abnormal": 2, "abnormal_episodes": 2,
            "missed_runs": 1, "max_gap_s": 160.5, "last_gap_s": 60.0,
            "degraded_alerted": True, "gap_alerted": True, "alerted": True,
            "extra": "SENTINEL-USER-001", "note": "敏感消息正文",
            "raw_log": "SECRET-RAW-LOG-LINE",
        }}}
        summary = autonomy_check.health_summary(payload)
        parsed = json.loads(summary)["健康趋势"]
        self.assertEqual(set(parsed), expected_keys)
        self.assertEqual(parsed["runs"], 5)
        self.assertEqual(parsed["abnormal"], 3)
        self.assertEqual(parsed["max_gap_s"], 160.5)
        self.assertTrue(parsed["alerted"])
        for leaked in ("SENTINEL-USER-001", "敏感消息正文",
                       "SECRET-RAW-LOG-LINE", "raw_log"):
            self.assertNotIn(leaked, summary)
        injected = {"observed": {"trend": {
            "window_seconds": 900, "runs": -5, "healthy": "bad",
            "repaired": True, "degraded": 10 ** 9,
            "max_gap_s": 10 ** 9, "last_gap_s": float("nan"),
            "degraded_alerted": 1, "gap_alerted": 0, "alerted": "yes",
            "extra": "ignored",
        }}}
        parsed = json.loads(
            autonomy_check.health_summary(injected))["健康趋势"]
        self.assertEqual(parsed["window_seconds"], 900)
        self.assertEqual(parsed["runs"], 0)
        self.assertEqual(parsed["healthy"], 0)
        self.assertEqual(parsed["repaired"], 0)
        self.assertEqual(parsed["degraded"], 1_000_000)
        self.assertEqual(parsed["max_gap_s"], 86400.0)
        self.assertEqual(parsed["last_gap_s"], 0.0)
        self.assertFalse(parsed["degraded_alerted"])
        self.assertFalse(parsed["gap_alerted"])
        self.assertFalse(parsed["alerted"])


class HealthSummarySanitizationTests(unittest.TestCase):
    def test_whitelists_plugin_vision_and_log_counts(self):
        payload = {
            "status": "healthy",
            "at": BASE,
            "observed": {
                "bridge": {}, "openchamber": {},
                "logs": {
                    "files": {
                        "api_error": True,
                        "critical": 2,
                        "gateway": -1,
                        "queue_corrupt": 10 ** 9,
                        "send_failure": "bad",
                        "traceback": 1,
                        "extra": "SENTINEL_SECRET",
                    },
                    "journal": {
                        "error": 3,
                        "retry": 2,
                        "extra": "SENTINEL_SECRET",
                    },
                    "web_search": {},
                    "plugins": {
                        "events": "bad",
                        "categories": {
                            "manifest_invalid": 4,
                            "incompatible": "bad",
                            "import_failed": True,
                            "register_failed": -2,
                            "other": 10 ** 9,
                            "bogus": 9,
                            "SENTINEL_SECRET": 1,
                        },
                        "failed_plugins": [
                            "vision", "../../secret", "SECRET_PLUGIN",
                            "idx-1", "vision", "bad name", 123,
                            "idx-1234567",
                        ],
                        "alerted": "yes",
                    },
                    "vision": {
                        "events": 10 ** 9,
                        "categories": {
                            "timeout": 2,
                            "http_4xx": "bad",
                            "other": True,
                            "bogus": 7,
                            "SENTINEL_SECRET": 1,
                        },
                        "alerted": 1,
                    },
                },
            },
        }
        summary = autonomy_check.health_summary(payload)
        fields = json.loads(summary)
        self.assertEqual(fields["日志计数"], {
            "api_error": 0,
            "critical": 2,
            "gateway": 0,
            "queue_corrupt": 1_000_000,
            "send_failure": 0,
            "traceback": 1,
        })
        self.assertEqual(fields["journal计数"], {"error": 3, "retry": 2})
        self.assertEqual(fields["插件失败窗口"], {
            "events": 0,
            "categories": {
                "manifest_invalid": 4,
                "incompatible": 0,
                "import_failed": 0,
                "register_failed": 0,
                "other": 1_000_000,
            },
            "failed_plugins": ["vision", "idx-1"],
            "alerted": False,
        })
        self.assertEqual(fields["视觉接口窗口"], {
            "events": 1_000_000,
            "categories": {
                "http_4xx": 0,
                "http_5xx": 0,
                "timeout": 2,
                "invalid_json": 0,
                "bad_structure": 0,
                "empty_result": 0,
                "low_quality": 0,
                "connection": 0,
                "other": 0,
            },
            "alerted": False,
        })
        for leaked in ("SENTINEL_SECRET", "../../secret", "SECRET_PLUGIN",
                       "bad name", "bogus", "extra"):
            self.assertNotIn(leaked, summary)

    def test_injected_work_orders_issues_and_malformed_ints_do_not_leak(self):
        payload = {
            "status": "healthy\nSENTINEL_SECRET",
            "at": "not-a-number",
            "observed": {
                "bridge": {
                    "mode": "online\nSENTINEL_SECRET",
                    "http_ok": "yes",
                    "gateway_ready": 1,
                    "heartbeat_age_s": "bad",
                    "gateway_down_s": "bad",
                },
                "openchamber": {"http_ok": 1},
                "logs": {
                    "web_search": {
                        "calls": "bad",
                        "full_failures": -3,
                        "failed_sources": ["moegirl", "evil"],
                        "alerted": "yes",
                    },
                    "plugins": {}, "vision": {},
                },
                "feedback_notify": {
                    "available": "yes",
                    "runs": True,
                    "last": {"messages_sent": True},
                },
                "probes": {
                    "available": 1,
                    "alerted": "yes",
                    "window_seconds": "bad",
                    "threshold": 10 ** 9,
                    "events": -1,
                    "counts": {
                        "bot_role": {
                            "ok": True,
                            "permission_denied": "bad",
                        },
                    },
                    "window_counts": {"timeout": float("nan")},
                },
                "trend": {"runs": True, "window_seconds": "bad"},
            },
            "work_order_summary": {
                "counts": {
                    "open": "bad",
                    "pending_resolution": -1,
                    "resolved": 10 ** 9,
                },
                "unresolved": "bad",
                "unresolved_signatures": [
                    "qq-bridge:runtime_traceback",
                    "secret:leak",
                    "qq-bridge:runtime_traceback",
                    "../evil:code",
                    {"x": 1},
                    "ollama:model_missing",
                    5,
                ],
                "file": {
                    "rotated": 1,
                    "rotation_count": "bad",
                    "index_signatures": True,
                    "archive_present": "false",
                    "path": "/secret/path",
                },
            },
            "issues": [
                {"service": "qq-bridge", "code": "runtime_traceback"},
                {"service": "qq-bridge", "code": "bad code\nSENTINEL_SECRET"},
                {"service": "secret", "code": "leak"},
                "raw",
            ],
            "warnings": [
                {"code": "fixed_warning"},
                "line1\nline2" + "x" * 200,
                123,
            ],
            "actions": "not-a-list",
        }
        summary = autonomy_check.health_summary(payload)
        fields = json.loads(summary)
        self.assertEqual(fields["守护状态"], "unknown")
        self.assertEqual(fields["守护报告时间"], "从未")
        self.assertEqual(fields["桥模式"], "unknown")
        self.assertFalse(fields["桥HTTP正常"])
        self.assertEqual(fields["心跳年龄秒"], 0.0)
        self.assertFalse(fields["网关就绪"])
        self.assertEqual(fields["网关断开秒"], 0)
        self.assertFalse(fields["OpenChamber HTTP正常"])
        self.assertEqual(fields["搜索源窗口"]["calls"], 0)
        self.assertEqual(fields["搜索源窗口"]["full_failures"], 0)
        self.assertEqual(
            fields["搜索源窗口"]["failed_sources"], ["moegirl"])
        self.assertFalse(fields["搜索源窗口"]["alerted"])
        self.assertTrue(
            all(value == 0
                for value in fields["反馈通知观测"]["last"].values()))
        self.assertFalse(fields["反馈通知观测"]["available"])
        self.assertEqual(fields["预期权限探测"]["threshold"], 1_000_000)
        self.assertEqual(fields["预期权限探测"]["events"], 0)
        self.assertFalse(fields["预期权限探测"]["available"])
        self.assertFalse(fields["预期权限探测"]["alerted"])
        self.assertEqual(
            fields["预期权限探测"]["window_counts"]["timeout"], 0)
        self.assertEqual(fields["健康趋势"]["window_seconds"], 0)
        self.assertEqual(fields["健康趋势"]["runs"], 0)
        self.assertEqual(fields["未闭环问题"], [
            "qq-bridge:runtime_traceback",
        ])
        self.assertEqual(fields["工单状态"], {
            "open": 0,
            "pending_resolution": 0,
            "resolved": 1_000_000,
            "unresolved": 0,
            "unresolved_signatures": [
                "qq-bridge:runtime_traceback",
            ],
            "file": {
                "rotated": False,
                "rotation_count": 0,
                "index_signatures": 0,
                "archive_present": False,
            },
        })
        self.assertEqual(fields["本次自动修补数"], 0)
        self.assertEqual(len(fields["警告"]), 2)
        self.assertEqual(fields["警告"][0], "fixed_warning")
        self.assertTrue(fields["警告"][1].startswith("line1 line2"))
        self.assertLessEqual(len(fields["警告"][1]), 160)
        self.assertNotIn("\n", summary)
        for leaked in ("SENTINEL_SECRET", "secret:leak", "../evil:code",
                       "/secret/path", "raw"):
            self.assertNotIn(leaked, summary)

    def test_build_brief_whitelists_deploy_state_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ops = root / "ops"
            ops.mkdir()
            project = root / "project"
            project.mkdir()
            problem = root / "Problem.md"
            problem.write_text("# empty\n", encoding="utf-8")
            (ops / "latest.json").write_text("{}", encoding="utf-8")
            (ops / "deploy_state.json").write_text(json.dumps({
                "last_result": "idle\nSENTINEL_SECRET",
                "deployed_sha": "abcdef1234567890\nSENTINEL_SECRET",
                "previous_sha": "0123456789abcdef",
                "blocked_sha": "SENTINEL_SECRET",
                "last_error": "line1\nSENTINEL_SECRET",
                "rollback_healthy": "yes",
                "consecutive_fetch_failures": "bad",
                "fetch_alert": {
                    "state": "ok\nSENTINEL_SECRET",
                    "failures": 10 ** 9,
                    "threshold": "bad",
                    "error_kind": "timeout\nSENTINEL_SECRET",
                    "alerted_at": "bad",
                    "recovered_at": BASE,
                },
                "ops_sync": {
                    "state": "synced\nSENTINEL_SECRET",
                    "changed": True,
                    "files": "bad",
                    "drift_detected": "yes",
                    "source_digest": "abcd\nSENTINEL_SECRET",
                    "installed_digest": "abcdef",
                    "verified": 1,
                    "mode_ok": "true",
                    "error": "err\nSENTINEL_SECRET",
                },
                "git_config": {
                    "global_lock": 1,
                    "local_lock": "yes",
                    "lock_age_s": "bad",
                    "git_process_active": "no",
                    "global_entries": 10 ** 9,
                    "local_entries": "bad",
                    "global_has_github": 1,
                    "local_has_github": "true",
                    "matches_edge_cache": "yes",
                    "edge_cache_entries": 10 ** 9,
                    "edge_cache_age_s": "bad",
                    "recommended_action": "rm -rf /\nSENTINEL_SECRET",
                    "warnings": [
                        "stale_global_gitconfig_lock",
                        "unknown_warning",
                        "stale_global_gitconfig_lock",
                        {"code": "SENTINEL_SECRET"},
                    ],
                },
            }), encoding="utf-8")
            with mock.patch.object(autonomy_check, "OPS", ops), \
                 mock.patch.object(autonomy_check, "PROBLEM_FILE", problem), \
                 mock.patch.object(autonomy_check, "PROJECT", project), \
                 mock.patch.object(autonomy_check, "PATCHES",
                                   root / "patches"), \
                 mock.patch.object(autonomy_check, "ROADMAP",
                                   ops / "ROADMAP.md"), \
                 mock.patch.object(autonomy_check, "BACKLOG",
                                   ops / "BACKLOG.md"):
                brief = autonomy_check.build_brief(
                    "feature", 0.0, BASE, {})
        line = next(
            item for item in brief.splitlines()
            if item.startswith("- 自动部署状态："))
        deploy = json.loads(line.split("- 自动部署状态：", 1)[1])
        self.assertIsNone(deploy["last_result"])
        self.assertEqual(deploy["deployed_sha"], "")
        self.assertEqual(deploy["previous_sha"], "0123456789ab")
        self.assertEqual(deploy["blocked_sha"], "")
        self.assertEqual(deploy["last_error"], "line1 SENTINEL_SECRET")
        self.assertIsNone(deploy["rollback_healthy"])
        self.assertEqual(deploy["consecutive_fetch_failures"], 0)
        self.assertIsNone(deploy["fetch_alert"]["state"])
        self.assertEqual(deploy["fetch_alert"]["failures"], 1_000_000)
        self.assertEqual(deploy["fetch_alert"]["threshold"], 0)
        self.assertIsNone(deploy["fetch_alert"]["error_kind"])
        self.assertIsNone(deploy["fetch_alert"]["alerted_at"])
        self.assertEqual(deploy["fetch_alert"]["recovered_at"], BASE)
        ops_sync = deploy["ops_sync"]
        self.assertIsNone(ops_sync["state"])
        self.assertEqual(ops_sync["changed"], 0)
        self.assertEqual(ops_sync["files"], 0)
        self.assertFalse(ops_sync["drift_detected"])
        self.assertEqual(ops_sync["source_digest"], "")
        self.assertEqual(ops_sync["installed_digest"], "abcdef")
        self.assertFalse(ops_sync["verified"])
        self.assertFalse(ops_sync["mode_ok"])
        self.assertEqual(ops_sync["error"], "err SENTINEL_SECRET")
        git_config = deploy["git_config"]
        self.assertFalse(git_config["global_lock"])
        self.assertFalse(git_config["local_lock"])
        self.assertEqual(git_config["lock_age_s"], 0.0)
        self.assertFalse(git_config["git_process_active"])
        self.assertEqual(git_config["global_entries"], 1_000_000)
        self.assertEqual(git_config["local_entries"], 0)
        self.assertFalse(git_config["global_has_github"])
        self.assertFalse(git_config["local_has_github"])
        self.assertIsNone(git_config["matches_edge_cache"])
        self.assertEqual(git_config["edge_cache_entries"], 1_000_000)
        self.assertEqual(git_config["edge_cache_age_s"], 0.0)
        self.assertEqual(git_config["recommended_action"], "")
        self.assertEqual(git_config["warnings"], [
            "stale_global_gitconfig_lock",
        ])
        self.assertNotIn("\nSENTINEL_SECRET", line.replace(
            "line1 SENTINEL_SECRET", "").replace("err SENTINEL_SECRET", ""))
        self.assertNotIn("unknown_warning", line)
        self.assertNotIn("rm -rf", line)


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
