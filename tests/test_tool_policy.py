"""Exercise real registry policy in both execution modes, without a bot."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from features import ToolContext, ToolTable, Tool, approved_call
from tests import test_security


class Policy(unittest.TestCase):
    def test_web_sender_alias(self):
        from features import tool_policy
        policy = {'enabled': True, 'allowed_senders': ['member'], 'allowFrom': ['*']}
        cfg = {'tools': {'web': policy, 'memory': policy}}
        self.assertEqual(tool_policy(cfg, 'web')['allowFrom'], ['member'])
        self.assertEqual(tool_policy(cfg, 'memory')['allowFrom'], ['*'])
        policy['allowed_senders'] = []
        self.assertEqual(tool_policy(cfg, 'web')['allowFrom'], [])

    def test_group_wildcard_vision_only(self):
        cfg = {'tools': {p: {'enabled': True, 'allowFrom': ['*']}
                           for p in ('vision', 'web', 'memory')}}
        reg = ToolTable([Tool(name, '', {'type': 'object'},
                              AsyncMock(return_value='ok'), group=group)
                         for name, group in (('see_image', 'vision'),
                                             ('web_fetch', 'web'),
                                             ('memory_save', 'memory'))])
        ctx = ToolContext(cfg=cfg, sender='u', scene='group')
        for name in ('see_image', 'web_fetch'):
            ctx.approval = (name, {})
            self.assertTrue(asyncio.run(reg.run_async(name, {}, ctx)).ok)
        ctx.approval = ('memory_save', {})
        self.assertFalse(asyncio.run(reg.run_async('memory_save', {}, ctx)).ok)
        private = ToolContext(cfg=cfg, sender='u', scene='private')
        private.approval = ('see_image', {})
        self.assertFalse(asyncio.run(reg.run_async('see_image', {}, private)).ok)
        cfg['tools']['vision']['allowFrom'] = ['u']
        self.assertTrue(asyncio.run(reg.run_async('see_image', {}, private)).ok)

    def test_dispatch(self):
        test_security.test_cve_dispatch()
        test_security.test_cve_injection()

    def test_typed_async_permission(self):
        schema = {'type':'object','required':['labels','count'], 'properties':{
            'labels': {'type':'array','items':{'type':'string','enum':['a','b']}},
            'count': {'type':'integer','minimum':1,'maximum':3}}}
        tool = Tool('test','',schema,AsyncMock(return_value='ok'),group='fixture')
        reg = ToolTable([tool])
        ctx = ToolContext(cfg={'tools':{'fixture':{'enabled':True,'allowFrom':['u']}}}, sender='u')
        for args in ({}, {'labels':['a'],'count':True}, {'labels':['c'],'count':2},
                     {'labels':'a','count':1}, {'labels':[],'count':4}):
            ctx.approval = ('test', args)
            self.assertFalse(asyncio.run(reg.run_async('test',args,ctx)).ok)
        tool.run.assert_not_called()
        ctx.approval = approved_call('/tool test {"labels":["a"],"count":1}')
        self.assertFalse(reg.run('test', {'labels':['b'],'count':1}, ctx).ok)
        self.assertTrue(asyncio.run(reg.run_async('test',ctx.approval[1],ctx)).ok)
        tool.run.assert_awaited_once()
        self.assertIsNone(approved_call('/tool test {'))
        self.assertIsNone(approved_call('/tool test []'))

    def test_tool_command_may_follow_leading_qq_mention(self):
        raw = '<@BEE66B3F3F25C15922C48EBF9E91329B> /tool see_image {"question":"描述这张图片"}'
        self.assertEqual(approved_call(raw), ('see_image', {'question': '描述这张图片'}))
        self.assertEqual(approved_call('<@!BOT>/tool see_image {"question":"x"}'),
                         ('see_image', {'question': 'x'}))
        for bad in ('hello <@BOT> /tool see_image {}',
                    '<@BOT> quoted /tool see_image {}',
                    '<@BOT> /tool see_image {} extra'):
            self.assertIsNone(approved_call(bad))

    def test_queue_capability(self):
        from outbound_sender import OutboundSender
        bridge = OutboundSender()
        bridge.ACTION_NAMES = {'mute_member','upload_group_file'}
        bridge.qq = AsyncMock()
        for name in bridge.ACTION_NAMES:
            for cfg in ({}, {'actions_enabled':True,'action_allowlist':['upload_group_file']}):
                bridge.cfg = cfg
                with self.assertRaises(PermissionError):
                    asyncio.run(bridge._dispatch_action(name, {'member_role':'admin'}))
        self.assertFalse(bridge.qq.mock_calls)
