"""Network-free Web policy tests through the registry, transport and QQ parser."""
import io
import json
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from collections import defaultdict
from pathlib import Path
from unittest.mock import Mock, patch

import daemon
import features
import public_transport


def addresses(*ips):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 443)) for ip in ips]


def response(location=None, body=b'example body'):
    resp = io.BytesIO(body)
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



class WebSearchResilience(unittest.TestCase):
    def search_cfg(self, **overrides):
        cfg = dict(
            web_tools_enabled=True,
            web_allow_proxy_fake_ip=True,
            web_search_allowed_hosts=list(
                features.DEFAULT_WEB_SEARCH_ALLOWED_HOSTS),
            web_search_retries=0,
            web_search_max_results=5,
            web_search_max_chars=3000,
            plugins={'web': {'enabled': True, 'allowFrom': ['*']}},
        )
        cfg.update(overrides)
        return cfg

    @staticmethod
    def source_for(url):
        for name, marker in (
                ('moegirl', 'moegirl'), ('wikipedia', 'wikipedia'),
                ('cnbing', 'cn.bing'), ('baidu', 'baidu'),
                ('sogou', 'sogou'), ('duckduckgo', 'duckduckgo')):
            if marker in url:
                return name
        return 'unknown'

    def test_fake_ip_search_success_and_exact_source_hosts(self):
        moegirl = json.dumps({'query': {'pages': {'1': {
            'index': 1, 'title': '三咲泉',
            'fullurl': 'https://zh.moegirl.org.cn/三咲泉',
            'extract': '三咲泉是某作品的角色。'}}}}, ensure_ascii=False).encode()
        opened = []

        def make_opener(no_redirect, *, fake_host=None):
            opened.append(fake_host)
            opener = Mock()

            def open_(req, timeout=None):
                if 'moegirl' in req.full_url:
                    return response(body=moegirl)
                return response(body=b'<html></html>')

            opener.open.side_effect = open_
            return opener

        with patch('socket.getaddrinfo', return_value=addresses('198.18.1.5')), \
                patch('public_transport.opener',
                      side_effect=make_opener):
            out = features.run_web_tool(
                'web_search', {'query': '三咲泉'}, self.search_cfg())
            source_hosts = {
                urllib.parse.urlparse(url).hostname
                for _name, url, _kind, _base in features._search_sources('q')}
        self.assertIn('三咲泉', out)
        self.assertEqual(set(opened), set(features.SEARCH_SOURCE_HOSTS))
        self.assertEqual(source_hosts, set(features.SEARCH_SOURCE_HOSTS))

    def test_search_fake_ip_fails_closed_without_grant(self):
        with patch('socket.getaddrinfo', return_value=addresses('198.18.0.1')), \
                patch('public_transport.opener') as op, \
                self.assertLogs(features.logger, 'WARNING') as logs:
            with self.assertRaises(features.FetchError) as caught:
                features.web_search(
                    'secretquery',
                    allowed_hosts=list(
                        features.DEFAULT_WEB_SEARCH_ALLOWED_HOSTS),
                    allow_proxy_fake_ip=False, retries=0)
            op.assert_not_called()
            msg = str(caught.exception)
            self.assertIn('fake_ip_denied', msg)
            self.assertIn('Fake-IP', msg)
            combined = msg + '\n'.join(logs.output)
            self.assertNotIn('secretquery', combined)
            self.assertIn('web_search failed', combined)
            # Parent-domain allowlist never widens fixed source grants.
            with self.assertRaisesRegex(features.FetchError,
                                        'fake_ip_denied'):
                features._raw_fetch(
                    'https://evil.baidu.com/', allowed_hosts=['baidu.com'],
                    allow_proxy_fake_ip=True,
                    fake_host_grants=['evil.baidu.com'])
            # web_fetch exact-match semantics remain unchanged.
            with self.assertRaisesRegex(features.FetchError,
                                        'fake_ip_denied'):
                features.web_fetch(
                    'https://www.baidu.com/', allowed_hosts=['baidu.com'],
                    allow_proxy_fake_ip=True)
            with patch('socket.getaddrinfo',
                       return_value=addresses('198.18.0.1', '127.0.0.1')):
                with self.assertRaisesRegex(features.FetchError,
                                            'fake_ip_denied'):
                    features._raw_fetch(
                        'https://www.baidu.com/',
                        allowed_hosts=['baidu.com'],
                        allow_proxy_fake_ip=True,
                        fake_host_grants=['www.baidu.com'])

    def test_source_retry_and_partial_success(self):
        counts = defaultdict(int)
        lock = threading.Lock()
        baidu_html = (
            '<h3 class="t"><a href="https://www.baidu.com/link?url=x">'
            '测试条目_百度百科</a></h3>'
            '<span class="c-abstract">测试条目摘要</span>')

        def fetch(url):
            name = self.source_for(url)
            with lock:
                counts[name] += 1
                attempt = counts[name]
            if name == 'baidu':
                if attempt == 1:
                    raise features.FetchError('connection_failed')
                return baidu_html
            raise TimeoutError('timed out')

        out = features.web_search('测试', fetcher=fetch, retries=1)
        self.assertIn('测试条目', out)
        self.assertEqual(set(counts), {
            'moegirl', 'wikipedia', 'cnbing', 'baidu', 'sogou',
            'duckduckgo'})
        self.assertEqual(set(counts.values()), {2})

    def test_all_sources_failed_is_redacted(self):
        cfg = self.search_cfg(web_search_retries=1)
        with patch.object(
                features, '_raw_fetch',
                side_effect=RuntimeError(
                    'SECRET_RAW https://bad.example/ QUERYSECRET')) as raw, \
                self.assertLogs(features.logger, 'WARNING') as logs:
            out = features.run_web_tool(
                'web_search', {'query': 'QUERYSECRET'}, cfg)
        self.assertEqual(raw.call_count, 12)
        self.assertIn('工具调用失败', out)
        self.assertIn('未知错误', out)
        self.assertIn('other', out)
        combined = out + '\n'.join(logs.output)
        for secret in ('SECRET_RAW', 'QUERYSECRET', 'bad.example'):
            self.assertNotIn(secret, combined)
        self.assertIn('web_search failed', combined)
        self.assertIn('web_search rejected', combined)

    def test_http_error_classification_retries_only_allowed_source(self):
        cfg = self.search_cfg(web_search_allowed_hosts=['baidu.com'],
                              web_search_retries=1)
        opened = []

        def make_opener(no_redirect, *, fake_host=None):
            opened.append(fake_host)
            opener = Mock()

            def open_(req, timeout=None):
                raise urllib.error.HTTPError(
                    req.full_url, 403, 'Forbidden', {}, None)

            opener.open.side_effect = open_
            return opener

        with patch('socket.getaddrinfo', return_value=addresses('198.18.4.4')), \
                patch('public_transport.opener',
                      side_effect=make_opener), \
                self.assertLogs(features.logger, 'WARNING') as logs:
            out = features.run_web_tool(
                'web_search', {'query': 'Q_SECRET'}, cfg)
        self.assertEqual(opened, ['www.baidu.com', 'www.baidu.com'])
        self.assertIn('工具调用失败', out)
        self.assertIn('HTTP 403 失败[http_403]', out)
        self.assertIn('域名不在搜索白名单', out)
        combined = out + '\n'.join(logs.output)
        self.assertNotIn('Q_SECRET', combined)
        self.assertIn('web_search failed', combined)

    def test_empty_results_do_not_retry(self):
        counts = defaultdict(int)
        lock = threading.Lock()

        def fetch(url):
            name = self.source_for(url)
            with lock:
                counts[name] += 1
            return '<html></html>'

        with self.assertLogs(features.logger, 'WARNING') as logs:
            with self.assertRaises(features.FetchError) as caught:
                features.web_search('emptyquery', fetcher=fetch, retries=2)
        self.assertEqual(set(counts), {
            'moegirl', 'wikipedia', 'cnbing', 'baidu', 'sogou',
            'duckduckgo'})
        self.assertEqual(set(counts.values()), {1})
        msg = str(caught.exception)
        self.assertIn('无结果', msg)
        self.assertIn('empty', msg)
        self.assertNotIn('emptyquery', msg + '\n'.join(logs.output))
        self.assertIn('web_search failed', '\n'.join(logs.output))

    def test_error_codes_and_labels_are_fixed(self):
        self.assertEqual(features._search_error_code(TimeoutError()),
                         'timeout')
        self.assertEqual(
            features._search_error_code(
                features.FetchError('HTTP 429 访问失败')), 'http_429')
        self.assertEqual(
            features._search_error_code(
                features.FetchError('host not in allowlist')), 'allowlist')
        self.assertEqual(
            features._search_error_code(
                features.FetchError('fake_ip_denied')), 'fake_ip_denied')
        self.assertEqual(
            features._search_error_code(
                features.FetchError('dns_resolve_failed')),
            'dns_resolve_failed')
        self.assertEqual(
            features._search_error_code(
                features.FetchError('non-public destination')),
            'non_public')
        self.assertEqual(
            features._search_error_code(RuntimeError('raw secret')), 'other')
        self.assertIn('HTTP 429', features._search_error_label('http_429'))
        self.assertIn('Fake-IP', features._search_error_label('fake_ip_denied'))
        self.assertEqual(features._search_retry_limit('bad'), 1)
        self.assertEqual(features._search_retry_limit(9), 3)
        self.assertEqual(features._search_retry_limit(-2), 0)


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
