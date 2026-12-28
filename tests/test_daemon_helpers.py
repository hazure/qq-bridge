#!/usr/bin/env python3
"""Pure daemon-helper tests (importable without starting the bridge)."""
import sys
import unittest
import asyncio
import base64
import fcntl
import hashlib
import io
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path
from types import SimpleNamespace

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
        self.assertEqual(
            daemon.DEFAULT_CONFIG["web_search_timeout_seconds"], 8)
        self.assertIn("web_search_timeout_seconds", daemon._INT_KEYS)
        self.assertEqual(
            daemon.DEFAULT_CONFIG["android_package_lookup_timeout_seconds"], 8)
        self.assertIn("android_package_lookup_timeout_seconds",
                      daemon._INT_KEYS)
        cfg, errors = daemon.sanitize_config(
            {"web_search_retries": 2, "web_search_timeout_seconds": 6})
        self.assertEqual(errors, [])
        self.assertEqual(cfg["web_search_retries"], 2)
        self.assertEqual(cfg["web_search_timeout_seconds"], 6)
        _cfg, bad_errors = daemon.sanitize_config(
            {"web_search_retries": "2"})
        self.assertTrue(bad_errors)
        _cfg, bad_errors = daemon.sanitize_config(
            {"web_search_timeout_seconds": "6"})
        self.assertTrue(bad_errors)
        self.assertEqual(
            daemon.DEFAULT_CONFIG["member_info_backoff_seconds"], 3600)
        self.assertIn("member_info_backoff_seconds", daemon._INT_KEYS)
        cfg, errors = daemon.sanitize_config(
            {"member_info_backoff_seconds": 120})
        self.assertEqual(errors, [])
        self.assertEqual(cfg["member_info_backoff_seconds"], 120)
        _cfg, bad_errors = daemon.sanitize_config(
            {"member_info_backoff_seconds": "120"})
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

    def test_user_urls_and_natural_fetch_binding(self):
        rec = {"content_display":
               "看看 https://example.com/a，还有 https://example.com/b. "
               "重复 https://example.com/a"}
        self.assertEqual(
            daemon._user_urls(rec),
            ["https://example.com/a", "https://example.com/b"])
        self.assertEqual(daemon._user_urls({}), [])
        self.assertEqual(
            daemon._user_urls({"content_display": "https://example.com/a",
                               "content": "https://example.com/other"}),
            ["https://example.com/a"])
        ok, refusal = daemon._authorize_natural_call(
            "web_fetch", {"url": "https://example.com/a"},
            ["https://example.com/a"])
        self.assertTrue(ok)
        self.assertEqual(refusal, "")
        # Trailing punctuation in model args still matches the bound URL.
        ok, _ = daemon._authorize_natural_call(
            "web_fetch", {"url": " https://example.com/a. "},
            ["https://example.com/a"])
        self.assertTrue(ok)
        ok, refusal = daemon._authorize_natural_call(
            "web_fetch", {"url": "https://evil.example/x"},
            ["https://example.com/a"])
        self.assertFalse(ok)
        self.assertIn("用户本轮消息", refusal)
        for bad_args in ({}, None, {"url": 123}):
            ok, _ = daemon._authorize_natural_call(
                "web_fetch", bad_args, ["https://example.com/a"])
            self.assertFalse(ok)
        ok, refusal = daemon._authorize_natural_call(
            "web_search", {"query": "x"}, [])
        self.assertTrue(ok)
        self.assertEqual(refusal, "")
        src = (ROOT / "daemon.py").read_text(encoding="utf-8")
        self.assertIn("user_urls=_turn_urls", src)
        self.assertIn("_authorize_natural_call(", src)
        self.assertIn("web_tools_ready(self.cfg)", src)
        self.assertIn("web_fetch refused: url not from user message", src)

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


class TestInboundLogRedaction(unittest.IsolatedAsyncioTestCase):
    def _bridge(self, **cfg):
        bridge = object.__new__(daemon.Bridge)
        bridge.parser = Mock()
        bridge.bot_openids = set()
        bridge.cfg = dict(
            daemon.DEFAULT_CONFIG, identity_tracking_enabled=False,
            reply_backend='rules', media_archive_enabled=False,
            quote_reply_enabled=False)
        bridge.cfg.update(cfg)
        bridge.wakeup = Mock()
        bridge._recent = []
        return bridge

    @staticmethod
    def _event(scope, sender, msg_id='m1', content='hello world',
               chat='secret-chat-id'):
        return SimpleNamespace(
            chat_scope=scope, chat_id=chat, user_id=sender,
            message_id=msg_id, content=content, attachments=[],
            msg_elements=[], message_type='text')

    async def test_inbound_drop_and_binding_logs_redact_sender(self):
        sender = 'SENSITIVE-OPENID-1234567890'
        content = 'PRIVATE-MESSAGE-BODY'
        cases = (
            ('c2c', {'block_openids': [sender]}, 'blocked'),
            ('c2c', {'allow_openids': ['other-openid'],
                     'allow_all_c2c': False}, 'not in allowlist'),
            ('group', {'allow_group_member_openids': ['other-openid']},
             'not in allowlist'),
        )
        for scope, extra, marker in cases:
            with self.subTest(scope=scope, marker=marker), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with patch.multiple(daemon, STATE=root, INBOX=root,
                                    OUTBOX=root, DONE=root):
                    bridge = self._bridge(**extra)
                    bridge.parser.parse.return_value = self._event(
                        scope, sender, content=content)
                    event_type = ('C2C_MESSAGE_CREATE' if scope == 'c2c'
                                  else 'GROUP_AT_MESSAGE_CREATE')
                    with self.assertLogs(daemon.logger, 'INFO') as logs:
                        await bridge.on_message_event(
                            event_type,
                            {'author': {'username': 'SecretNick'}})
                output = '\n'.join(logs.output)
                self.assertIn(marker, output)
                self.assertIn('len=%d' % len(sender), output)
                self.assertNotIn(sender[:8], output)
                self.assertNotIn(sender, output)
                self.assertNotIn('SecretNick', output)
                self.assertNotIn(content, output)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.multiple(daemon, STATE=root, INBOX=root,
                                OUTBOX=root, DONE=root):
                bridge = self._bridge(allow_openids=[])
                bridge._send_text_part = AsyncMock()
                bridge.parser.parse.return_value = self._event(
                    'c2c', sender, content=content)
                with self.assertLogs(daemon.logger, 'INFO') as logs:
                    await bridge.on_message_event(
                        'C2C_MESSAGE_CREATE', {'author': {}})
            output = '\n'.join(logs.output)
            self.assertIn('binding mode', output)
            self.assertIn('len=%d' % len(sender), output)
            self.assertNotIn(sender[:8], output)
            self.assertNotIn(sender, output)
            self.assertNotIn(content, output)

    async def test_unsafe_message_id_log_redacts_value(self):
        secret_msg_id = '../PRIVATE-MSG-ID-FIXTURE'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.multiple(daemon, STATE=root, INBOX=root,
                                OUTBOX=root, DONE=root):
                bridge = self._bridge(allow_openids=[])
                bridge.parser.parse.return_value = self._event(
                    'c2c', 'SENDERFIXTURE', msg_id=secret_msg_id)
                with self.assertLogs(daemon.logger, 'WARNING') as logs:
                    await bridge.on_message_event(
                        'C2C_MESSAGE_CREATE', {'author': {}})
            output = '\n'.join(logs.output)
            self.assertIn('unsafe id', output)
            self.assertIn('type=str', output)
            self.assertIn('len=%d' % len(secret_msg_id), output)
            self.assertNotIn(secret_msg_id, output)
            self.assertNotIn('PRIVATE-MSG-ID', output)

    async def test_nickname_change_and_inbox_logs_redact_names_and_ids(self):
        sender = 'SENSITIVE-OPENID-1234567890'
        group = 'SECRET-GROUP-ID-9876543210'
        old_name = '旧昵称敏感样例'
        new_name = '新昵称敏感样例'
        registry = {
            '_profiles': {
                f'g:{group}:{sender}': {
                    'key': f'g:{group}:{sender}',
                    'openid': sender, 'openids': [sender],
                    'union_openid': '', 'nickname': old_name,
                    'call_name': old_name,
                    'call_name_custom': False, 'nickname_history': [],
                    'messages': 0, 'mentions': 0,
                    'first_seen': 0, 'last_seen': 0, 'groups': [group],
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.multiple(daemon, STATE=root, INBOX=root,
                                OUTBOX=root, DONE=root):
                bridge = self._bridge(identity_tracking_enabled=True)
                bridge._identities = registry
                bridge._save_identity_registry = Mock()
                bridge.parser.parse.return_value = self._event(
                    'group', sender, msg_id='m-nick', content='hello',
                    chat=group)
                with self.assertLogs(daemon.logger, 'INFO') as logs:
                    await bridge.on_message_event(
                        'GROUP_AT_MESSAGE_CREATE', {
                            'author': {
                                'username': new_name,
                                'member_openid': sender,
                                'member_role': 'member',
                            },
                            'mentions': [],
                        })
        output = '\n'.join(logs.output)
        self.assertIn('identity nickname changed', output)
        self.assertIn('sender_len=%d' % len(sender), output)
        self.assertIn('old_len=%d' % len(old_name), output)
        self.assertIn('new_len=%d' % len(new_name), output)
        for leaked in (old_name, new_name, sender, sender[:6], sender[:8],
                       group):
            self.assertNotIn(leaked, output)
        self.assertIn('inbox:', output)
        self.assertIn('sender_fp=', output)

    async def test_inbox_sweep_logs_message_fingerprint_not_raw_id(self):
        raw_id = "ROBOT1.0_" + "S" * 48
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            outbox = root / "outbox"
            done = root / "done"
            inbox.mkdir()
            outbox.mkdir()
            done.mkdir()
            record = {
                "msg_id": raw_id,
                "received_at": "2000-01-01T00:00:00+00:00",
            }
            (inbox / f"{raw_id}.json").write_text(
                json.dumps(record), encoding="utf-8")
            with patch.multiple(daemon, INBOX=inbox, OUTBOX=outbox,
                                DONE=done):
                bridge = self._bridge(reply_window_seconds=60)
                bridge._progress_file = root / "progress.json"
                with self.assertLogs(daemon.logger, "INFO") as logs:
                    task = asyncio.create_task(bridge.inbox_sweep_loop())
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            output = "\n".join(logs.output)
            self.assertIn("inbox sweep: archiving unanswered", output)
            self.assertIn("msg_fp=" + daemon._id_digest(raw_id), output)
            self.assertIn("msg_len=%d" % len(raw_id), output)
            self.assertNotIn(raw_id, output)
            self.assertNotIn("ROBOT1.0_", output)
            self.assertTrue((done / f"{raw_id}.SKIPPED").exists())

    async def test_inbox_sweep_uses_group_window_for_group_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            outbox = root / "outbox"
            done = root / "done"
            inbox.mkdir()
            outbox.mkdir()
            done.mkdir()
            now = time.time()
            old_group = "ROBOT1.0_" + "G" * 48
            old_c2c = "ROBOT1.0_" + "C" * 48
            fresh_group = "ROBOT1.0_" + "F" * 48
            records = [
                (old_group, "group", now - 600),
                (old_c2c, "c2c", now - 600),
                (fresh_group, "group", now - 100),
            ]
            for msg_id, scene, ts in records:
                record = {
                    "msg_id": msg_id,
                    "scene": scene,
                    "received_at": time.strftime(
                        "%Y-%m-%dT%H:%M:%S+00:00",
                        time.gmtime(ts)),
                }
                (inbox / f"{msg_id}.json").write_text(
                    json.dumps(record), encoding="utf-8")
            with patch.multiple(daemon, INBOX=inbox, OUTBOX=outbox,
                                DONE=done):
                bridge = self._bridge(
                    reply_window_seconds=3300,
                    group_reply_window_seconds=270)
                bridge._progress_file = root / "progress.json"
                with self.assertLogs(daemon.logger, "INFO") as logs:
                    task = asyncio.create_task(bridge.inbox_sweep_loop())
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            output = "\n".join(logs.output)
            self.assertTrue((done / f"{old_group}.SKIPPED").exists())
            self.assertFalse((inbox / f"{old_group}.json").exists())
            self.assertTrue((inbox / f"{old_c2c}.json").exists())
            self.assertFalse((done / f"{old_c2c}.SKIPPED").exists())
            self.assertTrue((inbox / f"{fresh_group}.json").exists())
            self.assertFalse((done / f"{fresh_group}.SKIPPED").exists())
            self.assertNotIn(old_group, output)
            self.assertNotIn(old_c2c, output)
            self.assertNotIn(fresh_group, output)
            self.assertIn("msg_fp=" + daemon._id_digest(old_group), output)

    async def test_inbox_sweep_skips_non_object_json_and_uses_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            outbox = root / "outbox"
            done = root / "done"
            inbox.mkdir()
            outbox.mkdir()
            done.mkdir()
            now = time.time()
            malformed_old = inbox / "a-malformed-old.json"
            malformed_old.write_text("null", encoding="utf-8")
            os.utime(malformed_old, (now - 600, now - 600))
            bad_content = '["not-an-object"]'
            malformed_new = inbox / "c-malformed-new.json"
            malformed_new.write_text(bad_content, encoding="utf-8")
            valid_old = inbox / "b-valid-old.json"
            valid_old.write_text(json.dumps({
                "msg_id": "b-valid-old",
                "received_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - 600)),
            }), encoding="utf-8")
            valid_new = inbox / "d-valid-new.json"
            valid_new.write_text(json.dumps({
                "msg_id": "d-valid-new",
                "received_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now)),
            }), encoding="utf-8")
            with patch.multiple(daemon, INBOX=inbox, OUTBOX=outbox,
                                DONE=done):
                bridge = self._bridge(reply_window_seconds=60)
                bridge._progress_file = root / "progress.json"
                with self.assertLogs(daemon.logger, "INFO") as logs:
                    task = asyncio.create_task(bridge.inbox_sweep_loop())
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            output = "\n".join(logs.output)
            self.assertNotIn("inbox sweep failed", output)
            self.assertIn("inbox sweep: archiving unanswered", output)
            self.assertTrue((done / "a-malformed-old.SKIPPED").exists())
            self.assertFalse(malformed_old.exists())
            self.assertTrue((done / "b-valid-old.SKIPPED").exists())
            self.assertFalse(valid_old.exists())
            self.assertTrue(malformed_new.exists())
            self.assertTrue(valid_new.exists())
            self.assertNotIn(malformed_old.stem, output)
            self.assertNotIn(malformed_new.stem, output)

    async def test_recover_inbox_skips_non_object_json_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            outbox = root / "outbox"
            done = root / "done"
            inbox.mkdir()
            outbox.mkdir()
            done.mkdir()
            (inbox / "a-malformed.json").write_text(
                "null", encoding="utf-8")
            valid = {
                "msg_id": "b-valid",
                "scene": "c2c",
                "received_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            }
            (inbox / "b-valid.json").write_text(
                json.dumps(valid), encoding="utf-8")
            with patch.multiple(daemon, INBOX=inbox, OUTBOX=outbox,
                                DONE=done):
                bridge = self._bridge(
                    reply_window_seconds=3300,
                    group_reply_window_seconds=270)
                bridge._deepseek_reply = AsyncMock()
                with self.assertLogs(daemon.logger, "WARNING") as logs, \
                        patch("daemon.asyncio.sleep", new_callable=AsyncMock):
                    await bridge._recover_inbox()
                await asyncio.sleep(0)
            output = "\n".join(logs.output)
            self.assertIn("skipping non-object record", output)
            self.assertNotIn("a-malformed", output)
            bridge._deepseek_reply.assert_awaited_once_with(valid)

    async def test_recover_inbox_uses_configured_group_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            outbox = root / "outbox"
            done = root / "done"
            inbox.mkdir()
            outbox.mkdir()
            done.mkdir()
            now = time.time()
            expired = {
                "msg_id": "a-expired",
                "scene": "group",
                "received_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - 60)),
            }
            fresh = {
                "msg_id": "b-fresh",
                "scene": "group",
                "received_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - 5)),
            }
            (inbox / "a-expired.json").write_text(
                json.dumps(expired), encoding="utf-8")
            (inbox / "b-fresh.json").write_text(
                json.dumps(fresh), encoding="utf-8")
            with patch.multiple(daemon, INBOX=inbox, OUTBOX=outbox,
                                DONE=done):
                bridge = self._bridge(
                    reply_window_seconds=3300,
                    group_reply_window_seconds=30)
                bridge._judge_guarded = AsyncMock()
                with patch("daemon.asyncio.sleep", new_callable=AsyncMock):
                    await bridge._recover_inbox()
                await asyncio.sleep(0)
            bridge._judge_guarded.assert_awaited_once_with(fresh)

    def test_moderation_skip_logs_redact_group_id(self):
        group = 'SECRET-GROUP-ID-9876543210'
        bridge = self._bridge(moderation_enabled=True)
        bridge._bot_role_cached = Mock(return_value='member')
        record = dict(scene='group', group_openid=group,
                      user_openid='member-openid-1234567890',
                      sender_label='SecretNick', content='hello',
                      sender_is_owner=False)
        with self.assertLogs(daemon.logger, 'INFO') as logs:
            self.assertIsNone(asyncio.run(bridge._moderation_check(record)))
            asyncio.run(bridge._moderate_record(record, {'source': 'rule'}))
        output = '\n'.join(logs.output)
        self.assertIn('group_len=%d' % len(group), output)
        for leaked in (group, group[:8], 'SecretNick'):
            self.assertNotIn(leaked, output)

    def test_learned_member_logs_redact_ids_and_raw_exception(self):
        group = 'SECRET-GROUP-ID-9876543210'
        member = 'SECRET-MEMBER-OPENID-123456'
        bridge = self._bridge(identity_tracking_enabled=False)
        bridge._identities = {}
        bridge._save_identity_registry = Mock()
        bridge.qq = Mock()
        bridge.qq._req = AsyncMock(return_value={
            'username': 'SecretNick'})
        with self.assertLogs(daemon.logger, 'INFO') as logs:
            asyncio.run(bridge._learn_member_name(group, member))
        output = '\n'.join(logs.output)
        self.assertIn('learned member name', output)
        self.assertIn('group_len=%d' % len(group), output)
        self.assertIn('member_fp=', output)
        for leaked in (group, member, group[:8], member[:8], 'SecretNick'):
            self.assertNotIn(leaked, output)

        bridge2 = self._bridge(identity_tracking_enabled=False)
        bridge2._identities = {}
        bridge2._save_identity_registry = Mock()
        bridge2.qq = Mock()
        bridge2.qq._req = AsyncMock(
            side_effect=RuntimeError(f'raw {group} {member} failure'))
        with self.assertLogs(daemon.logger, 'DEBUG') as logs2:
            asyncio.run(bridge2._learn_member_name(group, member))
        output2 = '\n'.join(logs2.output)
        self.assertIn('member info lookup failed', output2)
        for leaked in (group, member, group[:8], member[:8]):
            self.assertNotIn(leaked, output2)

    def test_member_info_failure_backoff_ttl_and_classification(self):
        group = 'SECRET-GROUP-ID-9876543210'
        member = 'SECRET-MEMBER-OPENID-123456'
        other = 'SECRET-MEMBER-OTHER-654321'
        bridge = self._bridge(
            identity_tracking_enabled=False,
            member_info_backoff_seconds=300)
        bridge._identities = {}
        bridge._save_identity_registry = Mock()
        bridge.qq = Mock()
        bridge.qq._req = AsyncMock(side_effect=RuntimeError(
            f'400 11253 permission denied for {group} {member}'))
        fail_logs = []
        handler = logging.Handler()
        handler.emit = lambda record: fail_logs.append(record.getMessage())
        handler.setLevel(logging.DEBUG)
        daemon.logger.addHandler(handler)
        old_level = daemon.logger.level
        daemon.logger.setLevel(logging.DEBUG)
        try:
            with patch.object(
                    daemon, '_monotonic_now',
                    side_effect=[100.0, 101.0, 399.0, 400.0]):
                # First failure arms a 300s backoff; calls inside the
                # window are skipped; another member still probes.
                asyncio.run(bridge._learn_member_name(group, member))
                asyncio.run(bridge._learn_member_name(group, member))
                asyncio.run(bridge._learn_member_name(group, other))
                self.assertEqual(bridge.qq._req.await_count, 2)
                asyncio.run(bridge._learn_member_name(group, member))
                self.assertEqual(bridge.qq._req.await_count, 3)
            # Failed lookups log only fixed classification and fingerprints.
            lookup_logs = [
                line for line in fail_logs
                if 'member info lookup failed' in line]
            self.assertEqual(len(lookup_logs), 3)
            for line in lookup_logs:
                self.assertIn('error_kind=permission_denied', line)
                self.assertIn('group_len=%d' % len(group), line)
                self.assertIn('member_fp=', line)
                for leaked in (group, member, other, group[:8],
                               member[:8], '11253', 'permission denied for'):
                    self.assertNotIn(leaked, line)
            # TTL expiry allows a retry; success clears the backoff.
            bridge.qq._req = AsyncMock(return_value={
                'username': 'SecretNick'})
            with patch.object(daemon, '_monotonic_now', return_value=701.0):
                asyncio.run(bridge._learn_member_name(group, member))
                self.assertEqual(bridge.qq._req.await_count, 1)
                self.assertEqual(
                    bridge._identities.get(f'g:{group}:{member}'),
                    'SecretNick')
                self.assertNotIn(
                    hashlib.sha256(
                        f'{group}\x00{member}'.encode('utf-8')).hexdigest(),
                    bridge._member_info_backoff)
                asyncio.run(bridge._learn_member_name(group, member))
                self.assertEqual(bridge.qq._req.await_count, 1)
        finally:
            daemon.logger.removeHandler(handler)
            daemon.logger.setLevel(old_level)

    def test_id_digest_is_irreversible_shape(self):
        secret = 'SENSITIVE-OPENID-1234567890'
        digest = daemon._id_digest(secret)
        self.assertEqual(len(digest), 8)
        self.assertRegex(digest, r'^[0-9a-f]{8}$')
        self.assertEqual(digest, daemon._id_digest(secret))
        self.assertNotEqual(digest, daemon._id_digest(secret + 'x'))
        self.assertNotIn(secret[:4], digest)
        self.assertEqual(daemon._id_digest(''), '-')

    def test_proactive_sent_log_redacts_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = root / 'proactive'
            queue.mkdir()
            sent = []

            async def fake_send(scene, target, part, **kwargs):
                sent.append((scene, target, part))

            bridge = object.__new__(daemon.Bridge)
            bridge.cfg = {'proactive_retries': 1,
                          'proactive_retry_delay_seconds': 0}
            bridge._progress_file = root / 'progress.json'
            bridge._send_proactive_part = fake_send
            bridge._archive_proactive = lambda path, marker, note='': path.unlink()
            secret_target = 'openid_secret_target_QWERTY'
            path = queue / 'notice-123.json'
            path.write_text(json.dumps({
                'scene': 'c2c', 'target': secret_target, 'reply': 'hi'}),
                encoding='utf-8')
            with self.assertLogs(daemon.logger, level='INFO') as logs:
                asyncio.run(bridge._handle_proactive_file(path))
            joined = '\n'.join(logs.output)
            self.assertTrue(sent)
            self.assertNotIn(secret_target, joined)
            self.assertIn('proactive message sent', joined)
            self.assertIn('scene=c2c', joined)
            self.assertIn(f'target_len={len(secret_target)}', joined)
            self.assertIn(
                'file_fp=' + daemon._id_digest(path.name), joined)
            self.assertNotIn(path.name, joined)


class TestSDKLogRedaction(unittest.TestCase):
    GROUP = "SECRET-GROUP-OPENID-0123456789ABCDEF"
    MEMBER = "SECRET-MEMBER-OPENID-FEDCBA9876543210"
    TOKEN = "secret_access_token_value_1234567890"

    def _record(self, msg, args=(), level=logging.ERROR, exc_info=None,
                name="qqbot_agent_sdk.api_client"):
        return logging.LogRecord(name, level, __file__, 1, msg, args,
                                 exc_info)

    def test_sdk_path_and_identifier_redaction_preserves_diagnostics(self):
        path = f"/v2/groups/{self.GROUP}/members/{self.MEMBER}"
        trace = "ABCDEF0123456789ABCDEF0123456789"
        rec = self._record(
            "[%s] API %s %s failed: status=%d trace_id=%s",
            ("bot", "GET", path, 403, trace))
        self.assertTrue(daemon._SDKLogRedactionFilter().filter(rec))
        out = rec.getMessage()
        for leaked in (self.GROUP, self.MEMBER, trace, "SECRET-"):
            self.assertNotIn(leaked, out)
        self.assertIn("API GET", out)
        self.assertIn("/v2/groups/{id}/members/{id}", out)
        self.assertIn("status=403", out)
        self.assertIn("trace_id={id}", out)

    def test_sdk_url_query_and_credentials_redacted(self):
        msg = (
            f"GET https://api.sgroup.qq.com/v2/groups/{self.GROUP}"
            f"?access_token={self.TOKEN} via /v2/users/{self.MEMBER}"
            f"?sig={self.TOKEN} token={self.TOKEN} QQBot {self.TOKEN}"
        )
        rec = self._record(msg)
        self.assertTrue(daemon._SDKLogRedactionFilter().filter(rec))
        out = rec.getMessage()
        for leaked in (self.GROUP, self.MEMBER, self.TOKEN, "SECRET-"):
            self.assertNotIn(leaked, out)
        self.assertIn("{url}", out)
        self.assertIn("?{query}", out)
        self.assertIn("token={redacted}", out)
        self.assertIn("QQBot {redacted}", out)

    def test_sdk_traceback_is_redacted(self):
        try:
            raise RuntimeError(
                f"QQ Bot API error [403] /v2/groups/{self.GROUP}"
                f"/members/{self.MEMBER}: token={self.TOKEN}")
        except RuntimeError:
            exc_info = sys.exc_info()
        rec = self._record("[bot] API GET failed", exc_info=exc_info)
        self.assertTrue(daemon._SDKLogRedactionFilter().filter(rec))
        formatted = logging.Formatter("%(levelname)s %(message)s").format(rec)
        for leaked in (self.GROUP, self.MEMBER, self.TOKEN, "SECRET-"):
            self.assertNotIn(leaked, formatted)
        self.assertIn("RuntimeError", formatted)
        self.assertIn("/{id}", formatted)
        self.assertIsNone(rec.exc_info)
        self.assertIn("RuntimeError", rec.exc_text)

    def test_sdk_submodule_payloads_and_fields_redacted(self):
        group = self.GROUP
        cases = [
            (
                "qqbot_agent_sdk.websocket",
                "[bot] Failed to parse JSON: "
                "'{\"content\":\"SECRET-BODY\",\"openid\":\"SECRET-OPENID\"}'",
                ("SECRET-BODY", "SECRET-OPENID"),
                ("Failed to parse JSON", "{payload_redacted}"),
            ),
            (
                "qqbot_agent_sdk.websocket",
                "[bot] WebSocket connected to "
                "wss://gateway.example/ws?access_token=SECRET-TOKEN",
                ("gateway.example", "SECRET-TOKEN", "wss://"),
                ("WebSocket connected to", "{url}"),
            ),
            (
                "qqbot_agent_sdk.websocket",
                "[bot] Ready, session_id=SECRET-SESSION seq=7",
                ("SECRET-SESSION",),
                ("session_id={id}", "seq=7"),
            ),
            (
                "qqbot_agent_sdk.audio",
                "[bot] STT success: 'SECRET-TRANSCRIPT'",
                ("SECRET-TRANSCRIPT",),
                ("STT success:", "{transcript_redacted}"),
            ),
            (
                "qqbot_agent_sdk.audio",
                "[bot] audio_data size=12 ext='silk' "
                "first_20_bytes=b'SECRET-BYTES'",
                ("SECRET-BYTES",),
                ("size=12", "ext='silk'", "first_20_bytes={redacted}"),
            ),
            (
                "qqbot_agent_sdk.media_loader",
                "[bot] Chunked upload start: file=SECRET-FILE.txt "
                "size=42 type=1",
                ("SECRET-FILE",),
                ("file={id}", "size=42", "type=1"),
            ),
            (
                "qqbot_agent_sdk.media_loader",
                "[bot] Prepared: upload_id=SECRET-UPLOAD-1 "
                "block_size=1024 parts=3",
                ("SECRET-UPLOAD-1",),
                ("upload_id={id}", "block_size=1024", "parts=3"),
            ),
            (
                "qqbot_agent_sdk.media_loader",
                "[bot] PUT Part 1/2: 200 OK ETag='SECRET-ETAG'",
                ("SECRET-ETAG",),
                ("200 OK", "ETag={id}"),
            ),
            (
                "qqbot_agent_sdk.approval",
                "[bot] Sending approval request to group:SECRET-CHAT "
                "(session=SECRET-SESSION)",
                ("SECRET-CHAT", "SECRET-SESSION"),
                ("group:{id}", "session={id}"),
            ),
            (
                "qqbot_agent_sdk.onboard",
                "Onboard completed after 1.0s (1 attempts): "
                "bot_appid=1234567890 user_openid=SECRET-OPENID",
                ("1234567890", "SECRET-OPENID"),
                ("bot_appid={id}", "user_openid={id}"),
            ),
            (
                "qqbot_agent_sdk.onboard",
                "[bot] Poll failed (attempt 2): [11001] SECRET-RESPONSE",
                ("SECRET-RESPONSE",),
                ("Poll failed (attempt 2): [11001]", "{message_redacted}"),
            ),
            (
                "qqbot_agent_sdk.utils",
                "parse_qq_timestamp: failed to parse 'SECRET-RAW', "
                "falling back to now()",
                ("SECRET-RAW",),
                ("{value_redacted}", "falling back to now()"),
            ),
            (
                "qqbot_agent_sdk.api_client",
                f"QQ Bot API error [400] /v2/groups/{group}/messages: "
                "{'message': 'SECRET-BODY'}",
                (group, "SECRET-BODY"),
                ("QQ Bot API error [400]", "/v2/groups/{id}/messages",
                 "{payload_redacted}"),
            ),
            (
                "qqbot_agent_sdk.api_client",
                "API GET /v2/users/123456/messages: status=200 "
                "request_id=12345678-1234-1234-1234-123456789012",
                ("123456", "12345678-1234-1234-1234-123456789012"),
                ("/v2/users/{id}/messages", "status=200",
                 "request_id={id}"),
            ),
        ]
        flt = daemon._SDKLogRedactionFilter()
        for name, raw, absent, present in cases:
            with self.subTest(name=name, raw=raw):
                rec = self._record(raw, level=logging.INFO, name=name)
                self.assertTrue(flt.filter(rec))
                out = rec.getMessage()
                for leaked in absent:
                    self.assertNotIn(leaked, out)
                for expected in present:
                    self.assertIn(expected, out)

    def test_sdk_log_capture_across_submodules(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        handler.addFilter(daemon._SDKLogRedactionFilter())
        samples = [
            ("audit_websocket",
             "[bot] Failed to parse JSON: 'SECRET-BODY'", logging.WARNING),
            ("audit_audio",
             "[bot] STT success: 'SECRET-TRANSCRIPT'", logging.DEBUG),
            ("audit_media_loader",
             "[bot] Prepared: upload_id=SECRET-UPLOAD block_size=1024",
             logging.INFO),
            ("audit_approval",
             "[bot] Sending approval request to group:SECRET-CHAT",
             logging.INFO),
            ("audit_onboard",
             "Onboard completed after 1.0s (1 attempts): "
             "bot_appid=1234567890 user_openid=SECRET-OPENID",
             logging.INFO),
            ("audit_api_client",
             f"API GET /v2/groups/{self.GROUP}/messages: status=503",
             logging.ERROR),
        ]
        loggers = []
        try:
            for mod, raw, level in samples:
                lg = logging.getLogger(f"qqbot_agent_sdk.{mod}")
                lg.setLevel(logging.DEBUG)
                lg.propagate = False
                lg.addHandler(handler)
                loggers.append(lg)
                lg.log(level, raw)
        finally:
            for lg in loggers:
                lg.removeHandler(handler)
        out = stream.getvalue()
        for leaked in (
                "SECRET-BODY", "SECRET-TRANSCRIPT", "SECRET-UPLOAD",
                "SECRET-CHAT", "1234567890", "SECRET-OPENID", self.GROUP):
            self.assertNotIn(leaked, out)
        for expected in (
                "Failed to parse JSON", "STT success", "upload_id={id}",
                "group:{id}", "bot_appid={id}", "status=503", "/{id}"):
            self.assertIn(expected, out)

    def test_non_sdk_logger_untouched(self):
        raw = f"bridge log {self.GROUP} {self.MEMBER}"
        for name in ("qq-bridge", "qqbot_agent_sdk_extra"):
            rec = self._record(raw, name=name)
            self.assertTrue(daemon._SDKLogRedactionFilter().filter(rec))
            self.assertEqual(rec.getMessage(), raw)

    def test_quiet_context_downgrades_only_expected_permission_errors(self):
        flt = daemon._SDKLogRedactionFilter()
        path = f"/v2/groups/{self.GROUP}/members/{self.MEMBER}"
        for expected_text in (
                f"API GET {path} failed: status=403 trace_id=-",
                f"API GET {path} error [403] 11253 permission denied",
                f"API GET {path} failed: [400] invalid member"):
            outside = self._record(expected_text)
            self.assertTrue(flt.filter(outside))
            self.assertEqual(outside.levelno, logging.ERROR)
            self.assertNotIn(self.GROUP, outside.getMessage())
            with daemon._sdk_quiet_expected():
                inside = self._record(expected_text)
                self.assertFalse(flt.filter(inside))
            self.assertEqual(inside.levelno, logging.DEBUG)
            self.assertEqual(inside.levelname, "DEBUG")
            self.assertNotIn(self.GROUP, inside.getMessage())
            self.assertNotIn(self.MEMBER, inside.getMessage())
            self.assertIsNone(inside.exc_info)
            self.assertIsNone(inside.exc_text)
        for unexpected_status in ("500", "401"):
            with daemon._sdk_quiet_expected():
                unexpected = self._record(
                    f"API POST {path} failed: status={unexpected_status} "
                    f"trace_id=-")
                self.assertTrue(flt.filter(unexpected))
            self.assertEqual(unexpected.levelno, logging.ERROR)
            self.assertIn(
                f"status={unexpected_status}", unexpected.getMessage())
            self.assertNotIn(self.GROUP, unexpected.getMessage())

    def test_quiet_expected_traceback_suppressed_but_server_error_emitted(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        handler.addFilter(daemon._SDKLogRedactionFilter())
        debug_handler = logging.StreamHandler(stream)
        debug_handler.setLevel(logging.DEBUG)
        debug_handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        debug_handler.addFilter(daemon._SDKLogRedactionFilter())
        sdk_logger = logging.getLogger("qqbot_agent_sdk.api_client")
        old_handlers = sdk_logger.handlers[:]
        old_level = sdk_logger.level
        old_propagate = sdk_logger.propagate
        sdk_logger.handlers = [handler, debug_handler]
        sdk_logger.setLevel(logging.DEBUG)
        sdk_logger.propagate = False
        try:
            for detail in ("status=403", "[400] invalid member"):
                with daemon._sdk_quiet_expected():
                    try:
                        raise RuntimeError(
                            f"API GET /v2/groups/{self.GROUP}/members/"
                            f"{self.MEMBER} failed: {detail} "
                            f"token={self.TOKEN}")
                    except RuntimeError:
                        sdk_logger.exception("[bot] API GET failed")
                self.assertEqual(stream.getvalue(), "")

            with daemon._sdk_quiet_expected():
                try:
                    raise RuntimeError(
                        f"API POST /v2/groups/{self.GROUP} failed: "
                        f"status=500 token={self.TOKEN}")
                except RuntimeError:
                    sdk_logger.exception("[bot] API POST failed")
            out = stream.getvalue()
            self.assertIn("ERROR", out)
            self.assertIn("Traceback (most recent call last)", out)
            self.assertIn("status=500", out)
            for leaked in (
                    self.GROUP, self.MEMBER, self.TOKEN, "SECRET-"):
                self.assertNotIn(leaked, out)
        finally:
            sdk_logger.handlers = old_handlers
            sdk_logger.setLevel(old_level)
            sdk_logger.propagate = old_propagate

    def test_probe_paths_enter_quiet_context(self):
        group = self.GROUP
        member = self.MEMBER
        seen = []

        async def fake_request(method, path, body):
            seen.append(("role", daemon._SDK_QUIET_EXPECTED.get()))
            raise RuntimeError(f"[403] 11253 permission denied {path}")

        store = Mock()
        store.get.return_value = "unknown"
        store.should_probe.return_value = True
        bridge = object.__new__(daemon.Bridge)
        bridge.cfg = dict(
            daemon.DEFAULT_CONFIG, bot_role_check_enabled=True,
            bot_role_probe_ttl_seconds=3600,
            bot_member_openids=[member])
        bridge.bot_openids = set()
        bridge.qq = SimpleNamespace(
            c=SimpleNamespace(request=fake_request))
        bridge._bot_role_store = lambda: store
        with self.assertLogs(daemon.logger, "DEBUG"):
            asyncio.run(bridge.get_bot_role(group, probe=True))
        self.assertFalse(daemon._SDK_QUIET_EXPECTED.get())
        store.record_failure.assert_called_once_with(group, 11253)

        bridge2 = object.__new__(daemon.Bridge)
        bridge2.cfg = dict(
            daemon.DEFAULT_CONFIG, identity_tracking_enabled=False,
            member_info_backoff_seconds=0)
        bridge2._identities = {}
        bridge2._save_identity_registry = Mock()

        async def fake_req(method, path):
            seen.append(("member", daemon._SDK_QUIET_EXPECTED.get()))
            raise RuntimeError(f"[403] 11253 permission denied {path}")

        bridge2.qq = SimpleNamespace(_req=fake_req)
        with self.assertLogs(daemon.logger, "DEBUG"):
            asyncio.run(bridge2._learn_member_name(group, member))
        self.assertEqual(seen, [("role", True), ("member", True)])
        self.assertFalse(daemon._SDK_QUIET_EXPECTED.get())

    def test_probe_stats_count_expected_permission_without_leaks(self):
        daemon.reset_probe_stats()
        self.addCleanup(daemon.reset_probe_stats)
        group = self.GROUP
        member = self.MEMBER

        async def fake_request(method, path, body):
            raise RuntimeError(f"[403] 11253 permission denied {path}")

        store = Mock()
        store.get.return_value = "unknown"
        store.should_probe.return_value = True
        bridge = object.__new__(daemon.Bridge)
        bridge.cfg = dict(
            daemon.DEFAULT_CONFIG, bot_role_check_enabled=True,
            bot_role_probe_ttl_seconds=3600,
            bot_member_openids=[member])
        bridge.bot_openids = set()
        bridge.qq = SimpleNamespace(
            c=SimpleNamespace(request=fake_request))
        bridge._bot_role_store = lambda: store
        with self.assertLogs(daemon.logger, "DEBUG") as logs:
            result = asyncio.run(bridge.get_bot_role(group, probe=True))
        self.assertEqual(result, "unknown")
        snapshot = daemon.probe_stats_snapshot()
        self.assertEqual(snapshot["bot_role"]["permission_denied"], 1)
        self.assertEqual(sum(snapshot["bot_role"].values()), 1)
        output = "\n".join(logs.output)
        self.assertNotIn("ERROR", output)
        self.assertNotIn(group, output)
        self.assertNotIn(member, output)

        bridge2 = object.__new__(daemon.Bridge)
        bridge2.cfg = dict(
            daemon.DEFAULT_CONFIG, identity_tracking_enabled=False,
            member_info_backoff_seconds=0)
        bridge2._identities = {}
        bridge2._save_identity_registry = Mock()

        async def fake_req(method, path):
            raise RuntimeError(f"[403] permission denied {path}")

        bridge2.qq = SimpleNamespace(_req=fake_req)
        with self.assertLogs(daemon.logger, "DEBUG") as logs2:
            asyncio.run(bridge2._learn_member_name(group, member))
        snapshot = daemon.probe_stats_snapshot()
        self.assertEqual(snapshot["member_info"]["permission_denied"], 1)
        self.assertEqual(sum(snapshot["member_info"].values()), 1)
        output2 = "\n".join(logs2.output)
        self.assertNotIn("ERROR", output2)
        self.assertNotIn(group, output2)
        self.assertNotIn(member, output2)

    def test_probe_stats_classify_5xx_unexpected_and_export_heartbeat(self):
        daemon.reset_probe_stats()
        self.addCleanup(daemon.reset_probe_stats)
        group = self.GROUP
        member = self.MEMBER

        async def fake_request(method, path, body):
            raise RuntimeError(f"API GET {path} failed: status=500")

        store = Mock()
        store.get.return_value = "unknown"
        store.should_probe.return_value = True
        bridge = object.__new__(daemon.Bridge)
        bridge.cfg = dict(
            daemon.DEFAULT_CONFIG, bot_role_check_enabled=True,
            bot_role_probe_ttl_seconds=3600,
            bot_member_openids=[member])
        bridge.bot_openids = set()
        bridge.qq = SimpleNamespace(
            c=SimpleNamespace(request=fake_request))
        bridge._bot_role_store = lambda: store
        with self.assertLogs(daemon.logger, "DEBUG"):
            asyncio.run(bridge.get_bot_role(group, probe=True))
        snapshot = daemon.probe_stats_snapshot()
        self.assertEqual(snapshot["bot_role"]["http_5xx"], 1)
        self.assertEqual(snapshot["bot_role"]["permission_denied"], 0)

        bridge2 = object.__new__(daemon.Bridge)
        bridge2.cfg = dict(
            daemon.DEFAULT_CONFIG, identity_tracking_enabled=False,
            member_info_backoff_seconds=0)
        bridge2._identities = {}
        bridge2._save_identity_registry = Mock()
        bridge2.qq = SimpleNamespace(_req=AsyncMock(return_value={
            "username": "SecretNick"}))
        with self.assertLogs(daemon.logger, "INFO"):
            asyncio.run(bridge2._learn_member_name(group, member))
        snapshot = daemon.probe_stats_snapshot()
        self.assertEqual(snapshot["member_info"]["ok"], 1)
        self.assertEqual(snapshot["member_info"]["permission_denied"], 0)

        bridge2.gateway_down_since = None
        bridge2.started_at = daemon.time.time()
        bridge2._retract_handler = SimpleNamespace(
            latency_stats=lambda: {}, state_dir=daemon.STATE,
            cfg=bridge2.cfg, qq=bridge2.qq)
        bridge2.bot_openids = set()
        bridge2._msg_inflight = 0
        bridge2._msg_timeouts = 0
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(daemon, "INBOX", Path(tmp)):
            payload = bridge2.heartbeat_payload()
        self.assertEqual(payload["probe_stats"], snapshot)
        self.assertEqual(set(payload["probe_stats"]),
                         set(daemon._PROBE_SOURCES))
        for source in daemon._PROBE_SOURCES:
            self.assertEqual(set(payload["probe_stats"][source]),
                             set(daemon._PROBE_CATEGORIES))
            self.assertTrue(all(
                isinstance(value, int) and 0 <= value <= 1_000_000
                for value in payload["probe_stats"][source].values()))
        dumped = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(group, dumped)
        self.assertNotIn(member, dumped)
        self.assertNotIn("SecretNick", dumped)
        self.assertEqual(
            daemon._member_info_error_kind(RuntimeError("status=500")),
            "http_5xx")
        self.assertEqual(
            daemon._member_info_error_kind(RuntimeError("status=403")),
            "permission_denied")

    def test_install_sdk_log_filter_idempotent_and_setup_logging(self):
        root = logging.getLogger()
        handler = logging.Handler()
        handler.emit = lambda record: None
        root.addHandler(handler)
        sdk_logger = logging.getLogger(
            "qqbot_agent_sdk.test_redaction_install")
        try:
            daemon.install_sdk_log_filter()
            self.assertEqual(sum(
                isinstance(f, daemon._SDKLogRedactionFilter)
                for f in handler.filters), 1)
            self.assertEqual(sum(
                isinstance(f, daemon._SDKLogRedactionFilter)
                for f in sdk_logger.filters), 1)
            daemon.install_sdk_log_filter()
            self.assertEqual(sum(
                isinstance(f, daemon._SDKLogRedactionFilter)
                for f in handler.filters), 1)
            self.assertEqual(sum(
                isinstance(f, daemon._SDKLogRedactionFilter)
                for f in sdk_logger.filters), 1)
        finally:
            root.removeHandler(handler)
            for flt in list(sdk_logger.filters):
                if isinstance(flt, daemon._SDKLogRedactionFilter):
                    sdk_logger.removeFilter(flt)

        with tempfile.TemporaryDirectory() as tmp:
            file_handler = Mock()
            stream_handler = Mock()
            with patch.object(daemon, "LOGS", Path(tmp)), \
                    patch.object(
                        daemon, "install_sdk_log_filter") as install, \
                    patch.object(
                        logging, "FileHandler",
                        return_value=file_handler), \
                    patch.object(
                        logging, "StreamHandler",
                        return_value=stream_handler), \
                    patch.object(logging, "basicConfig") as basic:
                daemon.setup_logging()
            install.assert_called_once_with()
            basic.assert_called_once()
            file_handler.setLevel.assert_called_once_with(logging.INFO)
            stream_handler.setLevel.assert_called_once_with(logging.INFO)


if __name__ == "__main__":
    unittest.main()
