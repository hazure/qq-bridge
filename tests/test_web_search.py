"""Offline DuckDuckGo search and registry contract tests."""
import json
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus

import features


LITE = 'https://lite.duckduckgo.com/lite/?q='
HTML = 'https://html.duckduckgo.com/html/?q='
TARGET = 'https://example.org/docs?a=1&b=2'
LINK = '//duckduckgo.com/l/?uddg=' + quote_plus(TARGET) + '&amp;rut=abc'
PAGE = f'''<html><body><table>
<tr><td><a class="result-link" href="{LINK}">搜索 &amp; Python</a></td></tr>
<tr><td class="result-snippet">中文 <b>文档</b> &amp; examples</td></tr>
</table></body></html>'''
AD = '''<table><tr><td><a class="result-link" href="//duckduckgo.com/y.js?ad_domain=ads.example">Ad</a></td></tr>
<tr><td class="result-snippet">Sponsored</td></tr></table>'''
HTML_PAGE = f'''<div class="result results_links web-result">
<h2><a class="result__a" href="{LINK}">搜索 &amp; Python</a></h2>
<a class="result__snippet" href="{LINK}">中文 文档 &amp; examples</a></div>'''
EMPTY = '<html><body><div class="no-results">No results found for python</div></body></html>'
CHALLENGE = '''<form id="challenge-form" action="//duckduckgo.com/anomaly.js">
Unfortunately, bots use DuckDuckGo too. Please complete the following challenge.</form>'''


class WebSearch(unittest.TestCase):
    def setUp(self):
        for target in ('socket.getaddrinfo', 'socket.socket.connect'):
            guard = patch(target, side_effect=AssertionError('unexpected network access'))
            mock = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(mock.assert_not_called)

    def payload(self, raw, status):
        self.assertIsInstance(raw, str)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            self.fail(f'Expected JSON for {status}, received {raw[:100]!r}')
        self.assertIsInstance(data, dict)
        self.assertEqual(data['status'], status)
        self.assertIsInstance(data['ok'], bool)
        self.assertIsInstance(data['results'], list)
        if status == 'ok':
            self.assertTrue(data['ok'])
            self.assertTrue(data['results'])
        else:
            self.assertEqual(data['results'], [])
            if status != 'empty':
                self.assertFalse(data['ok'])
        return data

    def search(self, fetcher, status, query='python'):
        raw = features.web_search(query, fetcher=fetcher)
        encoded = quote_plus(query)
        requests = [call(LITE + encoded)]
        if fetcher.call_count == 2:
            requests.append(call(HTML + encoded))
        self.assertEqual(fetcher.call_args_list, requests)
        data = self.payload(raw, status)
        self.assertEqual(data['query'], query)
        self.assertEqual(data['encoded_query'], encoded)
        self.assertIsInstance(data['warnings'], list)
        self.assertEqual(data['untrusted_marker'], '[UNTRUSTED:web]')
        self.assertIs(data['fallback_used'], len(requests) == 2)
        self.assertEqual(data['source'], 'duckduckgo_html' if len(requests) == 2
                         else 'duckduckgo_lite')
        return data

    def test_languages_and_encoding(self):
        for query in ('猫', '如何在安卓手机上使用离线开发环境查阅中文技术文档' * 5,
                      '東京 天気', 'Python documentation', 'C++ & 中文 /?#% +'):
            with self.subTest(query=query):
                fetch = Mock(return_value=PAGE)
                self.search(fetch, 'ok', query)
                fetch.assert_called_once_with(LITE + quote_plus(query))

    def test_lite_skips_ad_and_decodes_redirect(self):
        fetch = Mock(return_value=PAGE.replace('<body>', '<body>' + AD))
        data = self.search(fetch, 'ok')
        self.assertFalse(data['fallback_used'])
        self.assertEqual(data['results'], [dict(title='搜索 & Python', url=TARGET,
                                                domain='example.org',
                                                snippet='中文 文档 & examples')])

    def test_empty(self):
        data = self.search(Mock(return_value=EMPTY), 'empty')
        self.assertFalse(data['ok'])
        self.assertTrue(data['fallback_used'])

    def test_html_after_empty_or_challenge(self):
        for page in (EMPTY, CHALLENGE):
            data = self.search(Mock(side_effect=[page, HTML_PAGE]), 'ok', '中 "文" & #?')
            self.assertTrue(data['fallback_used'])
            self.assertEqual(data['results'][0]['url'], TARGET)

    def test_challenge(self):
        self.search(Mock(return_value=CHALLENGE), 'blocked')

    def test_unrecognized_html(self):
        self.search(Mock(return_value='<html><table><tr><td>broken <a href="'),
                    'parse_error')

    def test_rate_limited(self):
        def limited(url):
            raise HTTPError(url, 429, 'Too Many Requests', {'Retry-After': '45'}, None)

        data = self.search(Mock(side_effect=limited), 'rate_limited')
        self.assertEqual(str(data['retry_after']), '45')
        self.assertFalse(data['fallback_used'])

    def test_network_failure_stops_after_html(self):
        fetch = Mock(side_effect=URLError('offline'))
        self.search(fetch, 'network_error')
        self.assertEqual(fetch.call_count, 2)

    def test_html_recovers_after_lite_failure(self):
        fetch = Mock(side_effect=[URLError('offline'), HTML_PAGE])
        data = self.search(fetch, 'ok', '中 文+')
        self.assertTrue(data['fallback_used'])
        self.assertEqual(data['results'][0]['url'], TARGET)
        self.assertEqual(data['results'][0]['title'], '搜索 & Python')

    def run_search(self, *, scene='group', sender='user', enabled=True,
                   allowed=('*',), approved=True):
        cfg = dict(web_tools_enabled=True, plugins={
            'web': {'enabled': enabled, 'allowFrom': list(allowed)}})
        args = {'query': '搜索 Python'}
        return features.run_tool('web_search', args, cfg, sender=sender,
                                 member_role='member', scene=scene,
                                 approval=('web_search', args) if approved else None)

    def test_registry_success_is_single_json_object(self):
        search = features.web_search
        fetch = Mock(return_value=PAGE)
        with patch.object(features, 'web_search',
                          side_effect=lambda q, **kw: search(q, fetcher=fetch, **kw)):
            data = self.payload(self.run_search(), 'ok')
        self.assertEqual(data['query'], '搜索 Python')
        self.assertEqual(data['results'][0]['url'], TARGET)
        self.assertEqual(data['untrusted_marker'], '[UNTRUSTED:web]')
        fetch.assert_called_once_with(LITE + quote_plus('搜索 Python'))

    def test_long_query_tool_message_roundtrip(self):
        query = '萌娘百科 柚子社 角色列表 ' * 5
        args = {'query': query}
        cfg = dict(web_tools_enabled=True, tool_result_max_chars=1000,
                   plugins={'web': {'enabled': True, 'allowFrom': ['*']}})
        search = features.web_search
        with patch.object(features, 'web_search', side_effect=lambda q, **kw:
                          search(q, fetcher=lambda url: PAGE, **kw)):
            raw = features.run_tool('web_search', args, cfg, sender='user', scene='group',
                                    member_role='member', approval=('web_search', args))
        wire = json.dumps([{'role': 'tool', 'tool_call_id': 'abc', 'content': raw}])
        result = self.payload(json.loads(wire)[0]['content'], 'ok')
        self.assertEqual(result['query'], query)
        self.assertLessEqual(len(raw), 1000)

    def test_registry_denials_are_blocked_before_search(self):
        for options in (dict(scene='private'), dict(sender=''), dict(enabled=False),
                        dict(allowed=('other',)), dict(allowed=()), dict(approved=False)):
            with self.subTest(options=options), patch.object(features, 'web_search') as search:
                raw = self.run_search(**options)
                search.assert_not_called()
                self.payload(raw, 'blocked')


if __name__ == '__main__':
    unittest.main()
