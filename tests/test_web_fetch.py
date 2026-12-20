"""Network-free Web policy tests through the registry, transport and QQ parser."""
import io
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import daemon
import features
import public_transport


def addresses(*ips):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 443)) for ip in ips]


def response(location=None):
    resp = io.BytesIO(b'example body')
    resp.status = 302 if location else 200
    resp.headers = {'Location': location} if location else {}
    return resp


class WebFetch(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(web_tools_enabled=True, web_allow_proxy_fake_ip=True,
                        web_allowed_hosts=['example.com'],
                        plugins={'web': {'enabled': True, 'allowFrom': ['*']}})
        self.url = 'https://example.com/path?private_sample'

    def fetch(self, scene='group', sender='user'):
        args = {'url': self.url}
        return features.run_tool('web_fetch', args, self.cfg, sender=sender,
                                 member_role='member', scene=scene,
                                 approval=('web_fetch', args))

    def test_gate(self):
        with patch('socket.getaddrinfo') as dns:
            self.assertIn('无权限', self.fetch('private'))
            self.assertIn('未启用', self.fetch(sender=''))
            policy = self.cfg['plugins']['web']
            policy['allowFrom'] = ['other']
            self.assertIn('无权限', self.fetch())
            policy.update(allowFrom=['user'], enabled=False)
            self.assertIn('未启用', self.fetch())
            policy.update(enabled=True, allowFrom=[])
            self.assertIn('未启用', self.fetch())
            dns.assert_not_called()

    def test_proxy_request_and_pinned_connection(self):
        with patch('socket.getaddrinfo', return_value=addresses('198.19.2.3')), \
                patch('public_transport.opener') as op, patch('socket.socket') as sock:
            op.return_value.open.return_value = response()
            self.assertIn('example body', self.fetch())
            grant = op.call_args.kwargs['fake_host']
            self.assertEqual(grant, 'example.com')
            public_transport.connect(('example.com', 443), 5, None, fake_host=grant)
            sock.return_value.connect.assert_called_once_with(('198.19.2.3', 443))
            for host, allowed in [('example.com', None), ('other.example', grant)]:
                with self.assertRaises(public_transport.DestinationError):
                    public_transport.connect((host, 443), 5, None, fake_host=allowed)
            sock.assert_called_once()

    def test_fail_closed(self):
        with patch('socket.getaddrinfo', return_value=addresses('198.18.0.1')), \
                patch('public_transport.opener') as op:
            self.cfg['web_allow_proxy_fake_ip'] = False
            self.assertIn('fake_ip_denied', self.fetch())
            self.cfg['web_allow_proxy_fake_ip'] = True
            self.url = 'https://other.example/'
            self.assertIn('allowlist', self.fetch())
            self.url = 'https://sub.example.com/'
            self.assertIn('fake_ip_denied', self.fetch())
            for host in ('198.18.0.1', '0.0.0.0', '[::1]', '[::ffff:127.0.0.1]'):
                self.cfg['web_allowed_hosts'] = [host.strip('[]')]
                self.url = 'http://' + host
                self.assertIn('工具调用失败', self.fetch())
            op.assert_not_called()

    def test_redirect_and_changed_resolution(self):
        with patch('socket.getaddrinfo', return_value=addresses('198.18.2.3')) as dns, \
                patch('public_transport.opener') as op:
            op.return_value.open.side_effect = [response('/next'), response('https://other.example')]
            self.assertIn('allowlist', self.fetch())
            self.assertEqual(op.return_value.open.call_count, 2)
            dns.return_value = addresses('198.18.2.3', '127.0.0.1')
            self.assertIn('fake_ip_denied', self.fetch())
        with patch('socket.getaddrinfo', side_effect=[addresses('198.18.2.3'), addresses('10.0.0.1')]), \
                patch('socket.socket') as sock:
            self.assertIn('non-public', self.fetch())
            sock.assert_not_called()

    def test_owner_diagnostics(self):
        def diag():
            return features.diagnose_web_fetch(self.url, self.cfg, 'u', 'owner')
        with patch('socket.getaddrinfo', return_value=[]) as dns, \
                patch('public_transport.opener') as op, self.assertLogs(features.logger) as logs:
            self.assertIn('DNS', diag())
            dns.return_value = addresses('198.18.2.3')
            op.return_value.open.side_effect = [response('/next'), response()] + [response('/x') for _ in range(4)]
            reply = diag()
            self.assertIn('跳转 1 次', reply)
            self.assertIn('HTTP 200', reply)
            self.assertNotIn('example body', reply)
            self.assertIn('超过重定向上限', diag())
            self.assertNotIn('private_sample', str(logs.output) + reply)


class OwnerIngress(unittest.IsolatedAsyncioTestCase):
    async def test_trusted_group_role_only(self):
        bridge = object.__new__(daemon.Bridge)
        bridge.parser = daemon.EventParser()
        bridge.bot_openids = {'bot'}
        bridge.cfg = dict(daemon.DEFAULT_CONFIG, quote_reply_enabled=False)
        bridge._recent = []
        bridge._identity_registry = Mock(return_value={})
        bridge._save_identity_registry = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / 'out'
            out.mkdir()
            with patch.multiple(daemon, INBOX=root, OUTBOX=out, DONE=root, STATE=root), \
                    patch('socket.getaddrinfo') as dns:
                for role in ('member', 'admin', 'owner'):
                    await bridge.on_message_event('GROUP_AT_MESSAGE_CREATE', dict(
                        id=role, group_openid='g', content='诊断 web_fetch https://example.com/?private_sample',
                        author=dict(username='owner', member_openid='u', member_role=role)))
                self.assertEqual(list(out.iterdir()), [out / 'owner.json'])
                self.assertIn('未启用', json.loads((out / 'owner.json').read_text())['replies'][0])
                self.assertNotIn('private_sample', (root / 'owner.json').read_text())
                dns.assert_not_called()
