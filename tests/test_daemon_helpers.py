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
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import daemon  # noqa: E402
import features

ROOT = Path(__file__).resolve().parents[1]


class TestExplicitLookup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(daemon, STATE=root, OUTBOX=root))
        self.enterContext(patch.dict(os.environ, QQ_BRIDGE_OFFLINE_SAFE='0'))
        bridge = self.bridge = object.__new__(daemon.Bridge)
        bridge.cfg = dict(daemon.DEFAULT_CONFIG, bot_role_check_enabled=False,
                          tools={p: {'enabled': True, 'allowFrom': ['*']}
                                   for p in ('web', 'vision')})
        bridge._recent = []
        bridge._pending_replies = []
        bridge._feature_prompt_suffix = Mock(return_value='')
        bridge._build_generation_context = Mock(return_value=('context', []))
        bridge._deepseek_chat = AsyncMock(return_value={'content': '已查到结果'})
        bridge.silence = Mock()
        bridge.silence.remaining.return_value = 0
        bridge.timezones = {}
        bridge.memories = bridge.stickers = bridge.reminders = None
        self.record = dict(scene='group', chat_id='room', group_openid='room',
                           user_openid='member', msg_id='source',
                           content='<@BOT> /tool web_search {"query":"原始 关键词"}')

    def context_bridge(self):
        bridge = self.bridge
        del bridge._build_generation_context, bridge._feature_prompt_suffix
        bridge.cfg.update(identity_tracking_enabled=False, affection_enabled=False)
        bridge.memories = features.MemoryStore(daemon.STATE)
        self.record.update(content='今天又坐牢了', sender_label='甲', mentions_bot=True)
        return bridge

    def test_context_memory_is_local_and_bounded(self):
        bridge = self.context_bridge()
        for scope, text in [('user:member', '私聊专属约定'), ('group:other', '别群的事')]:
            bridge.memories.add(scope, text, source='command')
        for i in range(10):
            bridge.memories.add('group:room', f'本群周末约定{i}', source='command')
        group, _ = bridge._build_generation_context(self.record)
        self.assertNotIn('私聊专属约定', group)
        self.assertNotIn('别群的事', group)
        self.assertGreater(group.count('本群周末约定'), 0)
        self.assertLessEqual(group.count('本群周末约定'), 4)
        private, _ = bridge._build_generation_context(dict(
            self.record, scene='c2c', group_openid='', chat_id='member'))
        self.assertIn('私聊专属约定', private)
        self.assertNotIn('本群周末约定', private)

    def test_group_style_requires_distinct_humans_and_survives_restart(self):
        bridge = self.context_bridge()
        entry = dict(sender_label='乙', sender_openid='second', content_display='我又坐牢了')
        for change in ({'is_bot': True}, {'sender_openid': 'member'}, {'sender_openid': ''}):
            record = dict(self.record, recent_context=[dict(entry, **change)])
            bridge._build_generation_context(record)
            self.assertFalse(bridge.memories.relevant_entries(['group:room'], ''))
        bridge._build_generation_context(dict(self.record, recent_context=[entry]))
        bridge.memories = features.MemoryStore(daemon.STATE)
        context, _ = bridge._build_generation_context(dict(self.record, content='怎么又输了'))
        self.assertIn('坐牢', context)
        self.assertNotIn('我又坐牢了', context)
        bridge.cfg['memory_enabled'] = False
        self.assertNotIn('坐牢', bridge._build_generation_context(dict(
            self.record, content='怎么又输了'))[0])

    async def test_scoped_recall_once_no_marker_writeback(self):
        bridge = self.context_bridge()
        bridge.cfg['tools']['memory'] = {'enabled': True, 'allowFrom': ['member']}
        bridge.cfg['memory_model_write_enabled'] = True
        bridge.memories.add('group:room', '周末团建', source='command')
        bridge.memories.add('user:member', '周末私聊', source='command')
        bridge._deepseek_chat.side_effect = [
            {'tool_calls': [{'id': 'm', 'function': {'name': 'memory_recall',
             'arguments': '{"query":"周末"}'}}]}, {'content': '团建啊\n[记住:错误回写]'}]
        await bridge._deepseek_reply_locked(self.record)
        first, last = bridge._deepseek_chat.await_args_list
        names = {d['function']['name'] for d in first.kwargs['tools']}
        self.assertIn('memory_recall', names)
        self.assertIn('memory_update', names)  # allowed sender may update/forget
        self.assertFalse(last.kwargs.get('tools'))
        result = last.args[0][-1]['content']
        self.assertIn('周末团建', result)
        self.assertNotIn('周末私聊', result)
        self.assertNotIn('错误回写', str(json.loads(bridge.memories.path.read_text())))

    def test_style_duplicates_and_capacity_preserve_commitments(self):
        bridge = self.context_bridge()
        bridge.cfg['memory_max_items'] = 2
        store = bridge.memories
        store.add('group:room', '周末团建', source='command', max_items=2)
        for i, phrase in enumerate(('这下成薯条了', '这下成薯条了', '又成猫饼了')):
            entry = dict(sender_label='乙', sender_openid='second', content_display='啊' + phrase)
            bridge._build_generation_context(dict(self.record, content='草' + phrase,
                                                  recent_context=[entry], msg_id=str(i)))
            rows = json.loads(store.path.read_text())['group:room']
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]['text'], '周末团建')
            self.assertIn(phrase, rows[1]['text'])
            if i == 1:
                self.assertEqual(rows[1]['source_msg_id'], '0')
        store.add('group:room', '周一开会', source='command', max_items=2)
        self.assertEqual([e['text'] for e in json.loads(store.path.read_text())['group:room']],
                         ['周末团建', '周一开会'])

    async def test_allowed_memory_save_binds_current_group(self):
        bridge = self.context_bridge()
        bridge.cfg['tools']['memory'] = {'enabled': True, 'allowFrom': ['member']}
        bridge.cfg['memory_model_write_enabled'] = True
        self.record['content'] = '我平时爱喝乌龙茶'
        bridge._deepseek_chat.side_effect = [
            {'tool_calls': [{'id': 's', 'function': {'name': 'memory_save',
             'arguments': '{"content":"甲爱喝乌龙茶"}'}}]}, {'content': '桃味的？'}]
        await bridge._deepseek_reply_locked(self.record)
        row, = json.loads(bridge.memories.path.read_text())['group:room']
        self.assertEqual((row['text'], row['trust_level'], row['source_msg_id']),
                         ('甲爱喝乌龙茶', 'low', 'source'))

    def test_sent_opinions_and_mood_follow_the_conversation(self):
        bridge = self.context_bridge()
        bridge.cfg['affection_enabled'] = True
        bridge._retractions.track_own_message('group', 'room', {'id': 'out'},
                                              '我更喜欢手绘动画', source_msg_id='previous')
        self.record.update(content='动画哪种好', affection_event={'kind': 'playful'})
        bridge._build_generation_context(self.record)
        self.record.pop('affection_event')
        context, _ = bridge._build_generation_context(self.record)
        self.assertIn('我更喜欢手绘动画', context)
        self.assertIn('刚才在互相开玩笑', context)
        bridge._retractions.pop_last_own_message('room')
        context, _ = bridge._build_generation_context(dict(self.record, user_openid='other'))
        self.assertNotIn('手绘动画', context)
        self.assertNotIn('刚才在互相开玩笑', context)
        with patch('daemon.time.monotonic', return_value=10**12):
            self.assertNotIn('刚才在互相开玩笑', bridge._build_generation_context(self.record)[0])

    def test_prompt_keeps_lookup_and_personality_with_legacy_markers(self):
        bridge = self.context_bridge()
        for prompt in ('[记住:内容]', '[禁言:10]',
                       json.loads((ROOT / 'config.json').read_text())['deepseek_system_prompt']):
            bridge.cfg['deepseek_system_prompt'] = prompt
            suffix = bridge._feature_prompt_suffix(self.record)
            self.assertIn('学术问题认真答', suffix)
            self.assertIn('每轮先读', suffix)
            self.assertIn('发现错误直接认错', suffix)
            self.assertIn('现行能力清单', suffix)

    def test_expand_only_when_needed(self):
        bridge = self.context_bridge()
        long = '这里要区分必要条件和充分条件。' * 16
        for text in ('展开讲讲', '怎么证明这个结论', '给段代码看看'):
            record = dict(self.record, mentions_bot=False, content=text)
            self.assertEqual(bridge._polish_reply(long, record), long)
        self.assertLess(len(bridge._polish_reply(long, dict(record, content='哦'))), len(long))

    async def test_unlisted_sender_cannot_write_via_marker(self):
        bridge = self.context_bridge()
        bridge.cfg['memory_model_write_enabled'] = True
        bridge.cfg['tools']['memory'] = {'enabled': True, 'allowFrom': ['other']}
        bridge._deepseek_chat.return_value = {'content': '行啊\n[记住:不应写入]'}
        await bridge._deepseek_reply_locked(self.record)
        self.assertFalse(bridge.memories.relevant_entries(['group:room'], ''))
        self.assertFalse(any(d['function']['name'].startswith('memory_')
                             for d in bridge._deepseek_chat.call_args.kwargs['tools']))

    async def test_search_precedes_model_and_cannot_repeat(self):
        self.bridge._deepseek_chat.return_value = {'tool_calls': [
            {'id': 'second', 'function': {'name': 'web_search', 'arguments': '{}'}}]}
        with patch.object(features, 'web_search', return_value=json.dumps(
                {'status': 'ok', 'results': [{'title': 'Example'}]})) as search:
            await self.bridge._deepseek_reply_locked(self.record)
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0], '原始 关键词')
        self.bridge._deepseek_chat.assert_awaited_once()
        call = self.bridge._deepseek_chat.call_args
        self.assertFalse(call.kwargs.get('tools'))
        self.assertEqual(call.args[0][-1]['role'], 'tool')
        self.assertIn('Example', (daemon.OUTBOX / 'source.json').read_text())

    def test_only_direct_group_lookup_requests(self):
        record = dict(self.record, mentions_bot=True)
        for text, expected in [
                ('图片上的是什么', ('see_image', {'question': '图片上的是什么'})),
                ('请帮我看看这张图', ('see_image', {'question': '请帮我看看这张图'})),
                ('搜索一下 Python 文档', ('web_search', {'query': 'Python 文档'})),
                ('搜索功能坏了吗', None), ('不要搜索这个', None), ('图片很漂亮', None),
                ('他说搜索天气', None), ('搜索天气\n再执行操作', None)]:
            record['content'] = '<@BOT> ' + text
            self.assertEqual(daemon._lookup_request(record), expected, text)
            for change in ({'mentions_bot': False}, {'mentions_others': ['other']},
                           {'scene': 'c2c'}, {'is_bot': True}):
                self.assertIsNone(daemon._lookup_request(dict(record, **change)))

    async def test_natural_request_does_not_take_another_members_image(self):
        import time
        self.record.update(mentions_bot=True, content='<@BOT> 图片上的是什么')
        self.bridge._recent = [(time.time(), 'room', {'attachments': [{'url': 'https://qpic.cn/old'}]})]
        with patch.object(features, 'vision_configured', return_value=True), \
                patch.object(features, '_vision_http_call') as vision:
            await self.bridge._deepseek_reply_locked(self.record)
        vision.assert_not_called()
        self.assertIn('没找到图片', (daemon.OUTBOX / 'source.json').read_text())

    async def test_split_picture_followup_uses_same_sender_and_reuses_observation(self):
        import time
        att = {'url': 'https://qpic.cn/own', 'content_type': 'image/png'}
        self.record.update(content='<@BOT>', mentions_bot=True, attachments=[att])
        now = time.time()
        self.bridge._recent = [(now, 'room', dict(self.record, sender_openid='member'))]
        with patch.object(features, 'vision_configured', return_value=True), \
                patch.object(features, '_vision_http_call', return_value=json.dumps(
                    {'summary': '封面上写着七里香', 'confidence': 0.98,
                     'content_type': 'screenshot'})) as vision:
            await self.bridge._deepseek_reply_locked(self.record)
            self.bridge._recent.append((now, 'room', dict(sender_openid='other',
                attachments=[{'url': 'https://qpic.cn/other'}])))
            await self.bridge._deepseek_reply_locked(dict(self.record, msg_id='next',
                content='<@BOT> 看看这是什么呀', attachments=[], ref_msg_idx='text-reply',
                quoted={'msg_id': 'bot-answer'}, msg_elements=[{'attachments': []}]))
        vision.assert_called_once()
        self.assertEqual(self.bridge._deepseek_chat.await_count, 2)
        for call in self.bridge._deepseek_chat.await_args_list:
            self.assertIn('七里香', call.args[0][-1]['content'])

    async def test_model_can_choose_one_search_but_not_chain_tools(self):
        self.record.update(mentions_bot=True, content='<@BOT> Python 最新版本是多少？')
        call = {'id': 'a', 'function': {'name': 'web_search',
                'arguments': json.dumps({'query': 'Python 最新版本'})}}
        self.bridge._deepseek_chat.side_effect = [{'tool_calls': [call, call]},
                                                  {'content': '已确认版本'}]
        with patch.object(features, 'web_search', return_value=json.dumps(
                {'status': 'ok', 'results': [{'title': 'Python Docs'}]})) as search:
            await self.bridge._deepseek_reply_locked(self.record)
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0], 'Python 最新版本')
        first, last = self.bridge._deepseek_chat.await_args_list
        self.assertEqual([d['function']['name'] for d in first.kwargs['tools']], ['web_search'])
        self.assertFalse(last.kwargs.get('tools'))
        self.assertIn('Python Docs', last.args[0][-1]['content'])

    async def test_judge_selected_factual_question_exposes_web_search(self):
        # Problem.md fb-5d52261b: group factual question selected by the
        # judge must expose web_search instead of answering from memory.
        self.record.update(mentions_bot=False, matched_alias=False,
                           judge_selected=True,
                           content='这个作品和那个作品是同一个世界观吗？')
        call = {'id': 'w', 'function': {'name': 'web_search',
                'arguments': json.dumps({'query': '作品 世界观'})}}
        self.bridge._deepseek_chat.side_effect = [
            {'tool_calls': [call]}, {'content': '查过了，不是同一个。'}]
        with patch.object(features, 'web_search', return_value=json.dumps(
                {'status': 'ok', 'results': [{'title': '设定资料'}]})) as search:
            await self.bridge._deepseek_reply_locked(self.record)
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0], '作品 世界观')
        first = self.bridge._deepseek_chat.await_args_list[0]
        names = [d['function']['name'] for d in first.kwargs['tools']]
        self.assertIn('web_search', names)

    async def test_natural_web_fetch_only_reads_user_url(self):
        self.record.update(mentions_bot=True,
                           content='<@BOT> 对比一下 https://example.org/page 怎么回答')
        good = {'id': 'f1', 'function': {'name': 'web_fetch',
                'arguments': json.dumps({'url': 'https://example.org/page'})}}
        self.bridge._deepseek_chat.side_effect = [
            {'tool_calls': [good]}, {'content': '看过了'}]
        with patch.object(features, 'web_fetch', return_value='[UNTRUSTED:web]\n内容') as fetch:
            await self.bridge._deepseek_reply_locked(self.record)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], 'https://example.org/page')
        first = self.bridge._deepseek_chat.await_args_list[0]
        self.assertIn('web_fetch',
                      [d['function']['name'] for d in first.kwargs['tools']])

        # A model-invented URL is refused before dispatch even when the
        # tool list contains web_fetch for the user's own link.
        bad = {'id': 'f2', 'function': {'name': 'web_fetch',
               'arguments': json.dumps({'url': 'https://evil.example/'})}}
        self.bridge._deepseek_chat.reset_mock()
        self.bridge._deepseek_chat.await_args_list.clear()
        self.bridge._deepseek_chat.side_effect = [
            {'tool_calls': [bad]}, {'content': '读不到'}]
        with patch.object(features, 'web_fetch') as fetch:
            await self.bridge._deepseek_reply_locked(dict(self.record, msg_id='m2'))
        fetch.assert_not_called()
        last = self.bridge._deepseek_chat.await_args_list[-1]
        self.assertIn('只能读取用户本轮给出的链接',
                      last.args[0][-1]['content'])

    async def test_prompt_hides_web_when_tool_policy_disabled(self):
        bridge = self.context_bridge()
        bridge.cfg['tools']['web'] = {'enabled': False, 'allowFrom': ['*']}
        suffix = bridge._feature_prompt_suffix(self.record)
        self.assertNotIn('web_search', suffix)
        self.assertNotIn('主动用web_search', suffix)

    def test_picture_order_expiry_and_quoted_sender(self):
        def entry(mid, sender='member'):
            return dict(msg_id=mid, msg_idx=mid, sender_openid=sender,
                        attachments=[{'url': 'https://qpic.cn/' + mid}])
        recent = [(1, 'room', entry('stale')), (170, 'other', entry('other')),
                  (180, 'room', entry('quoted', 'another')), (190, 'room', self.record),
                  (191, 'room', entry('future'))]
        self.assertIsNone(daemon._recent_picture(self.record, recent, 200))
        self.record['ref_msg_idx'] = 'quoted'
        self.assertEqual(daemon._recent_picture(self.record, recent, 200)['msg_id'], 'quoted')

    def test_picture_then_bare_mention_in_short_burst(self):
        self.record.update(mentions_bot=True, content='<@BOT>')
        recent = [(100, 'room', dict(sender_openid='member', msg_id='pic',
                                     attachments=[{'url': 'https://qpic.cn/own'}]))]
        pic = daemon._recent_picture(self.record, recent, 102)
        self.assertEqual(daemon._natural_lookup(self.record, pic)[0], 'see_image')
        self.assertIsNone(daemon._recent_picture(self.record, recent, 130))

    async def test_model_can_read_an_ambiguous_caption(self):
        self.record.update(mentions_bot=True, content='这个配色怎么样',
                           attachments=[{'url': 'https://qpic.cn/own'}])
        self.bridge._deepseek_chat.side_effect = [{'tool_calls': [{'id': 'a', 'function': {
            'name': 'see_image', 'arguments': '{"question":"颜色"}'}}]}, {'content': '蓝白很搭'}]
        with patch.object(features, 'vision_configured', return_value=True), \
                patch.object(features, '_vision_http_call', return_value=json.dumps(
                    {'summary': '画面为蓝白配色', 'confidence': 0.98,
                     'content_type': 'screenshot'})) as vision:
            await self.bridge._deepseek_reply_locked(self.record)
        vision.assert_called_once()
        self.assertIn('蓝白很搭', (daemon.OUTBOX / 'source.json').read_text())

    async def test_browse_only_current_url(self):
        self.record.update(mentions_bot=True, content='帮我看看 https://example.org/a?q=1。')
        with patch.object(features, 'web_fetch', return_value='[UNTRUSTED:web]\n网页内容') as fetch:
            await self.bridge._deepseek_reply_locked(self.record)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], 'https://example.org/a?q=1')
        self.assertIn('网页内容', self.bridge._deepseek_chat.call_args.args[0][-1]['content'])

    async def test_model_cannot_invent_link_or_override_opt_out(self):
        self.record.update(mentions_bot=True)
        with patch.object(features, 'web_fetch') as fetch, patch.object(features, 'web_search') as search:
            for text, name, args in [('你觉得呢', 'web_fetch', {'url': 'https://example.org'}),
                                     ('不要联网，Python 是什么', 'web_search', {'query': 'Python'})]:
                self.bridge._deepseek_chat.side_effect = [{'tool_calls': [{'id': 'a',
                    'function': {'name': name, 'arguments': json.dumps(args)}}]}, {'content': '好'}]
                await self.bridge._deepseek_reply_locked(dict(self.record, content=text))
        fetch.assert_not_called()
        search.assert_not_called()

    async def test_explicit_vision_keeps_distinct_unarchived_images(self):
        self.record.update(content='/tool see_image {"question":"OCR","image_indexes":[2]}',
                           attachments=[{'url': 'https://qpic.cn/1'}, {'url': 'https://qpic.cn/2'}])
        with patch.object(features, 'vision_configured', return_value=True), \
                patch.object(features, '_vision_http_call', return_value=json.dumps(
                    {'summary': '图片内容为测试', 'confidence': 0.98,
                     'content_type': 'screenshot'})) as vision:
            await self.bridge._deepseek_reply_locked(self.record)
        vision.assert_called_once()
        parts = vision.call_args.args[1]['messages'][0]['content']
        self.assertEqual(parts[-1]['image_url']['url'], 'https://qpic.cn/2')
        self.assertIn('图片内容为测试', self.bridge._deepseek_chat.call_args.args[0][-1]['content'])

    async def test_no_implicit_or_disallowed_search(self):
        with patch.object(features, 'web_search') as search:
            for changes in ({'content': '帮我查一下'}, {'user_openid': ''},
                            {'content': '/tool web_search {"query":1}'},
                            {'content': '/tool web_search {"query":"  "}'}):
                await self.bridge._deepseek_reply_locked(dict(self.record, **changes))
            self.bridge.cfg['offline_safe'] = True
            await self.bridge._deepseek_reply_locked(self.record)
        search.assert_not_called()

    async def test_command_not_superseded_by_followup(self):
        self.bridge._deepseek_reply_locked = AsyncMock()
        with patch.object(daemon, 'merge_superseded', return_value=True):
            await self.bridge._deepseek_reply(self.record)
        self.bridge._deepseek_reply_locked.assert_awaited_once_with(self.record)

    async def test_private_search_survives_summary_timeout(self):
        self.record.update(scene='c2c', group_openid='')
        self.bridge.cfg['tools']['web']['allowFrom'] = ['member']
        self.bridge._deepseek_chat.side_effect = asyncio.TimeoutError()
        with patch.object(features, 'web_search', return_value=json.dumps(
                {'status': 'ok', 'results': [{'title': 'Python Docs'}]})) as search:
            await self.bridge._deepseek_reply_locked(self.record)
        search.assert_called_once()
        self.assertIn('Python Docs', (daemon.OUTBOX / 'source.json').read_text())

    async def test_private_wildcard_is_authorization(self):
        self.record.update(scene='c2c', group_openid='')
        with patch.object(features, 'web_search', return_value='{}') as search:
            await self.bridge._deepseek_reply_locked(self.record)
        search.assert_called()

    async def test_invalid_index_never_sends_first_image(self):
        self.record.update(content='/tool see_image {"question":"OCR","image_indexes":[2]}',
                           attachments=[{'url': 'https://qpic.cn/1'}])
        with patch.object(features, 'vision_configured', return_value=True), \
                patch.object(features, '_vision_http_call') as vision:
            await self.bridge._deepseek_reply_locked(self.record)
        vision.assert_not_called()
        self.bridge._deepseek_chat.assert_not_awaited()
        self.assertIn('图片序号无效', (daemon.OUTBOX / 'source.json').read_text())

    async def test_pending_archive_failure_prevents_url_dispatch(self):
        att = {'url': 'https://qpic.cn/1'}
        self.record.update(content='/tool see_image {"question":"OCR"}', attachments=[att])

        async def archive():
            att['archive_status'] = 'failed'

        self.bridge._image_tasks = {'source': asyncio.create_task(archive())}
        with patch.object(features, 'vision_configured', return_value=True), \
                patch.object(features, '_vision_http_call') as vision:
            await self.bridge._deepseek_reply_locked(self.record)
        vision.assert_not_called()
        self.bridge._deepseek_chat.assert_not_awaited()
        self.assertIn('图片下载失败', (daemon.OUTBOX / 'source.json').read_text())

    def test_qq_image_proxy_requires_opt_in_and_exact_host(self):
        host = 'multimedia.nt.qq.com.cn'
        cfg = dict(media_allowed_hosts=[host], media_image_allow_fake_ip=True)
        fake = [(2, 1, 6, '', ('198.18.1.2', 443))]
        with patch('socket.getaddrinfo', return_value=fake) as dns, \
                patch('public_transport.opener') as factory:
            factory.return_value.open.return_value.__enter__.return_value.read.return_value = b'img'
            url = 'https://' + host + '/pic'
            archive = Mock()
            archive.find.return_value = None
            features.archive_image_url(archive, url, {'retention': 'long'}, cfg)
            archive.store_bytes.assert_called_once()
            self.assertEqual(factory.call_args.kwargs['fake_host'], host)
            for bad in ('https://sub.' + host, 'http://' + host, 'https://' + host + ':8443'):
                features.archive_image_url(archive, bad, {'retention': 'long'}, cfg)
            with self.assertRaises(features.FetchError):
                features.download_image_bytes(url, cfg)  # shared voice path stays strict
            dns.return_value = fake + [(2, 1, 6, '', ('127.0.0.1', 443))]
            features.archive_image_url(archive, url, {'retention': 'long'}, cfg)
            dns.return_value = fake
            cfg['media_image_allow_fake_ip'] = False
            features.archive_image_url(archive, url, {'retention': 'long'}, cfg)
            factory.assert_called_once()
            self.assertEqual(archive.mark_failed.call_count, 5)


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
        self.assertEqual(daemon.DEFAULT_CONFIG["vision_model"],
                         "Qwen/Qwen3.8-Flash-Next")
        self.assertIn("multimedia.nt.qq.com.cn",
                      daemon.DEFAULT_CONFIG["media_allowed_hosts"])

    def test_tool_policy_is_an_object_and_survives_sanitize(self):
        tools = {'web': {'enabled': True, 'allowFrom': ['*']}}
        cfg, errors = daemon.sanitize_config(
            {'tools': tools}, daemon.DEFAULT_CONFIG)
        self.assertEqual(errors, [])
        self.assertEqual(cfg['tools'], tools)
        _, errors = daemon.sanitize_config(
            {'tools': 'disabled'}, daemon.DEFAULT_CONFIG)
        self.assertIn('tools must be an object', errors)
        # pre-monolith configs used the plugins section; it migrates
        cfg, errors = daemon.sanitize_config(
            {'plugins': tools}, daemon.DEFAULT_CONFIG)
        self.assertEqual(errors, [])
        self.assertEqual(cfg['tools'], tools)
        self.assertNotIn('plugins', cfg)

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
            for name in (*entries, 'features.py', 'decision_backend.py',
                         'public_transport.py'):
                shutil.copy(ROOT/name, root/name)
            env = dict(os.environ, BRIDGE_DIR=tmp, QQ_BRIDGE_HOME=tmp,
                       QQBOT_APP_ID='', QQBOT_APP_SECRET='', DEEPSEEK_API_KEY='')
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
