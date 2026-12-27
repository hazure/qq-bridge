"""Offline M2 contracts: real Bridge queues, isolated state and fake QQ."""
import ast
import asyncio
import importlib.util
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

import daemon
import outbound_sender
from features import MemoryStore


SCENES = {'group': 'group_openid', 'c2c': 'openid', 'guild': 'channel_id', 'dm': 'guild_id'}
RECALL = {'recall_' + scene for scene in SCENES}


class Boundary(unittest.TestCase):
    def test_recall_api(self):
        for module in (daemon, outbound_sender):
            tree = ast.parse(Path(module.__file__).read_text())
            violations = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr in RECALL:
                    violations.append((node.lineno, node.attr))
                if not isinstance(node, ast.Call):
                    continue
                name = ast.unparse(node.func).split('.')[-1]
                if name == 'getattr' and len(node.args) >= 2:
                    key = node.args[1]
                    if (isinstance(key, ast.Constant) and key.value in RECALL
                            or isinstance(key, (ast.JoinedStr, ast.BinOp)) and 'recall_' in ast.unparse(key)):
                        violations.append((node.lineno, ast.unparse(key)))
                if name in {'retract_turn', 'mark_decisions_retracted', 'retract_matching',
                            '_pop_last_own_message'} or name in RECALL:
                    violations.append((node.lineno, name))
                if name == 'delete' or (name in {'request', '_req', 'Route'} and any(
                        isinstance(arg, ast.Constant) and arg.value == 'DELETE'
                        for arg in ast.walk(node))):
                    violations.append((node.lineno, name))
            with self.subTest(module=module.__name__):
                self.assertEqual(violations, [])

    def test_storage_boundary(self):
        for module in (daemon, outbound_sender):
            tree = ast.parse(Path(module.__file__).read_text())
            aliases = set()

            def decision(expr):
                return any(isinstance(n, ast.Constant) and isinstance(n.value, str)
                           and 'decisions.jsonl' in n.value
                           or isinstance(n, (ast.Name, ast.Attribute)) and ast.unparse(n) in aliases
                           for n in ast.walk(expr))

            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and decision(node.value):
                    aliases.update(ast.unparse(t) for t in node.targets)
            violations = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and node.value == 'own_messages.json':
                    violations.append((node.lineno, node.value))
                if not isinstance(node, ast.Call) or not decision(node):
                    continue
                name = ast.unparse(node.func).split('.')[-1]
                if name == 'open':
                    modes = node.args[1:] if isinstance(node.func, ast.Name) else list(node.args)
                    modes += [kw.value for kw in node.keywords if kw.arg == 'mode']
                    if not modes or all(isinstance(m, ast.Constant) and m.value in ('r', 'rb', 'rt')
                                        for m in modes):
                        continue
                if name in {'AsyncJsonlWriter', 'open', 'write', 'write_text', 'write_bytes',
                            'replace', 'rename', '_write_json_atomic', 'append_jsonl', 'rotate'}:
                    violations.append((node.lineno, name))
            with self.subTest(module=module.__name__):
                self.assertEqual(violations, [])


class Retraction(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, QQ_BRIDGE_OFFLINE_SAFE='0'))
        for name in ('STATE', 'INBOX', 'OUTBOX', 'PROACTIVE', 'DONE', 'ACTIONS'):
            path = Path(tmp.name) / name
            path.mkdir()
            self.enterContext(patch.object(daemon, name, path))
        self.qq = AsyncMock()
        self.qq.recall_group.return_value = {}
        self.b = self.bridge()
        self.cmd = dict(scene='group', chat_id='g', group_openid='g',
                        user_openid='owner', msg_id='command')
        self.log = daemon.STATE / 'decisions.jsonl'
        self.tracking = daemon.STATE / 'own_messages.json'
        self.store = MemoryStore(daemon.STATE)

    def bridge(self):
        b = object.__new__(daemon.Bridge)
        b.cfg = dict(daemon.DEFAULT_CONFIG, decisions_log_max_bytes=2048,
                     decisions_log_backups=128, actions_enabled=True,
                     action_allowlist=['recall_' + scene for scene in SCENES])
        b.qq = self.qq
        b.api = AsyncMock()
        b.api.post_group_message.return_value = {'id': 'notice'}
        b.ledger = Mock()
        b.ledger.next_seq.return_value = 7
        b._record_qq_error = Mock()
        b._progress_file = daemon.STATE / 'progress.json'
        b._recent = []
        b.uploader = AsyncMock()
        return b

    def track(self, target='sent', source='src', chat='g'):
        self.b._track_own_message('group', chat, {'id': target}, 'private-preview', source_msg_id=source)

    def ids(self, chat='g'):
        return [e['id'] for e in json.loads(self.tracking.read_text()).get(chat, [])]

    def write(self, msg='src', chat='g', **fields):
        self.b._write_decision(dict(chat_id=chat, msg_id=msg),
                               dict(msg_id=msg, content='snippet', **fields))

    def files(self):
        return [self.log] + [p for p in daemon.STATE.glob('decisions.jsonl.*')
                             if p.suffix[1:].isdigit()]

    def rows(self):
        return [json.loads(line) for p in self.files() for line in p.read_text().splitlines()]

    def memory(self, mid, chat='g', msg='src'):
        entry = dict(id=mid, text='same words', status='active', at=time.time(),
                     expires_at=time.time() + 3600)
        if chat:
            entry['source_chat_id'] = chat
        if msg:
            entry['source_msg_id'] = msg
        return entry

    async def test_outbox_success_and_legacy_tracking(self):
        daemon._track_own_message('group', 'g', {'id': 'old'}, 'old')
        self.track(chat='other')
        record = dict(self.cmd, msg_id='src', received_at=datetime.now(timezone.utc).isoformat())
        (daemon.INBOX / 'src.json').write_text(json.dumps(record))
        path = daemon.OUTBOX / 'src.json'
        path.write_text(json.dumps({'reply': 'private-preview'}))
        self.b.api.post_group_message.return_value = {'id': 'sent', 'ext_info': {'ref_idx': '42'}}
        await self.b._handle_outbox_file(path)
        self.assertTrue((daemon.DONE / 'src.SENT').exists())
        last = json.loads(self.tracking.read_text())['g'][-1]
        self.assertEqual((last['id'], last['source_msg_id'], last['ref_idx']), ('sent', 'src', '42'))
        with patch.object(logging.Logger, 'info') as info:
            await self.b._recall_last_own(self.cmd)
        self.qq.recall_group.assert_awaited_once_with('g', 'sent')
        self.b.api.post_group_message.assert_awaited_once()
        self.assertEqual(self.ids(), ['old'])
        self.assertEqual(self.ids('other'), ['sent'])
        self.assertEqual(daemon._pop_last_own_message('g')['id'], 'old')
        self.assertNotIn('private-preview', str(info.call_args_list))

    async def test_failure_notice_and_retry_after_new_send(self):
        self.track('old', 'prev')
        self.track()
        self.write()
        self.store.path.write_text(json.dumps({'group:g': [self.memory('m')]}))
        self.qq.recall_group.side_effect = [ConnectionRefusedError('offline'), {}]
        await self.b._recall_last_own(self.cmd)
        self.b.api.post_group_message.assert_awaited_once()
        self.assertFalse(self.rows()[0].get('retracted'))
        self.assertEqual(json.loads(self.store.path.read_text())['group:g'][0]['status'], 'active')
        before = self.ids()
        self.track('new', 'later')
        await self.bridge()._recall_last_own(self.cmd)
        self.assertEqual(self.qq.recall_group.await_args_list, [call('g', 'sent')] * 2)
        self.assertEqual(before, ['old', 'sent'])
        self.assertEqual(self.ids(), ['old', 'new'])
        self.assertTrue(self.rows()[0]['retracted'])
        self.assertEqual(json.loads(self.store.path.read_text())['group:g'][0]['status'], 'deleted')

    async def test_concurrent_duplicate_and_restart(self):
        self.track('old', 'prev')
        self.track()
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return {}

        self.qq.recall_group.side_effect = delayed
        first = asyncio.create_task(self.b._recall_last_own(self.cmd))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = asyncio.create_task(self.b._recall_last_own(dict(self.cmd)))
            asyncio.get_running_loop().call_soon(release.set)
            await asyncio.wait_for(asyncio.gather(first, second), 5)
        finally:
            release.set()
        restarted = self.bridge()
        await restarted._recall_last_own(self.cmd)
        self.qq.recall_group.assert_awaited_once_with('g', 'sent')
        self.b.api.post_group_message.assert_not_awaited()
        restarted.api.post_group_message.assert_not_awaited()
        self.assertEqual(self.ids(), ['old'])
        await restarted._recall_last_own(dict(self.cmd, msg_id='next'))
        self.assertEqual(self.qq.recall_group.await_args_list[-1], call('g', 'old'))

    async def test_memory_all_scopes_and_provenance(self):
        data = {'group:g': [self.memory('a')], 'user:someone': [self.memory('b')],
                'group:other': [self.memory('foreign', 'other')],
                'user:owner': [self.memory('legacy', None), self.memory('missing', msg=None),
                               self.memory('unrelated', msg='src2')]}
        self.store.path.write_text(json.dumps(data))
        self.track()
        await self.b._recall_last_own(self.cmd)
        saved = json.loads(self.store.path.read_text())
        states = {e['id']: e['status'] for entries in saved.values() for e in entries}
        self.assertEqual(states, {e['id']: 'deleted' if e['id'] in ('a', 'b') else 'active'
                                  for entries in data.values() for e in entries})
        for read in (self.store.search, self.store.relevant_entries):
            self.assertEqual(read(['group:g', 'user:someone'], 'same words'), [])
            self.assertEqual(read(['group:other'], 'same words')[0]['id'], 'foreign')

    async def test_exact_pair_all_generations(self):
        self.track()
        fields = ('content', 'content_display', 'sender', 'sender_label', 'human_readable', 'ranked')
        hit = dict.fromkeys(fields, 'private')
        hit.update(chat_id='g', msg_id='src')
        untouched = [dict(hit, chat_id='other'), dict(msg_id='src'),
                     *[dict(hit, msg_id=m) for m in ('src2', 'sent', 'command')]]
        paths = [self.log] + [daemon.STATE / f'decisions.jsonl.{i}' for i in range(1, 12)]
        for p in paths:
            rows = [hit, dict(group_openid='g', msg_id='src'), *untouched]
            p.write_text('bad-line\n' + ''.join(json.dumps(row) + '\n' for row in rows))
        await self.b._recall_last_own(self.cmd)
        for p in paths:
            bad, *lines = p.read_text().splitlines()
            self.assertEqual(bad, 'bad-line')
            current, legacy, *rest = map(json.loads, lines)
            self.assertEqual(rest, untouched)
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            for row in (current, legacy):
                self.assertTrue(row['retracted'])
                self.assertTrue(row['retracted_at'])
                self.assertTrue(row['retract_reason'])
            self.assertEqual([current[k] for k in fields], ['[retracted]'] * len(fields))

    async def test_local_failure_resumes_without_second_qq_request(self):
        self.track('old', 'prev')
        self.track()
        self.write()
        self.store.path.write_text(json.dumps({'group:g': [self.memory('m')]}))
        replace = os.replace

        def fail_memory(src, dst, **kwargs):
            if Path(dst) == self.store.path:
                raise OSError('memory unavailable')
            return replace(src, dst, **kwargs)

        with patch('os.replace', side_effect=fail_memory):
            await self.b._recall_last_own(self.cmd)
        stamp = self.rows()[0]['retracted_at']
        self.assertEqual(json.loads(self.store.path.read_text())['group:g'][0]['status'], 'active')
        await self.bridge()._recall_last_own(self.cmd)
        self.qq.recall_group.assert_awaited_once_with('g', 'sent')
        self.assertEqual(self.rows()[0]['retracted_at'], stamp)
        self.assertEqual(json.loads(self.store.path.read_text())['group:g'][0]['status'], 'deleted')
        self.assertEqual(self.ids(), ['old'])

    async def test_actions_and_moderation_route_through_handler(self):
        routed = []
        expected = []
        # Run every queue even on the pre-M2 tree. Missing delegation must fail.
        if importlib.util.find_spec('retract_handler') is not None:
            from retract_handler import RetractHandler
            original = RetractHandler.recall

            async def observe(handler, scene, chat_id, msg_id, *, hidetip=False):
                routed.append((scene, chat_id, msg_id, hidetip))
                return await original(handler, scene, chat_id, msg_id, hidetip=hidetip)

            self.enterContext(patch.object(RetractHandler, 'recall', observe))
        for scene, key in SCENES.items():
            with self.subTest(scene=scene):
                name = 'recall_' + scene
                sdk = getattr(self.qq, name)
                sdk.return_value = {'target': scene}
                hidden = scene in ('guild', 'dm')
                args = {key: scene, 'message_id': 'target'}
                if hidden:
                    args['hidetip'] = True
                if scene == 'group':
                    self.track('target', 'src', scene)
                self.write('src' if scene == 'group' else 'target', scene)
                path = daemon.ACTIONS / f'{name}.json'
                path.write_text(json.dumps(dict(action=name, args=args)))
                await self.b._handle_action_file(path)
                result = json.loads((daemon.DONE / f'{name}.result.json').read_text())
                self.assertFalse(path.exists())
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['result'], sdk.return_value)
                expected.append((scene, scene, 'target', hidden))
                sdk.assert_awaited_once()
        self.b._moderation_hits = {}
        self.b._bot_role_cached = Mock(return_value='admin')
        self.b.silence = Mock()
        self.b.silence.remaining.return_value = 10
        self.write('member')
        await self.b._moderate_record(dict(self.cmd, msg_id='member'), {'source': 'word'})
        expected.append(('group', 'g', 'member', False))
        for cfg in ({'actions_enabled': False}, {'runtime_mode': 'offline_safe'}):
            with patch.dict(self.b.cfg, cfg), self.assertRaises(PermissionError):
                await self.b._dispatch_action('recall_group', dict(group_openid='g', message_id='denied'))
        self.assertEqual(self.qq.recall_group.await_count, 2)
        with self.subTest(entry='RetractHandler.recall'):
            self.assertEqual(routed, expected)
        with self.subTest(entry='linked decisions'):
            self.assertCountEqual([r['chat_id'] for r in self.rows() if r.get('retracted')],
                                  [*SCENES, 'g'])
            self.assertEqual(self.ids('group'), [])

    async def test_late_source_and_failed_buffer(self):
        self.track()
        with patch('features.os.open', side_effect=OSError('disk unavailable')):
            self.write()
        await self.b._recall_last_own(self.cmd)
        self.write()
        self.write(chat='other')
        self.assertEqual([r['content'] for r in self.rows()],
                         ['[retracted]', '[retracted]', 'snippet'])
        self.assertFalse(self.store.add('group:g', 'late text', source_chat_id='g', source_msg_id='src'))
        self.assertTrue(self.store.add('group:g', 'other text', source_chat_id='other', source_msg_id='src'))
        old = self.store.relevant_entries(['group:g'], 'other')[0]
        self.assertIsNone(self.store.update(['group:g'], old['id'], 'late correction',
                                            source_chat_id='g', source_msg_id='src'))

    async def test_empty_and_stream_action(self):
        await self.b._recall_last_own(self.cmd)
        self.track()
        await self.b._recall_last_own(self.cmd)
        self.qq.recall_group.assert_not_awaited()
        self.b.cfg['action_allowlist'].append('stream_c2c_message')
        self.qq.stream_c2c_message.return_value = {'id': 'chunk'}
        await self.b._dispatch_action('stream_c2c_message', {'openid': 'u', 'body': {'msg_id': 'src'}})
        self.assertEqual(self.b._retractions.own_messages('c2c', 'u')[0]['source_msg_id'], 'src')

    async def test_scoped_real_ingress_retry(self):
        self.track()
        self.track('separate', 'src', 'other')
        b = self.b
        b.cfg.update(reply_backend='deepseek', allow_openids=['owner'],
                     affection_enabled=False, silence_enabled=False, identity_tracking_enabled=False)
        b.bot_openids = {'bot'}
        b._bot_aliases = Mock(return_value=(['Aya'], []))
        b._moderation_check = AsyncMock(return_value=None)
        b.parser = Mock()
        event = b.parser.parse.return_value
        event.chat_scope, event.chat_id = 'group', 'g'
        event.content, event.message_id = '撤回上一条', 'command'
        event.user_id, event.message_type = 'owner', 'text'
        event.attachments, event.msg_elements = [], []
        self.qq.recall_group.side_effect = [ConnectionRefusedError('offline'), {}, {}]
        for chat in ('g', 'other', 'g', 'g'):
            event.chat_id = chat
            await b.on_message_event('GROUP_AT_MESSAGE_CREATE', {'author': {'username': 'sender'}})
            if self.qq.recall_group.await_count == 1:
                self.track('later', 'different')
        self.assertEqual(self.qq.recall_group.await_args_list,
                         [call('g', 'sent'), call('other', 'separate'), call('g', 'sent')])
        self.assertEqual(self.ids(), ['later'])

    async def test_reconnect_resumes_command_not_model(self):
        self.track()
        path = daemon.INBOX / 'command.json'
        record = dict(self.cmd, recall_authorized=True, mentions_bot=True,
                      received_at=datetime.now(timezone.utc).isoformat())
        path.write_text(json.dumps(record))
        self.qq.recall_group.side_effect = [ConnectionRefusedError('offline'), {}]
        await self.b._resume_recall(path, record)
        self.track('later', 'different')
        restarted = self.bridge()
        restarted._deepseek_reply = AsyncMock()
        with patch('daemon.asyncio.sleep', new_callable=AsyncMock):
            await restarted._recover_inbox()
        restarted._deepseek_reply.assert_not_called()
        self.assertEqual(self.qq.recall_group.await_args_list, [call('g', 'sent')] * 2)
        self.assertTrue((daemon.DONE / path.name).exists())

    async def test_first_confirmation_failure_restart_and_action_cleanup(self):
        import retract_handler as rh
        self.write('target')
        path = daemon.ACTIONS / 'withdraw.json'
        path.write_text(json.dumps(dict(action='recall_group', args=dict(group_openid='g', message_id='target'))))
        original = rh.RetractHandler._confirm

        def fail_first(handler, scene, chat, target, status):
            if status == 'pending_cleanup':
                raise OSError('no space')
            return original(handler, scene, chat, target, status)

        with patch.object(rh.RetractHandler, '_confirm', fail_first):
            await self.b._handle_action_file(path)
        self.assertFalse(path.exists())
        self.assertTrue(json.loads((daemon.DONE / 'withdraw.result.json').read_text())['pending_cleanup'])
        import subprocess, sys
        subprocess.run([sys.executable, '-c',
                        'import asyncio,sys; from retract_handler import RetractHandler; '
                        'asyncio.run(RetractHandler(sys.argv[1], {}, None).recover_pending())',
                        str(daemon.STATE)], check=True)
        self.assertTrue(self.rows()[0]['retracted'])
        await self.bridge()._retractions.recall('group', 'g', 'target')
        self.qq.recall_group.assert_awaited_once()

    async def test_interrupted_request_not_sent_twice(self):
        self.track()
        self.qq.recall_group.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.b._recall_last_own(self.cmd)
        status = await self.bridge()._retractions.recall_last_own(self.cmd)
        self.assertEqual(status, 'uncertain')
        self.qq.recall_group.assert_awaited_once()

    async def test_six_writers_rotate_and_retract_600_numbers(self):
        barrier = threading.Barrier(7, timeout=15)
        writers = [self.bridge() for _ in range(6)]

        def produce(index):
            for batch in range(10):
                barrier.wait()
                for offset in range(10):
                    number = index * 100 + batch * 10 + offset
                    msg = f'n{number}'
                    writers[index]._write_decision(dict(chat_id='g', msg_id=msg),
                                                   dict(number=number, msg_id=msg, content='keep'))
                barrier.wait()

                writers[index]._write_decision(dict(chat_id='g', msg_id=f'source{batch}'),
                                               dict(late=index, content='late'))

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(produce, i) for i in range(6)]
            try:
                for batch in range(10):
                    src = f'source{batch}'
                    self.write(src)
                    self.track(f'sent{batch}', src)
                    barrier.wait()
                    await self.b._recall_last_own(dict(self.cmd, msg_id=f'cmd{batch}'))
                    barrier.wait()
            finally:
                if barrier.n_waiting:
                    barrier.abort()
            for future in futures:
                future.result()
        self.assertGreater(len(self.files()), 3)
        rows = self.rows()
        numbered = [r for r in rows if 'number' in r]
        self.assertEqual(sorted(r['number'] for r in numbered), list(range(600)))
        self.assertTrue(all(r['content'] == 'keep' and not r.get('retracted') for r in numbered))
        targets = [r for r in rows if 'number' not in r]
        self.assertCountEqual([r['msg_id'] for r in targets if 'late' not in r],
                              [f'source{i}' for i in range(10)])
        self.assertCountEqual([(r['msg_id'], r['late']) for r in targets if 'late' in r],
                              [(f'source{i}', j) for i in range(10) for j in range(6)])
        self.assertTrue(all(r['retracted'] and r['content'] == '[retracted]' for r in targets))
        self.assertEqual(self.qq.recall_group.await_count, 10)
