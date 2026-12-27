#!/usr/bin/env python3
"""Pure daemon-helper tests (importable without starting the bridge)."""
import sys
import unittest
import asyncio
import base64
import fcntl
import json
import logging
import os
import subprocess
import tempfile
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import daemon  # noqa: E402
import features

ROOT = Path(__file__).resolve().parents[1]


class TestDaemonHelpers(unittest.TestCase):
    def test_outbound_sanitizer(self):
        out = daemon._sanitize_outbound(
            "hi <qqbot-at-everyone /> <qqbot-at-user id=\"u1\" />")
        self.assertNotIn("qqbot-at-everyone", out)
        self.assertIn("hi", out)

    def test_daemon_defaults_include_security_switches(self):
        self.assertFalse(daemon.DEFAULT_CONFIG["memory_model_write_enabled"])
        self.assertEqual(
            daemon.DEFAULT_CONFIG["memory_inject_low_trust_when_trusted"],
            False)
        self.assertGreaterEqual(
            daemon.DEFAULT_CONFIG["memory_inject_low_trust_max"], 1)
        self.assertIn("web_allowed_hosts", daemon.DEFAULT_CONFIG)
        self.assertIn("web_search_allowed_hosts", daemon.DEFAULT_CONFIG)
        self.assertEqual(daemon.DEFAULT_CONFIG["media_allowed_hosts"], [])
        self.assertEqual(daemon.DEFAULT_CONFIG["action_allowlist"], [])
        self.assertEqual(daemon.DEFAULT_CONFIG["web_search_retries"], 1)
        self.assertIn("web_search_retries", daemon._INT_KEYS)
        cfg, errors = daemon.sanitize_config({"web_search_retries": 2})
        self.assertEqual(errors, [])
        self.assertEqual(cfg["web_search_retries"], 2)
        _cfg, bad_errors = daemon.sanitize_config(
            {"web_search_retries": "2"})
        self.assertTrue(bad_errors)

    def test_media_allowlist_config_keys_validate(self):
        """Regression: media_allowed_hosts/action_allowlist were only
        in _LIST_KEYS, so sanitize_config rejected the whole config on
        hot reload as unknown keys; plugins was misclassified as int."""
        cfg, errors = daemon.sanitize_config({
            "media_allowed_hosts": [
                "qpic.cn", "multimedia.nt.qq.com",
                "multimedia.nt.qq.com.cn"],
            "action_allowlist": [],
        }, daemon.DEFAULT_CONFIG)
        self.assertEqual(errors, [])
        self.assertEqual(cfg["media_allowed_hosts"], [
            "qpic.cn", "multimedia.nt.qq.com",
            "multimedia.nt.qq.com.cn"])
        full = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        merged = dict(daemon.DEFAULT_CONFIG, **full)
        _, errors = daemon.sanitize_config(merged, daemon.DEFAULT_CONFIG)
        self.assertEqual(errors, [])
        _, bad = daemon.sanitize_config(
            {"plugins": "bad"}, daemon.DEFAULT_CONFIG)
        self.assertEqual(bad, ["plugins must be an object"])
        good, errors = daemon.sanitize_config(
            {"plugins": {"web": {"enabled": True}}}, daemon.DEFAULT_CONFIG)
        self.assertEqual(errors, [])
        self.assertEqual(good["plugins"], {"web": {"enabled": True}})

    def test_media_archive_daemon_logs_only_success_summary(self):
        """Failed archive already logged once in archive_image_url;
        daemon must not emit a second summary line for failed entries,
        while success still records one structured summary."""
        with tempfile.TemporaryDirectory() as tmp:
            bridge = object.__new__(daemon.Bridge)
            bridge.cfg = {"bot_alias_dynamic_enabled": False,
                          "media_archive_enabled": True}
            bridge._alias_cache = (0.0, [], [])
            bridge._recent = []
            bridge.media_archive = features.MediaArchive(
                Path(tmp) / "archive")
            failed = {"id": "failed-deadbeef", "status": "failed",
                      "retention": "shared", "size": 0}
            record = {
                "scene": "group", "content": "看看这张图",
                "group_openid": "GROUPFIXTURE",
                "user_openid": "USERFIXTURE",
                "sender_label": "fixture",
                "attachments": [{
                    "url": "https://multimedia.nt.qq.com.cn/download?x=1",
                    "content_type": "image/jpeg"}],
            }
            with patch.object(daemon, "archive_policy",
                              return_value="shared"), \
                    patch.object(daemon, "_clean_label",
                                 return_value="fixture"), \
                    patch.object(daemon, "archive_image_url",
                                 return_value=failed), \
                    patch.object(daemon.logger, "info") as log_info:
                asyncio.run(bridge._archive_record_images(record))
            self.assertEqual(log_info.call_count, 0)
            self.assertEqual(record["attachments"][0]["archive_status"],
                             "failed")
            ok = {"id": "ok-deadbeef", "status": "ok",
                  "retention": "shared", "size": 12}
            record2 = dict(record, attachments=[dict(
                record["attachments"][0])])
            with patch.object(daemon, "archive_policy",
                              return_value="shared"), \
                    patch.object(daemon, "_clean_label",
                                 return_value="fixture"), \
                    patch.object(daemon, "archive_image_url",
                                 return_value=ok), \
                    patch.object(daemon.logger, "info") as log_info:
                asyncio.run(bridge._archive_record_images(record2))
            self.assertEqual(log_info.call_count, 1)
            self.assertIn("status=ok",
                          log_info.call_args.args[0])
            self.assertEqual(record2["attachments"][0]["archive_status"],
                             "ok")

    def test_stream_prefix_strips_cross_chunk_tag(self):
        full = "ok<qqbot-at-everyone />done"
        self.assertEqual(
            daemon.stream_safe_prefix(full, holdback=0), "okdone")

    def test_normalization_after_stream_send(self):
        bridge = object.__new__(daemon.Bridge)
        bridge.api = AsyncMock()
        bridge.api.request.return_value = {}
        for start in ('＜', '﹤', '∠', '〈', '<'):
            raw = '前' + start + 'ｑｑｂｏｔ-at-everyone'
            st = {}
            self.assertEqual(daemon.stream_safe_prefix(raw, 0, state=st, now=0), '前')
            text = daemon.stream_safe_prefix(raw, 0, state=st, now=3)
            self.assertEqual(text, '前qqbot-at-everyone')
            for payload in (text, raw + ' />后'):
                asyncio.run(bridge._send_stream_chunk('u', dict(index=0, msg_id='m', seq=1), payload))
                sent = bridge.api.request.call_args.args[1]['content_raw']
                for form in ('NFKC', 'NFKD'):
                    self.assertNotIn('<qqbot', unicodedata.normalize(form, sent))
                self.assertIn(sent, ('前后', '前qqbot-at-everyone'))

    def test_redaction_field_boundaries(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(features, '_KNOWN_SECRET_VALUES', set()):
            features.register_secret_values(['tok12345'])
            with patch('base64.b64decode', side_effect=AssertionError):
                plain = 'password secret12 message_id=0123456789abcdef'
                self.assertEqual(features.redact_secrets(plain), plain)
            wrapped = base64.b64encode(b'prefix:tok12345').decode()
            self.assertEqual(features.redact_secrets('token=' + wrapped), 'token=***')
            self.assertEqual(features.redact_secrets('token=secret12'), 'token=secret12')
            rec = logging.makeLogRecord(dict(msg='plain', levelno=logging.DEBUG))
            features.SecretRedactionFilter().filter(rec)
            self.assertEqual(rec.redacted_fields, [])

    def test_rotation_concurrent_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'decisions.jsonl'
            barrier = threading.Barrier(6)
            def produce(worker):
                writer = features.AsyncJsonlWriter(path, batch=5, max_bytes=1024, backups=64)
                barrier.wait(timeout=5)
                for i in range(100):
                    writer.write({'id': worker * 100 + i, 'text': '中文'})
                writer.flush()
            with ThreadPoolExecutor(6) as pool:
                list(pool.map(produce, range(6)))
            files = list(path.parent.glob('decisions.jsonl*'))
            self.assertGreater(len(files), 2)
            ids = []
            for file in files:
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
                batch = [json.loads(line)['id'] for line in file.read_text().splitlines()]
                self.assertEqual(len(batch) % 5, 0)
                for i in range(0, len(batch), 5):
                    self.assertEqual(batch[i:i+5], list(range(batch[i], batch[i]+5)))
                ids.extend(batch)
            self.assertEqual(sorted(ids), list(range(600)))

    def test_rotated_decision_recall(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(daemon, 'STATE', Path(tmp)):
            bridge = object.__new__(daemon.Bridge)
            bridge.cfg = {'decisions_log_max_bytes': 350}
            bridge.decision_backend = daemon.RulesBackend()
            for group in ('A', 'B'):
                bridge._log_decision_skip(dict(msg_id='same', group_openid=group,
                                               content_display='private'), 'rule', 'skip', 'test')
            self.assertEqual(features.mark_decisions_retracted(Path(tmp), chat_id='A', msg_id='same'), 1)
            self.assertEqual(json.loads((Path(tmp)/'decisions.jsonl.1').read_text())['content'], '[retracted]')
            self.assertEqual(json.loads((Path(tmp)/'decisions.jsonl').read_text())['content'], 'private')

    def test_redaction_long_dump(self):
        features.register_secret_values(['synthetic-fixture-4829'])
        encoded = base64.b64encode(b'ordinary text only').decode()
        raw = 'x'*6000 + 'synthetic-fixture-4829' + 'x'*6000
        raw += ' headers: {"Authorization":"Bearer fixture"} token=' + encoded
        cleaned = features.redact_secrets(raw)
        self.assertNotIn('fixture', cleaned)
        self.assertIn(encoded, cleaned)

    def test_oversized_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'decisions.jsonl'
            writer = features.AsyncJsonlWriter(path, batch=1, max_bytes=32)
            writer.write({'n':0})
            with self.assertLogs(features.logger, 'WARNING') as logs:
                writer.write({'n':1, 'content':'private'*100})
            self.assertNotIn('private', str(logs.output))
            self.assertFalse(Path(str(path)+'.1').exists())
            self.assertEqual([json.loads(x)['n'] for x in path.read_text().splitlines()], [0,1])
            self.assertGreaterEqual(writer.latency_stats()['p99_ms'], writer.latency_stats()['p50_ms'])

    def test_retract_interleaved_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'decisions.jsonl'
            writer = features.AsyncJsonlWriter(path, batch=1, max_bytes=512, backups=2)
            def put(i, chat):
                writer.write(dict(n=i, chat_id=chat, msg_id='same', content='x'*90))
            for i in range(6):
                put(i, 'A' if i%3 == 0 else 'B')
            self.assertTrue(Path(str(path)+'.1').exists())
            barrier = threading.Barrier(3)
            def append(i):
                barrier.wait(5)
                put(i, 'B')
            def retract():
                barrier.wait(5)
                return features.mark_decisions_retracted(Path(tmp), chat_id='A', msg_id='same')
            with ThreadPoolExecutor(3) as pool:
                jobs = [pool.submit(append,i) for i in (6,7)]
                self.assertEqual(pool.submit(retract).result(5),2)
                for job in jobs:
                    job.result(5)
            rows = [json.loads(x) for f in Path(tmp).glob('decisions.jsonl*') for x in f.read_text().splitlines()]
            self.assertTrue(Path(str(path)+'.2').exists())
            self.assertEqual(sorted(r['n'] for r in rows), list(range(8)))
            for r in rows:
                self.assertEqual(r['content'], '[retracted]' if r['chat_id']=='A' else 'x'*90)

    def test_cleanup_interrupts_on_live_pid_or_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            path = state / 'memories.json'
            path.write_text('{"group:A":[{"id":"old"}]}')
            original = path.read_bytes()
            def refused():
                run = subprocess.run([sys.executable, ROOT/'scripts/clean_legacy_memory.py',
                                      'clean', '--state-dir', tmp, '--id', 'old', '--yes'],
                                     capture_output=True, timeout=5)
                self.assertEqual(run.returncode, 2)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(list(state.glob('memories.backup.*')))
            pid = state / 'bridge.pid'
            pid.write_text(str(os.getpid()))
            refused()
            pid.unlink()
            with (state/'.maintenance.lock').open('a') as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                refused()

    def test_all_entry_points_and_watchdog_respect_exclusive_lock(self):
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root/'state'
            state.mkdir()
            entries = ('bootstrap.py', 'main.py', 'daemon.py', 'app.py')
            for name in (*entries, 'features.py', 'plugin_core.py', 'decision_backend.py',
                         'public_transport.py'):
                shutil.copy(ROOT/name, root/name)
            env = dict(os.environ, BRIDGE_DIR=tmp, QQ_BRIDGE_HOME=tmp,
                       QQBOT_APP_ID='', QQBOT_APP_SECRET='', DEEPSEEK_API_KEY='',
                       FEEDBACK_API_TOKEN='short-fixture')
            def run(command):
                return subprocess.run(command, cwd=root, env=env, capture_output=True,
                                      text=True, timeout=5)
            with (state/'.maintenance.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                for name in entries:
                    proc = run([sys.executable, name, '--check'])
                    self.assertEqual(proc.returncode, 75, proc.stderr)
                    self.assertIn('维护锁',proc.stdout)
                self.assertEqual(run(['bash', ROOT/'watchdog.sh']).returncode, 75)
                self.assertFalse((state/'watchdog.pid').exists())
                self.assertFalse((state/'runtime_mode.json').exists())
            for name in entries:
                proc = run([sys.executable, name, '--check'])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn('请重新生成', proc.stdout)
                self.assertIn('offline_safe', proc.stdout)

    def test_summary_and_explicit_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary, report, base = [Path(tmp)/name for name in ('summary', 'report', 'base')]
            base.write_text('{"percent":6.69,"warn_drop_percent":0.1}')
            report.write_text('{"files":{"daemon.py":{"summary":{"percent_covered":6.59}}}}')
            cmd = [sys.executable, ROOT/'scripts/daemon_coverage_trend.py', report, base]
            subprocess.run(cmd, env=dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)),
                           stdout=subprocess.PIPE, check=True)
            self.assertIn('WARNING', summary.read_text())
            self.assertIn('-0.10 pp, relative -1.49%', summary.read_text())
            self.assertEqual(json.loads(base.read_text())['percent'], 6.69)
            subprocess.run(cmd + ['--update-baseline'], env=dict(os.environ, GITHUB_STEP_SUMMARY=''),
                           stdout=subprocess.PIPE, check=True)
            self.assertEqual(json.loads(base.read_text()), {'percent':6.59, 'warn_drop_percent':0.1})


if __name__ == "__main__":
    unittest.main()
