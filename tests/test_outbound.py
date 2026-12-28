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

    async def test_outbound_unicode_controls_stripped_end_to_end(self):
        emoji = '\U0001f468\u200d\U0001f469\u200d\U0001f467\ufe0f'
        raw = ('正文\x00\x85\ud800\udfff\u202e\u2066'
               '<\u200bqqbot-at-everyone />' + emoji)
        with self.assertLogs(daemon.logger, level='WARNING') as captured:
            await self.b._send_text_part(
                'group', 'g', raw, reply_to='m', markdown=False)
        sent = self.b.api.post_group_message.call_args.args[1].content
        self.assertEqual(sent, '正文' + emoji)
        self.assertEqual(sent.encode('utf-8'), ('正文' + emoji).encode('utf-8'))
        self.assertTrue(any('removed' in line for line in captured.output))
        self.assertFalse(any('正文' in line for line in captured.output))

        await self.b._send_stream_chunk(
            'u', dict(index=0, msg_id='m', seq=1), raw)
        streamed = self.b.api.request.call_args.args[1]['content_raw']
        self.assertEqual(streamed, '正文' + emoji)

        await self.b._send_proactive_part(
            'c2c', 'u', dict(kind='text', text=raw),
            wakeup=True, markdown=False)
        woken = self.b.api.request.call_args.args[1]['content']
        self.assertEqual(woken, '正文' + emoji)

    async def test_feedback_notify_no_recipient_waits(self):
        self.b.feedback = Mock()
        self.b.feedback.pending_feedback_notifications.return_value = [
            {'id': 'fb-abc123', 'title': 't'}]
        self.b.feedback.claim_feedback_notification.return_value = 1
        self.b.feedback.notification_plan.return_value = {
            'mode': 'broadcast', 'recipients': [], 'text': 'x',
            'allow_at_user': False,
        }
        with self.assertLogs(daemon.logger, level='INFO') as captured:
            await self.b._notify_completed_feedback(now=400.0)
        self.b.feedback.release_feedback_notification.assert_called_once_with(
            'fb-abc123')
        self.b.feedback.fail_feedback_notification.assert_not_called()
        self.b.api.post_c2c_message.assert_not_awaited()
        stats = self.b.feedback.record_notify_observability.call_args.args[0]
        self.assertEqual(stats['skipped_no_recipient'], 1)
        self.assertEqual(stats['messages_sent'], 0)
        self.assertEqual(
            self.b.feedback.record_notify_observability.call_args.kwargs,
            {'now': 400.0})
        summary = [
            line for line in captured.output
            if 'feedback_notify summary' in line]
        self.assertTrue(summary)
        self.assertIn('skipped_no_recipient=1', summary[0])
        self.assertFalse(any(
            'fb-abc123' in line for line in captured.output))

    async def test_feedback_notify_idle_records_observability(self):
        from features import FeedbackStore
        store = self.b.feedback = FeedbackStore(daemon.STATE)
        with patch.object(daemon.logger, 'info') as log_info:
            await self.b._notify_completed_feedback(now=7000.0)
        summary_calls = [
            call for call in log_info.call_args_list
            if call.args and 'feedback_notify summary' in str(call.args[0])]
        self.assertEqual(summary_calls, [])
        state_path = daemon.STATE / 'feedback_notify.json'
        state = json.loads(state_path.read_text(encoding='utf-8'))
        obs = state['observability']
        self.assertEqual(obs['runs'], 1)
        self.assertEqual(obs['updated_ts'], 7000.0)
        self.assertTrue(obs['updated_at'].endswith('+00:00'))
        self.assertEqual(set(obs['last'].values()), {0})
        self.assertEqual(len(obs['last']), 11)
        with patch.object(daemon.logger, 'info'):
            await self.b._notify_completed_feedback(now=7030.0)
        state2 = json.loads(state_path.read_text(encoding='utf-8'))
        self.assertEqual(state2['observability']['runs'], 2)
        self.assertEqual(
            state2['observability']['updated_ts'], 7030.0)
        self.assertEqual(set(state2['observability']['last'].values()), {0})
        # Guardian consumer can read the idle pass as available.
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'ops_self_heal_test', Path(daemon.__file__).parent /
            'ops' / 'self_heal.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        project = self.root / 'guardian_project'
        (project / 'state').mkdir(parents=True)
        (project / 'state' / 'feedback_notify.json').write_text(
            state_path.read_text(encoding='utf-8'), encoding='utf-8')
        metrics = module._feedback_notify_metrics(project)
        self.assertTrue(metrics['available'])
        self.assertEqual(metrics['runs'], 2)
        self.assertEqual(set(metrics['last'].values()), {0})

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
        obs = self.b.feedback.record_notify_observability.call_args.args[0]
        self.assertEqual(obs['chats_failed'], 1)
        self.assertEqual(obs['entries_failed'], 1)
        self.assertEqual(obs['messages_sent'], 0)
        self.assertEqual(obs['chats_sent'], 0)

    async def test_feedback_notice_batches_same_chat(self):
        from features import FeedbackStore
        store = self.b.feedback = FeedbackStore(daemon.STATE)
        group = "GROUPOIDTEST001"
        users = ("USEROIDTEST0001", "USEROIDTEST0001", "USEROIDTEST0002")
        ids = []
        for title, user in zip(
                ("图片上传失败", "语音消息乱码", "卡片按钮失效"), users):
            status, entry = store.add(
                "bug", title, "detail", "reason", scene="group",
                group_openid=group, speaker_openid=user,
                speaker_label="反馈人", max_per_hour=0)
            self.assertEqual(status, "recorded")
            ids.append(entry["id"])
        store.ack(ids, "done")
        await self.b._notify_completed_feedback(now=1000.0)
        self.assertEqual(self.b.api.post_group_message.await_count, 1)
        sent = self.b.api.post_group_message.call_args.args[1].content
        self.assertTrue(all(pid in sent for pid in ids))
        self.assertEqual(sent.count("<qqbot-at-user"), 2)
        self.assertIn(users[0], sent)
        self.assertIn(users[2], sent)
        self.assertIn("等3个问题", sent)
        self.assertLess(len(sent), 200)
        self.assertEqual(store.pending_feedback_notifications(), [])
        raw = (daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8")
        state = json.loads(raw)
        self.assertTrue(all(pid in state["notified"] for pid in ids))
        self.assertNotIn(group, raw)
        self.assertNotIn(users[0], raw)
        self.assertNotIn(users[2], raw)

    async def test_feedback_notice_batch_cap_defers_extra(self):
        from features import FeedbackStore
        store = self.b.feedback = FeedbackStore(daemon.STATE)
        self.b.cfg["feedback_notify_max_per_message"] = 3
        group = "GROUPOIDCAP0001"
        ids = []
        for title in ("图片上传失败", "语音消息乱码", "卡片按钮失效",
                      "夜间提醒延迟"):
            status, entry = store.add(
                "bug", title, "detail", "reason",
                scene="group", group_openid=group,
                speaker_openid="USEROIDCAP0001",
                speaker_label="反馈人", max_per_hour=0)
            self.assertEqual(status, "recorded")
            ids.append(entry["id"])
        store.ack(ids, "done")
        await self.b._notify_completed_feedback(now=2000.0)
        self.assertEqual(self.b.api.post_group_message.await_count, 1)
        first = self.b.api.post_group_message.call_args.args[1].content
        self.assertTrue(all(pid in first for pid in ids[:3]))
        self.assertNotIn(ids[3], first)
        self.assertEqual(
            [x["id"] for x in store.pending_feedback_notifications()],
            [ids[3]])
        await self.b._notify_completed_feedback(now=2001.0)
        self.assertEqual(self.b.api.post_group_message.await_count, 2)
        second = self.b.api.post_group_message.call_args.args[1].content
        self.assertIn(ids[3], second)
        self.assertEqual(store.pending_feedback_notifications(), [])

    async def test_feedback_notice_chat_hourly_limit_defers(self):
        from features import FeedbackStore
        store = self.b.feedback = FeedbackStore(daemon.STATE)
        self.b.cfg["feedback_notify_max_per_message"] = 1
        self.b.cfg["feedback_notify_max_chat_per_hour"] = 2
        group = "GROUPOIDLIMIT01"
        ids = []
        for title in ("图片上传失败", "语音消息乱码", "卡片按钮失效",
                      "夜间提醒延迟"):
            status, entry = store.add(
                "bug", title, "detail", "reason",
                scene="group", group_openid=group,
                speaker_openid="USEROIDLIMIT01",
                speaker_label="反馈人", max_per_hour=0)
            self.assertEqual(status, "recorded")
            ids.append(entry["id"])
        store.ack(ids, "done")
        await self.b._notify_completed_feedback(now=3000.0)
        await self.b._notify_completed_feedback(now=3010.0)
        self.assertEqual(self.b.api.post_group_message.await_count, 2)
        await self.b._notify_completed_feedback(now=3020.0)
        self.assertEqual(self.b.api.post_group_message.await_count, 2)
        self.assertEqual(
            [x["id"] for x in store.pending_feedback_notifications()],
            ids[2:])
        state = json.loads((daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8"))
        self.assertNotIn(ids[2], state["attempts"])
        self.assertNotIn(ids[3], state["attempts"])
        self.assertNotIn(group, json.dumps(state))
        await self.b._notify_completed_feedback(now=3000.0 + 3601.0)
        self.assertEqual(self.b.api.post_group_message.await_count, 3)
        recovered = self.b.api.post_group_message.call_args.args[1].content
        self.assertIn(ids[2], recovered)
        self.assertEqual(
            [x["id"] for x in store.pending_feedback_notifications()],
            [ids[3]])

    async def test_feedback_notify_observability_merged_and_deferred(self):
        from features import FeedbackStore
        store = self.b.feedback = FeedbackStore(daemon.STATE)
        self.b.cfg["feedback_notify_max_per_message"] = 3
        self.b.cfg["feedback_notify_max_chat_per_hour"] = 0
        group = "GROUPOIDOBS0001"
        titles = ("图片上传失败", "语音消息乱码", "卡片按钮失效",
                  "夜间提醒延迟")
        ids = []
        for title in titles:
            status, entry = store.add(
                "bug", title, "detail-secret", "reason",
                scene="group", group_openid=group,
                speaker_openid="USEROIDOBS0001",
                speaker_label="反馈人", max_per_hour=0)
            self.assertEqual(status, "recorded")
            ids.append(entry["id"])
        store.ack(ids, "done")
        with self.assertLogs(daemon.logger, level="INFO") as captured:
            await self.b._notify_completed_feedback(now=5000.0)
        state = json.loads((daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8"))
        obs = state["observability"]
        self.assertEqual(obs["runs"], 1)
        self.assertEqual(obs["last"], {
            "messages_sent": 1, "merged_messages": 1,
            "merged_entries": 3, "delayed_entries": 1,
            "delayed_per_message": 1, "delayed_rate_limit": 0,
            "chats_sent": 1, "chats_failed": 0,
            "entries_sent": 3, "entries_failed": 0,
            "skipped_no_recipient": 0,
        })
        summary_lines = [
            line for line in captured.output
            if "feedback_notify summary" in line]
        self.assertTrue(summary_lines)
        self.assertIn("merged_messages=1", summary_lines[0])
        self.assertIn("delayed_per_message=1", summary_lines[0])
        self.assertFalse(any(
            group in line or "USEROIDOBS0001" in line
            or any(title in line for title in titles)
            or "detail-secret" in line
            for line in captured.output))
        raw = (daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8")
        self.assertNotIn(group, raw)
        self.assertNotIn("USEROIDOBS0001", raw)
        self.assertFalse(any(title in raw for title in titles))
        self.assertNotIn("detail-secret", raw)
        with self.assertLogs(daemon.logger, level="INFO") as captured2:
            await self.b._notify_completed_feedback(now=5001.0)
        state2 = json.loads((daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8"))
        obs2 = state2["observability"]
        self.assertEqual(obs2["runs"], 2)
        self.assertEqual(obs2["last"]["messages_sent"], 1)
        self.assertEqual(obs2["last"]["merged_messages"], 0)
        self.assertEqual(obs2["last"]["merged_entries"], 0)
        self.assertEqual(obs2["last"]["delayed_entries"], 0)
        self.assertEqual(obs2["last"]["delayed_per_message"], 0)
        self.assertEqual(obs2["last"]["chats_sent"], 1)
        self.assertEqual(obs2["last"]["entries_sent"], 1)
        self.assertTrue(any(
            "feedback_notify summary" in line and "delayed=0" in line
            for line in captured2.output))
        self.assertEqual(store.pending_feedback_notifications(), [])

    async def test_feedback_notify_observability_rate_limit_recovery(self):
        from features import FeedbackStore
        store = self.b.feedback = FeedbackStore(daemon.STATE)
        self.b.cfg["feedback_notify_max_per_message"] = 1
        self.b.cfg["feedback_notify_max_chat_per_hour"] = 2
        group = "GROUPOIDOBS0002"
        titles = ("图片上传失败", "语音消息乱码", "卡片按钮失效",
                  "夜间提醒延迟")
        ids = []
        for title in titles:
            status, entry = store.add(
                "bug", title, "detail", "reason",
                scene="group", group_openid=group,
                speaker_openid="USEROIDOBS0002",
                speaker_label="反馈人", max_per_hour=0)
            self.assertEqual(status, "recorded")
            ids.append(entry["id"])
        store.ack(ids, "done")
        await self.b._notify_completed_feedback(now=6000.0)
        obs1 = json.loads((daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8"))["observability"]["last"]
        self.assertEqual((obs1["messages_sent"], obs1["chats_sent"]), (1, 1))
        self.assertEqual(
            (obs1["delayed_entries"], obs1["delayed_per_message"],
             obs1["delayed_rate_limit"]), (3, 3, 0))
        await self.b._notify_completed_feedback(now=6010.0)
        obs2 = json.loads((daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8"))["observability"]["last"]
        self.assertEqual(
            (obs2["delayed_entries"], obs2["delayed_per_message"],
             obs2["delayed_rate_limit"]), (2, 2, 0))
        self.assertEqual(obs2["chats_sent"], 1)
        await self.b._notify_completed_feedback(now=6020.0)
        obs3 = json.loads((daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8"))["observability"]["last"]
        self.assertEqual(obs3["messages_sent"], 0)
        self.assertEqual(obs3["chats_sent"], 0)
        self.assertEqual(
            (obs3["delayed_entries"], obs3["delayed_per_message"],
             obs3["delayed_rate_limit"]), (2, 0, 2))
        self.assertEqual(
            [x["id"] for x in store.pending_feedback_notifications()],
            ids[2:])
        recovered = self.b.api.post_group_message.await_count
        with self.assertLogs(daemon.logger, level="INFO") as captured:
            await self.b._notify_completed_feedback(now=6000.0 + 3601.0)
        self.assertEqual(self.b.api.post_group_message.await_count,
                         recovered + 1)
        state = json.loads((daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8"))
        obs4 = state["observability"]["last"]
        self.assertEqual(obs4["messages_sent"], 1)
        self.assertEqual(obs4["merged_messages"], 0)
        self.assertEqual(obs4["merged_entries"], 0)
        self.assertEqual(obs4["delayed_entries"], 1)
        self.assertEqual(obs4["delayed_per_message"], 1)
        self.assertEqual(obs4["delayed_rate_limit"], 0)
        self.assertEqual(obs4["chats_sent"], 1)
        self.assertEqual(obs4["entries_sent"], 1)
        self.assertEqual(state["observability"]["runs"], 4)
        sent = self.b.api.post_group_message.call_args.args[1].content
        self.assertIn(ids[2], sent)
        self.assertNotIn(ids[3], sent)
        self.assertEqual(
            [x["id"] for x in store.pending_feedback_notifications()],
            [ids[3]])
        self.assertTrue(any(
            "feedback_notify summary" in line
            and "delayed_per_message=1" in line
            for line in captured.output))
        with self.assertLogs(daemon.logger, level="INFO") as captured2:
            await self.b._notify_completed_feedback(now=6000.0 + 3611.0)
        state2 = json.loads((daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8"))
        obs5 = state2["observability"]["last"]
        self.assertEqual(obs5["messages_sent"], 1)
        self.assertEqual(obs5["delayed_entries"], 0)
        self.assertEqual(obs5["chats_sent"], 1)
        self.assertEqual(obs5["entries_sent"], 1)
        self.assertEqual(state2["observability"]["runs"], 5)
        self.assertEqual(store.pending_feedback_notifications(), [])
        sent5 = self.b.api.post_group_message.call_args.args[1].content
        self.assertIn(ids[3], sent5)
        self.assertTrue(any(
            "feedback_notify summary" in line and "delayed=0" in line
            for line in captured2.output))
        raw = (daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8")
        self.assertNotIn(group, raw)
        self.assertNotIn("USEROIDOBS0002", raw)
        self.assertFalse(any(title in raw for title in titles))
        self.assertFalse(any(
            group in line or "USEROIDOBS0002" in line
            or any(title in line for title in titles)
            for line in captured.output + captured2.output))

    async def test_feedback_notice_broadcast_fallback_real(self):
        from features import FeedbackStore
        (daemon.STATE / "identities.json").write_text(json.dumps({
            "g:GROUPFALLBACK01:MEMBER": "group member",
            "c:USERFALLBACK01": "private user",
        }), encoding="utf-8")
        store = self.b.feedback = FeedbackStore(daemon.STATE)
        with (self.root / "Problem.md").open("a", encoding="utf-8") as fh:
            fh.write(
                "\n### [x] fb-legacy77 — [P2][bug] 找不到人的旧问题\n"
                "- 状态: done\n")
        await self.b._notify_completed_feedback(now=4000.0)
        self.assertEqual(self.b.api.post_group_message.await_count, 1)
        self.assertEqual(self.b.api.post_c2c_message.await_count, 1)
        for call in (self.b.api.post_group_message,
                     self.b.api.post_c2c_message):
            sent = call.call_args.args[1].content
            self.assertIn("fb-legacy77", sent)
            self.assertNotIn("qqbot-at-user", sent)
        self.assertEqual(store.pending_feedback_notifications(), [])
        state = json.loads((daemon.STATE / "feedback_notify.json").read_text(
            encoding="utf-8"))
        self.assertEqual(
            state["notified"]["fb-legacy77"]["recipients"], 2)
        self.assertEqual(state["notified"]["fb-legacy77"]["mode"],
                         "broadcast")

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
