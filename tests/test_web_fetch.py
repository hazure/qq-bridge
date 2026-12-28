"""Network-free Web policy tests through the registry, transport and QQ parser."""
import io
import json
import socket
import tempfile
import threading
import time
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

    def test_connect_deadline_shared_across_addresses(self):
        rows = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('203.0.113.1', 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('203.0.113.2', 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('203.0.113.3', 443)),
        ]
        timeouts, closed = [], []

        class FakeSocket:
            def settimeout(self, value):
                timeouts.append(value)

            def connect(self, target):
                raise socket.timeout('timed out')

            def close(self):
                closed.append(True)

        with patch.object(public_transport, 'resolve', return_value=rows), \
                patch.object(public_transport.socket, 'socket',
                             side_effect=lambda *a, **k: FakeSocket()), \
                patch.object(public_transport.time, 'monotonic',
                             side_effect=[100.0, 100.0, 102.5, 103.6]):
            with self.assertRaises(OSError):
                public_transport.connect(('example.com', 443), 3, None)
        self.assertEqual(len(timeouts), 2)
        self.assertAlmostEqual(timeouts[0], 3.0)
        self.assertAlmostEqual(timeouts[1], 0.5)
        self.assertEqual(len(closed), 2)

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
                ('bing_rss', 'format=rss'), ('moegirl', 'moegirl'),
                ('wikipedia', 'wikipedia'), ('cnbing', 'cn.bing'),
                ('baidu', 'baidu'), ('sogou', 'sogou'),
                ('duckduckgo', 'duckduckgo'), ('mwmbl', 'mwmbl')):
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
            # Bing search-source hosts are exact-match only under Fake-IP
            # and never widen to sibling subdomains.
            for host in ('evil.bing.com', 'evil.mwmbl.org', 'api.mwmbl.org'):
                with self.assertRaisesRegex(features.FetchError,
                                            'fake_ip_denied'):
                    features._raw_fetch(
                        'https://' + host + '/',
                        allowed_hosts=[host.split('.', 1)[1]],
                        allow_proxy_fake_ip=True,
                        fake_host_grants=[host])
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
            raise TimeoutError('RAW_SECRET_EXC https://bad.example/')

        with self.assertLogs(features.logger, 'INFO') as logs:
            out = features.web_search('测试', fetcher=fetch, retries=1)
        self.assertIn('测试条目', out)
        self.assertEqual(set(counts), {
            'moegirl', 'wikipedia', 'cnbing', 'bing_rss', 'baidu',
            'sogou', 'duckduckgo', 'mwmbl'})
        self.assertEqual(set(counts.values()), {2})
        combined = '\n'.join(logs.output)
        self.assertIn('web_search sources=', combined)
        self.assertIn('reasons=', combined)
        self.assertIn("'moegirl': 'timeout'", combined)
        self.assertIn("'mwmbl': 'timeout'", combined)
        self.assertNotIn('RAW_SECRET_EXC', combined)
        self.assertNotIn('bad.example', combined)
        self.assertNotIn('web_search failed', combined)

    def test_bing_rss_parser_and_baidu_new_layout(self):
        rss = (
            '<?xml version="1.0"?><rss><channel>'
            '<item><title><![CDATA[Python 官方教程]]></title>'
            '<link>https://docs.python.org/3/tutorial/</link>'
            '<description><![CDATA[<b>Python</b> 入门 &amp; 指南]]>'
            '</description></item>'
            '<item><title>Example &amp; Docs</title>'
            '<link>https://example.com/a?x=1&amp;y=2</link>'
            '<description>Plain desc</description></item>'
            '<item><title>Bad</title><link>javascript:alert(1)</link>'
            '<description>skip</description></item>'
            '<item><title>Broken</title></channel></rss>'
        )
        res = features.parse_rss_results(rss, 'bing_rss')
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0]['title'], 'Python 官方教程')
        self.assertEqual(res[0]['url'],
                         'https://docs.python.org/3/tutorial/')
        self.assertEqual(res[0]['snippet'], 'Python 入门 & 指南')
        self.assertEqual(res[0]['source'], 'bing_rss')
        self.assertEqual(res[1]['url'],
                         'https://example.com/a?x=1&y=2')
        self.assertEqual(
            features.parse_rss_results('<rss></rss>', 'bing_rss'), [])
        self.assertEqual(
            features.parse_rss_results('<item><title>no', 'bing_rss'), [])

        new_baidu = (
            '<div class="result c-container xpath-log new-pmd" srcid="1599" '
            'id="3" tpl="www_index" '
            'mu="https://docs.python.org/3/tutorial/">'
            '<div class="cosc-card"><div class="title-box">'
            '<h3 class="cosc-title cos-link t">'
            '<a class="cosc-title-a" '
            'href="http://www.baidu.com/link?url=abc">'
            '<span>Python 官方教程</span></a></h3></div>'
            '<div data-module="abstract" class="content-gap">'
            '<div class="cos-line-clamp-2">'
            '<span class="summary-text_15QGa">Python <em>入门</em> 文档</span>'
            '</div></div></div></div>'
        )
        res = features.parse_search_results(new_baidu, 'baidu')
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]['url'],
                         'https://docs.python.org/3/tutorial/')
        self.assertEqual(res[0]['title'], 'Python 官方教程')
        self.assertEqual(res[0]['snippet'], 'Python 入门 文档')
        self.assertEqual(res[0]['source'], 'baidu')
        fallback = new_baidu.replace(
            ' mu="https://docs.python.org/3/tutorial/"', '')
        res = features.parse_search_results(fallback, 'baidu')
        self.assertEqual(res[0]['url'],
                         'http://www.baidu.com/link?url=abc')
        legacy = (
            '<h3 class="t"><a href="https://www.baidu.com/link?url=x">'
            '旧版条目</a></h3>'
            '<span class="c-abstract">旧版摘要</span>'
        )
        res = features.parse_search_results(legacy, 'baidu')
        self.assertEqual(res[0]['title'], '旧版条目')
        self.assertEqual(res[0]['snippet'], '旧版摘要')

    def test_mwmbl_parser_partial_success_and_failures(self):
        fixture = json.dumps([
            {
                'url': 'https://docs.python.org/3/tutorial/',
                'title': [
                    {'value': 'Python', 'is_bold': True},
                    {'value': ' 官方教程', 'is_bold': False},
                ],
                'extract': [
                    {'value': 'Python ', 'is_bold': False},
                    {'value': '入门 &amp; 指南', 'is_bold': False},
                ],
                'source': 'docs.python.org',
            },
            {'url': 'javascript:alert(1)', 'title': 'bad',
             'extract': []},
            {'url': 'https://example.com/no-title', 'title': [],
             'extract': []},
            'not-an-object',
        ], ensure_ascii=False)
        parsed = features.parse_mwmbl_results(fixture)
        self.assertEqual(parsed, [{
            'title': 'Python 官方教程',
            'url': 'https://docs.python.org/3/tutorial/',
            'snippet': 'Python 入门 & 指南',
            'source': 'mwmbl',
        }])
        self.assertEqual(features.parse_mwmbl_results(fixture, limit=1),
                         parsed)
        self.assertEqual(features.parse_search_results(fixture, 'mwmbl'),
                         parsed)
        for bad in ('', '<html></html>', '{}', '{"url": "x"}', 'null'):
            self.assertEqual(features.parse_mwmbl_results(bad), [])
        sources = {name: (url, kind)
                   for name, url, kind, _base
                   in features._search_sources('python 教程')}
        self.assertIn('mwmbl', sources)
        self.assertEqual(urllib.parse.urlparse(sources['mwmbl'][0]).hostname,
                         'mwmbl.org')
        self.assertEqual(sources['mwmbl'][1], 'mwmbl')

        def fetch(url):
            if self.source_for(url) == 'mwmbl':
                return fixture
            raise features.FetchError('connection_failed')

        with self.assertLogs(features.logger, 'INFO') as logs:
            out = features.web_search('Python 教程', fetcher=fetch, retries=0)
        self.assertIn('[mwmbl] Python 官方教程', out)
        self.assertIn("'mwmbl': 1", '\n'.join(logs.output))

        one = [('mwmbl', 'https://mwmbl.org/api/v1/search/?s=q',
                'mwmbl', 'https://mwmbl.org')]
        challenge = ('<html><head><title>人机验证</title></head>'
                     '<body>captcha</body></html>')
        with patch.object(features, '_search_sources', return_value=one), \
                self.assertLogs(features.logger, 'WARNING'):
            with self.assertRaises(features.FetchError) as caught:
                features.web_search('q', fetcher=lambda _url: challenge,
                                    retries=1)
        self.assertIn('反爬/验证码拦截[anti_bot]', str(caught.exception))
        with patch.object(features, '_search_sources', return_value=one), \
                self.assertLogs(features.logger, 'WARNING'):
            with self.assertRaises(features.FetchError) as caught:
                features.web_search('q', fetcher=lambda _url: '<html></html>',
                                    retries=1)
        self.assertIn('无结果[empty]', str(caught.exception))

    def test_bing_rss_and_baidu_new_layout_partial_success(self):
        rss = (
            '<rss><channel><item><title>检索测试 RSS</title>'
            '<link>https://example.com/rss-result</link>'
            '<description>RSS 摘要</description></item></channel></rss>'
        )
        baidu_html = (
            '<div class="result c-container new-pmd" '
            'mu="https://example.com/baidu-result">'
            '<h3 class="cosc-title">'
            '<a href="http://www.baidu.com/link?url=z">检索测试 百度</a></h3>'
            '<span class="summary-text_abc">百度摘要</span></div>'
        )

        def fetch(url):
            name = self.source_for(url)
            if name == 'bing_rss':
                return rss
            if name == 'baidu':
                return baidu_html
            raise features.FetchError('connection_failed')

        with self.assertLogs(features.logger, 'INFO') as logs:
            out = features.web_search('检索测试', fetcher=fetch, retries=1)
        self.assertIn('[bing_rss] 检索测试 RSS', out)
        self.assertIn('[baidu] 检索测试 百度', out)
        combined = '\n'.join(logs.output)
        self.assertIn("'bing_rss': 1", combined)
        self.assertIn("'baidu': 1", combined)
        self.assertIn("'cnbing': 'connection_failed'", combined)
        self.assertNotIn('web_search failed', combined)

    def test_all_sources_failed_is_redacted(self):
        cfg = self.search_cfg(web_search_retries=1)
        with patch.object(
                features, '_raw_fetch',
                side_effect=RuntimeError(
                    'SECRET_RAW https://bad.example/ QUERYSECRET')) as raw, \
                self.assertLogs(features.logger, 'WARNING') as logs:
            out = features.run_web_tool(
                'web_search', {'query': 'QUERYSECRET'}, cfg)
        self.assertEqual(raw.call_count, 16)
        self.assertIn('工具调用失败', out)
        self.assertIn('未知错误', out)
        self.assertIn('other', out)
        combined = out + '\n'.join(logs.output)
        for secret in ('SECRET_RAW', 'QUERYSECRET', 'bad.example'):
            self.assertNotIn(secret, combined)
        self.assertIn('web_search failed', combined)
        self.assertIn('web_search rejected', combined)

    def test_http_403_and_policy_failures_are_not_retried(self):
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
        # Only the allowlisted source is contacted, and HTTP 403 anti-bot
        # responses are not retried; the other sources fail local policy
        # checks and are also attempted once.
        self.assertEqual(opened, ['www.baidu.com'])
        self.assertIn('工具调用失败', out)
        self.assertIn('HTTP 403 失败[http_403]', out)
        self.assertIn('域名不在搜索白名单', out)
        combined = out + '\n'.join(logs.output)
        self.assertNotIn('Q_SECRET', combined)
        self.assertIn('web_search failed', combined)

    def test_retry_classification_skips_deterministic_failures(self):
        for code in ('timeout', 'connection_failed', 'other',
                     'http_408', 'http_500', 'http_502', 'http_503'):
            self.assertTrue(features._search_error_retryable(code), code)
        for code in ('fake_ip_denied', 'allowlist', 'dns_resolve_failed',
                     'non_public', 'redirect_limit', 'anti_bot',
                     'parse_error', 'empty', 'http_302', 'http_400',
                     'http_404', 'http_410', 'http_429'):
            self.assertFalse(features._search_error_retryable(code), code)

        bing_html = (
            '<h2><a href="https://example.com/result">QWORD 结果</a></h2>'
            '<p>QWORD 摘要</p>')
        failures = {
            'moegirl': 'fake_ip_denied',
            'wikipedia': 'non-public destination',
            'bing_rss': 'HTTP 403',
            'baidu': 'HTTP 302',
            'sogou': 'HTTP 429',
            'mwmbl': 'HTTP 404',
        }
        counts = defaultdict(int)
        lock = threading.Lock()

        def fetch(url):
            name = self.source_for(url)
            with lock:
                counts[name] += 1
            if name == 'cnbing':
                return bing_html
            if name == 'duckduckgo':
                raise features.FetchError('connection_failed')
            raise features.FetchError(failures[name])

        with self.assertLogs(features.logger, 'INFO') as logs:
            out = features.web_search(
                'QWORD', fetcher=fetch, retries=2)
        self.assertIn('QWORD 结果', out)
        self.assertEqual(dict(counts), {
            'moegirl': 1, 'wikipedia': 1, 'cnbing': 1, 'bing_rss': 1,
            'baidu': 1, 'sogou': 1, 'duckduckgo': 3, 'mwmbl': 1})
        combined = '\n'.join(logs.output)
        for pair in ("'moegirl': 'fake_ip_denied'",
                     "'wikipedia': 'non_public'",
                     "'bing_rss': 'http_403'",
                     "'baidu': 'http_302'",
                     "'sogou': 'http_429'",
                     "'duckduckgo': 'connection_failed'",
                     "'mwmbl': 'http_404'"):
            self.assertIn(pair, combined)
        self.assertNotIn('QWORD', combined)

        calls = []

        def flaky(url):
            calls.append(url)
            if len(calls) == 1:
                raise features.FetchError('HTTP 503')
            return bing_html

        one = [('cnbing', 'https://cn.bing.com/', 'html', '')]
        with patch.object(features, '_search_sources', return_value=one), \
                self.assertLogs(features.logger, 'INFO'):
            out = features.web_search('QWORD', fetcher=flaky, retries=1)
        self.assertEqual(len(calls), 2)
        self.assertIn('QWORD 结果', out)

    def test_total_budget_bounds_slow_source_and_returns_partial(self):
        release = threading.Event()
        bing_html = (
            '<h2><a href="https://example.com/result">测试标题</a></h2>'
            '<p>测试摘要</p>')

        def fetch(url):
            name = self.source_for(url)
            if name == 'cnbing':
                return bing_html
            if name == 'duckduckgo':
                release.wait(5)
                return '<html></html>'
            raise features.FetchError('connection_failed')

        started = time.monotonic()
        try:
            with self.assertLogs(features.logger, 'INFO') as logs:
                out = features.web_search(
                    '预算测试', fetcher=fetch, retries=2, budget=0.2)
        finally:
            release.set()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)
        self.assertIn('测试标题', out)
        combined = '\n'.join(logs.output)
        self.assertIn("'duckduckgo': 'timeout'", combined)
        self.assertIn("'cnbing': 1", combined)
        self.assertNotIn('预算测试', combined)

    def test_per_attempt_timeout_shrinks_within_budget(self):
        seen = []
        seen_caps = []
        lock = threading.Lock()

        def raw(url, timeout=15, **kwargs):
            with lock:
                seen.append(timeout)
                seen_caps.append(kwargs.get('max_bytes'))
            time.sleep(0.03)
            raise TimeoutError('slow')

        one = [('cnbing', 'https://cn.bing.com/', 'html', '')]
        with patch.object(features, '_search_sources', return_value=one), \
                patch.object(features, '_raw_fetch', side_effect=raw), \
                self.assertLogs(features.logger, 'WARNING'):
            with self.assertRaises(features.FetchError) as caught:
                features.web_search('q', retries=2, timeout=0.2,
                                    budget=0.15)
        self.assertIn('timeout', str(caught.exception))
        self.assertGreaterEqual(len(seen), 2)
        self.assertTrue(all(t <= 0.201 for t in seen))
        self.assertGreater(seen[0], seen[-1])
        self.assertEqual(set(seen_caps), {features.SEARCH_FETCH_MAX_BYTES})
        self.assertGreaterEqual(features.SEARCH_FETCH_MAX_BYTES, 1_000_000)

    def test_tool_passes_configured_lookup_budgets(self):
        cfg = self.search_cfg(
            web_tool_timeout_seconds=15,
            web_search_timeout_seconds=6,
            android_package_lookup_timeout_seconds=5,
        )
        with patch.object(features, 'web_search',
                          return_value='search-ok') as search:
            self.assertEqual(features.run_web_tool(
                'web_search', {'query': 'q'}, cfg), 'search-ok')
        self.assertEqual(search.call_args.kwargs['timeout'], 15.0)
        self.assertEqual(search.call_args.kwargs['budget'], 6.0)
        with patch.object(features, 'android_package_lookup',
                          return_value='pkg-ok') as lookup:
            self.assertEqual(features.run_web_tool(
                'android_package_lookup',
                {'package': 'com.example.demo'}, cfg), 'pkg-ok')
        self.assertEqual(lookup.call_args.kwargs['timeout'], 15.0)
        self.assertEqual(lookup.call_args.kwargs['budget'], 5.0)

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
            'moegirl', 'wikipedia', 'cnbing', 'bing_rss', 'baidu',
            'sogou', 'duckduckgo', 'mwmbl'})
        self.assertEqual(set(counts.values()), {1})
        msg = str(caught.exception)
        self.assertIn('无结果', msg)
        self.assertIn('empty', msg)
        self.assertNotIn('emptyquery', msg + '\n'.join(logs.output))
        self.assertIn('web_search failed', '\n'.join(logs.output))

    def test_challenge_page_is_classified_anti_bot_without_retry(self):
        challenge = (
            '<html><head><title>百度安全验证</title></head>'
            '<body><div id="captcha">请完成验证</div></body></html>')
        result = json.dumps({'query': {'pages': {'1': {
            'index': 1, 'title': '正常结果',
            'fullurl': 'https://zh.moegirl.org.cn/正常结果',
            'extract': '结果摘要'}}}}, ensure_ascii=False)
        counts = defaultdict(int)
        lock = threading.Lock()

        def fetch(url):
            name = self.source_for(url)
            with lock:
                counts[name] += 1
            if name == 'baidu':
                return challenge
            if name == 'moegirl':
                return result
            raise features.FetchError('timeout')

        with self.assertLogs(features.logger, 'INFO') as logs:
            out = features.web_search('challengequery', fetcher=fetch, retries=2)
        self.assertIn('[moegirl] 正常结果', out)
        self.assertEqual(counts['baidu'], 1)
        self.assertEqual(counts['moegirl'], 1)
        combined = '\n'.join(logs.output)
        self.assertIn("'baidu': 'anti_bot'", combined)
        self.assertNotIn('challengequery', combined)
        self.assertNotIn('安全验证', combined)

        with self.assertLogs(features.logger, 'WARNING') as logs:
            with self.assertRaises(features.FetchError) as caught:
                features.web_search(
                    'challengeonly', retries=0,
                    fetcher=lambda _url: challenge)
        message = str(caught.exception)
        self.assertIn('反爬/验证码拦截[anti_bot]', message)
        self.assertNotIn('challengeonly', message)
        self.assertNotIn('安全验证', message + '\n'.join(logs.output))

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
            features._search_error_code(
                features.FetchError('anti_bot')), 'anti_bot')
        self.assertEqual(
            features._search_error_code(RuntimeError('raw secret')), 'other')
        self.assertIn('HTTP 429', features._search_error_label('http_429'))
        self.assertIn('反爬', features._search_error_label('anti_bot'))
        self.assertIn('Fake-IP', features._search_error_label('fake_ip_denied'))
        self.assertEqual(features._search_retry_limit('bad'), 1)
        self.assertEqual(features._search_retry_limit(9), 3)
        self.assertEqual(features._search_retry_limit(-2), 0)


class AndroidPackageLookup(unittest.TestCase):
    PACKAGE = 'com.example.demo'

    @staticmethod
    def tencent_html():
        data = {'props': {'pageProps': {'dynamicCardResponse': {'data': {
            'components': [{'data': {'itemData': [
                {'pkg_name': 'com.example.recommended',
                 'name': '推荐应用'},
                {'pkg_name': 'com.example.demo', 'name': '示例应用',
                 'developer': '示例开发者', 'cate_name_new': '工具',
                 'description': '示例简介'},
            ]}}]}}}}}
        return ('<html><head><meta name="description" content="腾讯页"></head>'
                '<body><script id="__NEXT_DATA__" type="application/json">'
                + json.dumps(data, ensure_ascii=False)
                + '</script></body></html>')

    @staticmethod
    def xiaomi_html():
        return ('<html><head><title>示例应用-小米应用商店</title>'
                '<meta name="description" content="小米商店简介"></head>'
                '<body>com.example.demo</body></html>')

    @staticmethod
    def google_html():
        return ('<html><head>'
                '<meta property="og:title" content="示例应用 - Apps on Google Play">'
                '<meta property="og:description" content="Google 商店简介">'
                '</head><body>com.example.demo</body></html>')

    @staticmethod
    def fdroid_html():
        return ('<html><head><title>示例应用 | F-Droid - Free and Open '
                'Source Android App Repository</title>'
                '<meta name="description" content="F-Droid 简介"></head>'
                '<body>com.example.demo</body></html>')

    def pages(self):
        return {
            'sj.qq.com': self.tencent_html(),
            'app.mi.com': self.xiaomi_html(),
            'play.google.com': self.google_html(),
            'f-droid.org': self.fdroid_html(),
        }

    def test_parsers_require_exact_package_evidence(self):
        pkg = self.PACKAGE
        tencent = features._parse_tencent_package_page(
            self.tencent_html(), pkg)
        self.assertEqual(tencent, {
            'name': '示例应用', 'developer': '示例开发者',
            'category': '工具', 'summary': '示例简介'})
        self.assertIsNone(features._parse_tencent_package_page(
            self.tencent_html(), 'com.example.other'))
        self.assertIsNone(features._parse_tencent_package_page(
            '<script id="__NEXT_DATA__">{bad</script>', pkg))

        xiaomi = features._parse_xiaomi_package_page(
            self.xiaomi_html(), pkg)
        self.assertEqual(xiaomi['name'], '示例应用')
        self.assertEqual(xiaomi['summary'], '小米商店简介')
        self.assertIsNone(features._parse_xiaomi_package_page(
            '<title>示例应用-小米应用商店</title>', pkg))
        self.assertIsNone(features._parse_xiaomi_package_page(
            '<title>手机游戏应用商店_软件商店app下载-小米应用商店</title>'
            + pkg, pkg))

        google = features._parse_google_play_page(
            self.google_html(), pkg)
        self.assertEqual(google['name'], '示例应用')
        self.assertEqual(google['summary'], 'Google 商店简介')
        self.assertEqual(features._parse_google_play_page(
            '<title>另一应用 - Apps on Google Play</title>' + pkg,
            pkg)['name'], '另一应用')
        self.assertIsNone(features._parse_google_play_page(
            '<title>Not Found - Google Play</title>' + pkg, pkg))
        self.assertIsNone(features._parse_google_play_page(
            self.google_html(), 'com.example.other'))

        fdroid = features._parse_fdroid_package_page(
            self.fdroid_html(), pkg)
        self.assertEqual(fdroid['name'], '示例应用')
        self.assertEqual(fdroid['summary'], 'F-Droid 简介')
        self.assertIsNone(features._parse_fdroid_package_page(
            '<title>Page not found | F-Droid</title>' + pkg, pkg))
        self.assertIsNone(features._parse_fdroid_package_page(
            self.fdroid_html(), 'com.example.other'))

    def test_parallel_lookup_merges_fixed_sources(self):
        pages = self.pages()

        def fetch(url):
            return pages[urllib.parse.urlparse(url).hostname]

        with self.assertLogs(features.logger, 'INFO') as logs:
            out = features.android_package_lookup(
                self.PACKAGE, fetcher=fetch, retries=0)
        self.assertIn('[UNTRUSTED:web]', out)
        self.assertIn(f'Android 包名：{self.PACKAGE}', out)
        for text in ('[腾讯应用宝] 示例应用', '开发者：示例开发者',
                     '分类：工具', '简介：示例简介',
                     '[小米应用商店] 示例应用',
                     '[Google Play] 示例应用', '[F-Droid] 示例应用',
                     f'https://sj.qq.com/appdetail/{self.PACKAGE}',
                     f'https://app.mi.com/details?id={self.PACKAGE}',
                     'https://apkpure.com/search?q=', 'apkmirror.com',
                     'apkcombo.com', 'coolapk.com'):
            self.assertIn(text, out)
        self.assertNotIn('推荐应用', out)
        combined = out + '\n'.join(logs.output)
        self.assertIn('android_package_lookup sources=', combined)
        self.assertIn('matched=4', combined)

    def test_retry_and_partial_failures_are_redacted(self):
        counts = defaultdict(int)
        pages = self.pages()
        lock = threading.Lock()

        def fetch(url):
            host = urllib.parse.urlparse(url).hostname
            with lock:
                counts[host] += 1
                attempt = counts[host]
            if host == 'sj.qq.com':
                return pages[host]
            if host == 'app.mi.com':
                if attempt == 1:
                    raise features.FetchError('connection_failed')
                return pages[host]
            if host == 'play.google.com':
                raise features.FetchError('HTTP 404')
            raise TimeoutError(
                'timed out https://secret.example/ LEAK_MARKER')

        with self.assertLogs(features.logger, 'INFO') as logs:
            out = features.android_package_lookup(
                self.PACKAGE, fetcher=fetch, retries=1)
        self.assertEqual(dict(counts), {
            'sj.qq.com': 1, 'app.mi.com': 2,
            'play.google.com': 1, 'f-droid.org': 2})
        self.assertIn('[腾讯应用宝] 示例应用', out)
        self.assertIn('[小米应用商店] 示例应用', out)
        self.assertNotIn('[Google Play]', out)
        self.assertNotIn('[F-Droid]', out)
        self.assertIn('Google Play=未收录[not_found]', out)
        self.assertIn('F-Droid=超时[timeout]', out)
        self.assertIn('未命中/失败来源', out)
        combined = out + '\n'.join(logs.output)
        self.assertIn('matched=2', combined)
        for secret in ('secret.example', 'LEAK_MARKER', 'timed out'):
            self.assertNotIn(secret, combined)

    def test_deterministic_failures_are_not_retried(self):
        counts = defaultdict(int)
        lock = threading.Lock()

        def fetch(url):
            host = urllib.parse.urlparse(url).hostname
            with lock:
                counts[host] += 1
            if host == 'sj.qq.com':
                raise features.FetchError('HTTP 403')
            if host == 'app.mi.com':
                raise features.FetchError('fake_ip_denied')
            if host == 'play.google.com':
                raise features.FetchError('HTTP 404')
            raise TimeoutError('timed out https://secret.example/ LEAK')

        with self.assertLogs(features.logger, 'INFO') as logs:
            out = features.android_package_lookup(
                self.PACKAGE, fetcher=fetch, retries=2)
        self.assertEqual(dict(counts), {
            'sj.qq.com': 1, 'app.mi.com': 1, 'play.google.com': 1,
            'f-droid.org': 3})
        self.assertIn('未在固定应用商店来源查到该包名', out)
        self.assertIn('HTTP 403 失败[http_403]', out)
        self.assertIn('代理 Fake-IP 解析被拒', out)
        self.assertIn('未收录[not_found]', out)
        self.assertIn('超时[timeout]', out)
        combined = out + '\n'.join(logs.output)
        for secret in ('secret.example', 'LEAK'):
            self.assertNotIn(secret, combined)
        self.assertNotIn(self.PACKAGE, '\n'.join(logs.output))

    def test_total_budget_bounds_slow_source(self):
        pages = self.pages()
        release = threading.Event()

        def fetch(url):
            host = urllib.parse.urlparse(url).hostname
            if host == 'f-droid.org':
                release.wait(5)
            return pages[host]

        started = time.monotonic()
        try:
            with self.assertLogs(features.logger, 'INFO') as logs:
                out = features.android_package_lookup(
                    self.PACKAGE, fetcher=fetch, retries=0, budget=0.2)
        finally:
            release.set()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)
        self.assertIn('[腾讯应用宝] 示例应用', out)
        self.assertIn('F-Droid=超时[timeout]', out)
        self.assertIn("'fdroid': 'timeout'", '\n'.join(logs.output))

    def test_no_match_is_not_an_error(self):
        def fetch(url):
            return '<html><head><title>通用页</title></head></html>'

        with self.assertLogs(features.logger, 'INFO') as logs:
            out = features.android_package_lookup(
                self.PACKAGE, fetcher=fetch, retries=0)
        self.assertIn('[UNTRUSTED:web]', out)
        self.assertIn('未在固定应用商店来源查到该包名', out)
        self.assertEqual(out.count('未收录[not_found]'), 4)
        self.assertIn('备用查询入口', out)
        combined = out + '\n'.join(logs.output)
        self.assertIn('android_package_lookup no match', combined)
        self.assertIn('matched=0', combined)

    def test_all_sources_failed_via_tool_is_redacted(self):
        cfg = dict(
            web_tools_enabled=True,
            web_allow_proxy_fake_ip=True,
            android_package_allowed_hosts=list(
                features.DEFAULT_ANDROID_PACKAGE_ALLOWED_HOSTS),
            android_package_lookup_retries=1,
            android_package_lookup_max_chars=2500,
            plugins={'web': {'enabled': True, 'allowFrom': ['*']}},
        )
        with patch.object(
                features, '_raw_fetch',
                side_effect=RuntimeError(
                    'SECRET_RAW https://bad.example/ LEAK_QUERY')) as raw, \
                self.assertLogs(features.logger, 'WARNING') as logs:
            out = features.run_web_tool(
                'android_package_lookup', {'package': self.PACKAGE}, cfg)
        self.assertEqual(raw.call_count, 8)
        self.assertIn('工具调用失败', out)
        self.assertIn('package lookup failed', out)
        self.assertIn('未知错误[other]', out)
        combined = out + '\n'.join(logs.output)
        for secret in ('SECRET_RAW', 'bad.example', 'LEAK_QUERY',
                       self.PACKAGE, 'RuntimeError'):
            self.assertNotIn(secret, combined)
        self.assertIn('android_package_lookup failed', combined)
        self.assertIn('android_package_lookup rejected', combined)

    def test_invalid_package_names_rejected_without_echo(self):
        fetch = Mock()
        bad_names = (
            '', 'com', 'com..x', '.com.x', 'com.x/y', 'com.x y',
            'com.x?TOKEN', '1com.example', 'com.中文', 'a' * 201,
            'com.' + 'a' * 200,
        )
        for bad in bad_names:
            with self.assertRaises(features.FetchError) as caught:
                features.android_package_lookup(bad, fetcher=fetch)
            msg = str(caught.exception)
            self.assertEqual(msg, 'invalid Android package name')
            if bad:
                self.assertNotIn(bad, msg)
        fetch.assert_not_called()

    def test_fake_ip_exact_sources_and_empty_allowlist_fail_closed(self):
        pages = self.pages()
        opened = []

        def make_opener(no_redirect, *, fake_host=None):
            opened.append(fake_host)
            opener = Mock()
            opener.open.side_effect = lambda req, timeout=None: response(
                body=pages[urllib.parse.urlparse(req.full_url).hostname]
                .encode())
            return opener

        cfg = dict(
            web_tools_enabled=True,
            web_allow_proxy_fake_ip=True,
            android_package_allowed_hosts=list(
                features.DEFAULT_ANDROID_PACKAGE_ALLOWED_HOSTS),
            android_package_lookup_retries=0,
            android_package_lookup_max_chars=2500,
            plugins={'web': {'enabled': True, 'allowFrom': ['*']}},
        )
        with patch('socket.getaddrinfo',
                   return_value=addresses('198.18.1.5')), \
                patch('public_transport.opener', side_effect=make_opener), \
                self.assertLogs(features.logger, 'INFO'):
            out = features.run_web_tool(
                'android_package_lookup', {'package': self.PACKAGE}, cfg)
        self.assertIn('[腾讯应用宝] 示例应用', out)
        self.assertEqual(set(opened),
                         set(features.ANDROID_PACKAGE_SOURCE_HOSTS))

        cfg['android_package_allowed_hosts'] = []
        with patch('socket.getaddrinfo') as dns, \
                patch('public_transport.opener') as op, \
                self.assertLogs(features.logger, 'WARNING'):
            out = features.run_web_tool(
                'android_package_lookup', {'package': self.PACKAGE}, cfg)
        self.assertIn('工具调用失败', out)
        self.assertIn('allowlist', out)
        dns.assert_not_called()
        op.assert_not_called()

    def test_fake_ip_scope_does_not_widen_sources(self):
        self.assertEqual(features._package_fake_host_grants([]), frozenset())
        self.assertEqual(features._package_fake_host_grants(['play.google.com']),
                         frozenset({'play.google.com'}))
        with patch('socket.getaddrinfo',
                   return_value=addresses('198.18.0.1')), \
                patch('public_transport.opener') as op:
            # Default Fake-IP scope stays web_search sources only.
            with self.assertRaisesRegex(features.FetchError,
                                        'fake_ip_denied'):
                features._raw_fetch(
                    'https://sj.qq.com/',
                    allowed_hosts=['sj.qq.com'], allow_proxy_fake_ip=True,
                    fake_host_grants=['sj.qq.com'])
            # Parent-domain allowlist + arbitrary subdomain never widens scope.
            with self.assertRaisesRegex(features.FetchError,
                                        'fake_ip_denied'):
                features._raw_fetch(
                    'https://evil.qq.com/', allowed_hosts=['qq.com'],
                    allow_proxy_fake_ip=True,
                    fake_host_grants=['evil.qq.com'],
                    fake_host_scope=features.ANDROID_PACKAGE_SOURCE_HOSTS)
            op.return_value.open.return_value = response(body=b'ok')
            self.assertEqual(features._raw_fetch(
                'https://sj.qq.com/', allowed_hosts=['sj.qq.com'],
                allow_proxy_fake_ip=True,
                fake_host_grants=['sj.qq.com'],
                fake_host_scope=features.ANDROID_PACKAGE_SOURCE_HOSTS), 'ok')
            self.assertEqual(op.call_args.kwargs['fake_host'], 'sj.qq.com')

    def test_plugin_gate_allows_wildcard_only_in_group(self):
        from plugin_core import ToolContext
        registry = features.build_tool_registry()
        self.assertIsNotNone(registry.get('android_package_lookup'))

        def call(scene, cfg):
            args = {'package': self.PACKAGE}
            ctx = ToolContext(
                cfg=cfg, scene=scene, bot_role='member',
                member_role='member', sender='user',
                approval=('android_package_lookup', args),
                extras={'_tool_name': 'android_package_lookup'})
            return registry.run('android_package_lookup', args, ctx)

        base = dict(
            web_tools_enabled=True,
            android_package_allowed_hosts=[],
            android_package_lookup_retries=0,
            plugins={'web': {'enabled': True, 'allowFrom': ['*']}},
        )
        with self.assertLogs(features.logger, 'WARNING'):
            group = call('group', base)
        self.assertNotIn('无权限', group)
        self.assertIn('工具调用失败', group)
        self.assertIn('package lookup failed', group)

        private = call('private', base)
        self.assertIn('无权限', private)
        self.assertFalse(private.ok)

        explicit = dict(
            base, plugins={'web': {'enabled': True, 'allowFrom': ['user']}})
        with self.assertLogs(features.logger, 'WARNING'):
            allowed_private = call('private', explicit)
        self.assertNotIn('无权限', allowed_private)
        self.assertIn('package lookup failed', allowed_private)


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
