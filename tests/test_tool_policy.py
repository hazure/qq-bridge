"""Exercise real registry policy in both execution modes, without a bot."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from plugin_core import ToolContext, ToolRegistry, Tool, approved_call
from tests import test_security


class Policy(unittest.TestCase):
    def test_dispatch(self):
        test_security.test_cve_dispatch()
        test_security.test_cve_injection()

    def test_typed_async_permission(self):
        schema = {'type':'object','required':['labels','count'], 'properties':{
            'labels': {'type':'array','items':{'type':'string','enum':['a','b']}},
            'count': {'type':'integer','minimum':1,'maximum':3}}}
        reg = ToolRegistry()
        tool = reg.register(Tool('test','',schema,AsyncMock(return_value='ok'),plugin='fixture'))
        ctx = ToolContext(cfg={'plugins':{'fixture':{'enabled':True,'allowFrom':['u']}}}, sender='u')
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

    def test_vision_wildcard_scope(self):
        import features
        reg = features.build_tool_registry()
        args = {"question": "图里写的什么"}
        for scene in ("group", "private"):
            cfg = {"vision_tool_enabled": True,
                   "plugins": {"vision": {
                       "enabled": True, "allowFrom": ["*"]}}}
            ctx = ToolContext(
                cfg=cfg, scene=scene, sender="any-user",
                bot_role="member", approval=("see_image", dict(args)))
            ctx.extras["vision_context"] = {
                "scene": scene, "chat_id": scene, "state_dir": "/tmp",
                "directed": True, "images": []}
            result = reg.run("see_image", dict(args), ctx)
            if scene == "group":
                self.assertTrue(result.ok)
                self.assertIn("没有可看的图片", result)
            else:
                self.assertFalse(result.ok)
                self.assertIn("无权限", result)
        explicit = {"vision_tool_enabled": True,
                    "plugins": {"vision": {
                        "enabled": True, "allowFrom": ["allowed"]}}}
        ctx = ToolContext(
            cfg=explicit, scene="private", sender="allowed",
            bot_role="member", approval=("see_image", dict(args)))
        ctx.extras["vision_context"] = {
            "scene": "private", "chat_id": "p", "state_dir": "/tmp",
            "directed": True, "images": []}
        result = reg.run("see_image", dict(args), ctx)
        self.assertTrue(result.ok)
        self.assertIn("没有可看的图片", result)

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
