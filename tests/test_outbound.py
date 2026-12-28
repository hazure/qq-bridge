"""Exercise real message DTOs with fake transports and isolated queues."""
import ast
import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import daemon
from outbound_sender import OutboundSender

TAG = '＜q\u200bq\ufe0fb\u202eo\u0301t-at-everyone />'


class Delivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, QQ_BRIDGE_OFFLINE_SAFE='0'))
        for name in ('STATE', 'INBOX', 'OUTBOX', 'PROACTIVE', 'DONE'):
            path = self.root / name
            path.mkdir()
            self.enterContext(patch.object(daemon, name, path))
        b = self.b = object.__new__(daemon.Bridge)
        b.cfg = dict(daemon.DEFAULT_CONFIG)
        b.api = AsyncMock()
        b.api.request.return_value = {'id':'sent'}
        b.api.post_group_message.return_value = {'id':'sent'}
        b.qq = AsyncMock()
        b.ledger = Mock()
        b.ledger.next_seq.return_value = 7
        b._record_qq_error = Mock()
        b._progress_file = daemon.STATE / 'progress.json'
        b._recent = []
        b.uploader = AsyncMock()
        b.uploader.upload.return_value = 'file-info'

    def test_transport_boundary(self):
        tree = ast.parse(Path(daemon.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = ast.unparse(node.func)
                self.assertFalse(name.startswith(('self.api.', 'self.uploader.upload',
                                                  'self.qq.send_', 'self.qq.stream_',
                                                  'self.qq.recall_')), name)
        self.assertIs(daemon.Bridge._deliver_part, OutboundSender._deliver_part)

    async def test_stream_replace(self):
        st = dict(index=0, msg_id='m', seq=1)
        for text in ('a', 'a'+TAG+'b'):
            await self.b._send_stream_chunk('u',st,text)
        body = self.b.api.request.call_args.args[1]
        self.assertEqual(body['content_raw'],'ab')
        self.assertEqual(body['stream_msg_id'],'sent')
        self.assertEqual(daemon._pop_last_own_message('u')['source_msg_id'],'m')

    async def test_stream_failure_keeps_cursor(self):
        self.b.api.request.side_effect = OSError('down')
        st = dict(index=0, msg_id='m', seq=1)
        with self.assertRaises(OSError):
            await self.b._send_stream_chunk('u',st,'a'+TAG)
        self.assertEqual(st['index'],0)
        self.assertEqual(self.b.api.request.call_args.args[1]['content_raw'],'a')

    async def test_plain_outbox(self):
        record = dict(scene='group',chat_id='g',received_at=datetime.now(timezone.utc).isoformat())
        (daemon.INBOX/'m.json').write_text(json.dumps(record))
        path = daemon.OUTBOX/'m.json'
        path.write_text(json.dumps({'reply':'ok'+TAG}))
        await self.b._handle_outbox_file(path)
        self.assertEqual(self.b.api.post_group_message.call_args.args[1].content, 'ok')
        self.assertTrue((daemon.DONE/'m.SENT').exists())

    async def test_quote(self):
        await self.b._send_text_part('group','g','yes'+TAG,reply_to='m',markdown=False,quote_ref='ref')
        body = self.b.api.request.call_args.args[1]
        self.assertEqual(body['message_reference'],{'message_id':'ref'})
        self.assertEqual(body['content'],'yes')

    async def test_markdown_downgrade(self):
        send = self.b.api.post_group_message
        send.side_effect = [OSError('markdown rejected'), {'id':'sent'}]
        await self.b._send_text_part('group','g','**ok**'+TAG,reply_to='m',markdown=True)
        first, second = [c.args[1] for c in send.await_args_list]
        self.assertEqual(first.markdown.content,'**ok**')
        self.assertEqual(second.content,'ok')
        self.assertEqual(first.msg_seq, second.msg_seq)

    async def test_media_hash(self):
        path = self.root/'private.PNG'
        path.write_bytes(b'fixture')
        await self.b._send_media_part('group','g',{'kind':'image','path':str(path)},
                                      text='caption'+TAG,reply_to='m',markdown=False)
        self.assertEqual(self.b.uploader.upload.call_args.args[-1],
                         hashlib.sha256(b'fixture').hexdigest()+'.png')
        self.assertEqual(self.b.api.post_group_message.call_args.args[1].content,'caption')

    async def test_missing_media(self):
        with self.assertRaises(ValueError):
            await self.b._upload_media('group','g',{'kind':'image','path':str(self.root/'missing')})
        self.b.uploader.upload.assert_not_awaited()

    async def test_card(self):
        await self.b._send_card_part('group','g',dict(title='title'+TAG,description='desc'+TAG,
            pic_url='https://example.com/image',url='https://example.com'),reply_to='m')
        card = self.b.api.request.call_args.args[1]['card']['content']
        self.assertEqual((card['title'],card['description']),('title','desc'))

    async def test_card_fallback(self):
        self.b.api.request.side_effect = OSError('rejected')
        await self.b._send_card_part('group','g',dict(fallback_markdown='link'+TAG,
            pic_url='https://example.com/image',url='https://example.com'),reply_to='m')
        self.assertEqual(self.b.api.post_group_message.call_args.args[1].markdown.content,'link')

    async def test_feedback_notice_direct_keeps_at(self):
        self.b.feedback = Mock()
        self.b.feedback.pending_feedback_notifications.return_value = [
            {'id': 'fb-abc123', 'title': 't'}]
        self.b.feedback.claim_feedback_notification.return_value = 1
        self.b.feedback.notification_plan.return_value = {
            'mode': 'direct',
            'recipients': [('group', 'g')],
            'text': '<qqbot-at-user id="u1" /> 你反馈的「t」已处理好了（fb-abc123）',
            'allow_at_user': True,
        }
        await self.b._notify_completed_feedback()
        sent = self.b.api.post_group_message.call_args.args[1].content
        self.assertIn('<qqbot-at-user id="u1" />', sent)
        self.assertNotIn(TAG, sent)
        self.b.feedback.complete_feedback_notification.assert_called_once_with(
            'fb-abc123', 'direct', 1, self.b.feedback.claim_feedback_notification.call_args.args[1])

    async def test_feedback_notice_broadcast_strips_at(self):
        self.b.feedback = Mock()
        self.b.feedback.pending_feedback_notifications.return_value = [
            {'id': 'fb-abc123', 'title': 't'}]
        self.b.feedback.claim_feedback_notification.return_value = 1
        self.b.feedback.notification_plan.return_value = {
            'mode': 'broadcast',
            'recipients': [('c2c', 'u1')],
            'text': '之前反馈的「t」已处理好了（fb-abc123）<qqbot-at-user id="u1" />',
            'allow_at_user': False,
        }
        await self.b._notify_completed_feedback()
        sent = self.b.api.post_c2c_message.call_args.args[1].content
        self.assertNotIn('qqbot-at-user', sent)
        self.assertIn('fb-abc123', sent)

    async def test_ordinary_text_strips_at(self):
        await self.b._send_text_part(
            'group', 'g', 'ok<qqbot-at-user id="u1" />',
            reply_to=None, markdown=False)
        sent = self.b.api.post_group_message.call_args.args[1].content
        self.assertEqual(sent, 'ok')

    async def test_feedback_notify_no_recipient_waits(self):
        self.b.feedback = Mock()
        self.b.feedback.pending_feedback_notifications.return_value = [
            {'id': 'fb-abc123', 'title': 't'}]
        self.b.feedback.claim_feedback_notification.return_value = 1
        self.b.feedback.notification_plan.return_value = {
            'mode': 'broadcast', 'recipients': [], 'text': 'x',
            'allow_at_user': False,
        }
        await self.b._notify_completed_feedback()
        self.b.feedback.release_feedback_notification.assert_called_once_with(
            'fb-abc123')
        self.b.feedback.fail_feedback_notification.assert_not_called()
        self.b.api.post_c2c_message.assert_not_awaited()

    async def test_feedback_notify_failure_bounded(self):
        self.b.feedback = Mock()
        self.b.feedback.pending_feedback_notifications.return_value = [
            {'id': 'fb-abc123', 'title': 't'}]
        self.b.feedback.claim_feedback_notification.return_value = 2
        self.b.feedback.notification_plan.return_value = {
            'mode': 'broadcast',
            'recipients': [('group', 'secret-group')],
            'text': 'x<qqbot-at-user id="u1" />',
            'allow_at_user': False,
        }
        self.b.api.post_group_message.side_effect = OSError('down')
        self.b.cfg['feedback_notify_max_attempts'] = 3
        with self.assertLogs(daemon.logger, level='WARNING') as captured:
            await self.b._notify_completed_feedback()
        self.b.feedback.fail_feedback_notification.assert_called_once()
        self.assertTrue(any(
            'feedback notice fb-abc123 failed' in line
            for line in captured.output))
        self.assertFalse(any(
            'secret-group' in line or 'u1' in line
            for line in captured.output))

    async def test_reminder(self):
        self.b.reminders = Mock()
        self.b.reminders.claim_due.return_value = ([dict(id='r',chat_id='g',content='due'+TAG)],[])
        self.b.silence = Mock()
        self.b.silence.remaining.return_value = 0
        with patch('daemon.asyncio.sleep', side_effect=asyncio.CancelledError), self.assertRaises(asyncio.CancelledError):
            await self.b.reminder_loop()
        self.assertEqual(self.b.api.post_group_message.call_args.args[1].content,'due')
        self.b.reminders.mark.assert_called_once_with('r','sent')

    async def test_proactive(self):
        path = daemon.PROACTIVE/'p.json'
        path.write_text(json.dumps(dict(scene='group',target='g',content='notice'+TAG)))
        await self.b._handle_proactive_file(path)
        self.assertEqual(self.b.api.post_group_message.call_args.args[1].content,'notice')
        self.assertTrue((daemon.DONE/'p.SENT').exists())

    async def test_proactive_denied(self):
        for cfg in ({'proactive_enabled':False}, {'runtime_mode':'offline_safe'}):
            self.b.cfg = cfg
            with self.assertRaises(PermissionError):
                await self.b._send_proactive_part('c2c','u',dict(kind='text',text='x'),wakeup=True,markdown=False)
        self.b.api.request.assert_not_awaited()

    async def test_wakeup(self):
        await self.b._send_proactive_part('c2c','u',dict(kind='text',text='wake'+TAG),wakeup=True,markdown=False)
        self.assertEqual(self.b.api.request.call_args.args[1]['content'],'wake')

    async def test_action(self):
        self.b.cfg['action_allowlist'] = ['send_group']
        await self.b._dispatch_action('send_group',dict(group_openid='g',content='hello'+TAG))
        self.b.qq.send_group.assert_awaited_once_with(group_openid='g',content='hello')
