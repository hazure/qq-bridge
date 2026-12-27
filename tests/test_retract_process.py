"""Crash tests: an isolated Bridge process, real SDK parser and file queues."""
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch


async def child(steps):
    import daemon as d
    import retract_handler as rh

    def audit(event, args):
        if event in ('socket.connect', 'socket.getaddrinfo', 'socket.sendto'):
            os._exit(92)

    sys.addaudithook(audit)
    for folder in (d.STATE, d.INBOX, d.OUTBOX, d.DONE, d.ACTIONS):
        folder.mkdir(exist_ok=True)
    cfg = dict(d.DEFAULT_CONFIG, reply_backend='deepseek', allow_openids=['owner'],
               affection_enabled=False, moderation_enabled=False, typing=False,
               actions_enabled=True, action_allowlist=['recall_group'], heartbeat_seconds=0.05)
    b = d.Bridge('mock', AsyncMock(), cfg)
    b.qq = AsyncMock()
    b.api.post_group_message.return_value = {'id': 'notice'}
    b.api.post_c2c_message.return_value = {'id': 'notice'}
    b.api.request.return_value = {'id': 'chunk'}
    b._deepseek_reply = Mock(side_effect=AssertionError('model route'))
    b._judge_guarded = Mock(side_effect=AssertionError('judge route'))
    b.silence.remaining = Mock(return_value=0)
    mode = ''

    def crash():
        os.kill(os.getpid(), signal.SIGKILL)

    async def remote(chat, target):
        with (d.STATE / 'calls').open('a') as f:
            f.write(f'{chat}:{target}\n')
        if mode == 'reject':
            raise ConnectionRefusedError()
        if mode == 'timeout':
            raise RuntimeError('QQ Bot API timeout [/mock]') from TimeoutError()
        if mode == 'lost':
            crash()
        return {}

    b.qq.recall_group.side_effect = b.qq.recall_c2c.side_effect = remote
    record = dict(chat_id='g', group_openid='g', msg_id='src', user_openid='member')

    async def deliver(chat='g', command='command'):
        kind = 'C2C_MESSAGE_CREATE' if chat == 'owner' else 'GROUP_AT_MESSAGE_CREATE'
        await b.on_message_event(kind, dict(id=command, group_openid=chat, content='撤回上一条',
            author=dict(member_openid='owner', user_openid='owner', username='test')))

    for step in steps:
        if step in ('B', 'D'):
            b._track_own_message('group', 'g', {'id': step}, source_msg_id='src')
        elif step == 'deliver':
            await deliver()
        elif step == 'other':
            b._track_own_message('group', 'g2', {'id': 'X'}, source_msg_id='src')
            await deliver('g2')
        elif step in ('reject', 'lost', 'timeout'):
            mode = step
        elif step == 'restart':
            await b._recover_inbox()
        elif step == 'heartbeat':
            # Signal only after a complete heartbeat iteration, not a timer guess.
            class Tick(Exception):
                pass
            with patch.object(asyncio, 'sleep', side_effect=Tick):
                try:
                    await b.heartbeat_loop()
                except Tick:
                    pass
        elif step == 'decision':
            b._write_decision(record, {'content': 'secret'})
        elif step == 'confirm':
            original = b._retractions._confirm

            def fail(scene, chat, target, status):
                if status == 'pending_cleanup':
                    raise OSError('confirmation unavailable')
                original(scene, chat, target, status)

            with patch.object(b._retractions, '_confirm', fail):
                await deliver()
        elif step in ('action', 'moderate'):
            with patch.object(rh, 'retract_turn', side_effect=OSError('storage')):
                if step == 'action':
                    path = d.ACTIONS / 'a.json'
                    path.write_text(json.dumps(dict(action='recall_group',
                        args=dict(group_openid='g', message_id='src'))))
                    await b._handle_action_file(path)
                else:
                    b.silence.remaining.return_value = 1
                    b._bot_role_cached = Mock(return_value='admin')
                    await b._moderate_record(record, {'source': 'word'})
        elif step == 'stream':
            state = dict(index=0, seq=1, msg_id='src')
            await b._send_stream_chunk('owner', state, 'first')
            with patch('features.os.open', side_effect=OSError('buffer')):
                b._write_decision({'chat_id': 'owner', 'msg_id': 'src'}, {'content': 'secret'})
            if (d.STATE / 'decisions.jsonl').exists() or not b._retractions._writer._buf:
                raise AssertionError('failed append did not stay buffered')
            await deliver('owner')
            await b._send_stream_chunk('owner', state, 'last', done=True)
            if b._retractions.own_messages('c2c', 'owner'):
                raise AssertionError('late chunk restored a withdrawn target')
            b._retractions._writer.flush()
        elif step == 'late':
            b._write_decision({'chat_id': 'owner', 'msg_id': 'src'}, {'content': 'late'})
            if b.memories.add('user:owner', 'late memory', source_msg_id='src', source_chat_id='owner'):
                raise AssertionError('late memory')
        elif step == 'kill':
            crash()
        else:
            raise ValueError(step)


class Restart(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def phase(self, *steps):
        env = {k: os.environ[k] for k in ('PATH', 'TMPDIR', 'PREFIX', 'LD_LIBRARY_PATH') if k in os.environ}
        env.update(HOME=str(self.root), QQ_BRIDGE_HOME=str(self.root), QQ_BRIDGE_DECISION_BACKEND='rules_only')
        result = subprocess.run([sys.executable, '-B', '-m', 'tests.test_retract_process', *steps],
                                cwd=Path(__file__).resolve().parents[1], env=env,
                                timeout=25, capture_output=True, text=True)
        self.assertEqual(result.returncode, -signal.SIGKILL if steps[-1] == 'kill' else 0, result.stderr)

    def read(self, name):
        return (self.root / name).read_text()

    def task(self, folder):
        files = list((self.root / folder).glob('recall-*.json'))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text())

    def test_retry_and_done(self):
        self.phase('B', 'reject', 'deliver', 'D', 'kill')
        failed = self.task('inbox')
        self.phase('deliver', 'deliver', 'kill')
        done = self.task('done')
        self.phase('deliver', 'other')
        self.assertEqual(self.read('state/calls').splitlines(), ['g:B', 'g:B', 'g2:X'])
        self.assertEqual((failed['task_type'], failed['task_state'], done['task_state']),
                         ('retract_command', 'failed', 'done'))

    def test_reconnect(self):
        self.phase('B', 'reject', 'deliver', 'D', 'kill')
        record = self.task('inbox')
        record['received_at'] = '2020-01-01T00:00:00+00:00'
        next((self.root / 'inbox').glob('recall-*.json')).write_text(json.dumps(record))
        self.phase('restart')
        self.assertEqual(self.read('state/calls').splitlines(), ['g:B', 'g:B'])
        self.assertEqual(self.task('done')['task_state'], 'done')

    def test_empty(self):
        self.phase('deliver', 'kill')
        self.phase('B', 'deliver')
        self.assertFalse((self.root / 'state/calls').exists())
        self.assertEqual(self.task('done')['task_state'], 'done')

    def check_cleanup(self, *steps):
        self.phase('decision', *steps, 'kill')
        self.assertIn('secret', self.read('state/decisions.jsonl'))
        self.phase('heartbeat', 'heartbeat')
        self.assertEqual(len(self.read('state/calls').splitlines()), 1)
        self.assertEqual(json.loads(self.read('state/decisions.jsonl'))['content'], '[retracted]')

    def test_action(self):
        self.check_cleanup('action')
        self.assertFalse((self.root / 'actions/a.json').exists())
        result = json.loads(self.read('done/a.result.json'))
        self.assertTrue(result['ok'] and result['recalled'] and result['cleanup_pending'])

    def test_moderation(self):
        self.check_cleanup('moderate')
        row = json.loads(self.read('state/moderation.jsonl'))
        self.assertTrue(row['recalled'] and row['cleanup_pending'])

    def test_confirmation(self):
        self.check_cleanup('B', 'confirm')

    def test_unknown_remote(self):
        self.phase('B', 'lost', 'deliver', 'kill')
        bound = self.task('inbox')
        self.phase('D', 'heartbeat', 'deliver')
        self.assertEqual(self.read('state/calls').splitlines(), ['g:B'])
        self.assertEqual(bound['task_state'], 'bound_target')
        self.assertEqual(self.task('inbox')['task_state'], 'uncertain')

    def test_stream_buffer(self):
        self.phase('stream', 'late', 'kill')
        self.phase('late')
        self.assertEqual(self.read('state/calls').splitlines(), ['owner:chunk'])
        rows = self.read('state/decisions.jsonl').splitlines()
        self.assertEqual([json.loads(line)['content'] for line in rows], ['[retracted]'] * 3)

    def test_sdk_wrapped_timeout(self):
        self.phase('B', 'timeout', 'deliver', 'kill')
        self.phase('heartbeat', 'deliver')
        self.assertEqual(self.read('state/calls').splitlines(), ['g:B'])
        self.assertEqual(self.task('inbox')['task_state'], 'uncertain')


if __name__ == '__main__':
    asyncio.run(child(sys.argv[1:]))
