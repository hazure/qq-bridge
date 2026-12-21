"""DuckDuckGo search via the bridge's guarded web_fetch transport."""
import hashlib
import json
import logging
import re
import threading
import time
from collections import Counter, deque
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote_plus, urlsplit


_ENGINES = (('duckduckgo_lite', 'https://lite.duckduckgo.com/lite/?q='),
            ('duckduckgo_html', 'https://html.duckduckgo.com/html/?q='))
_recent = deque(maxlen=17)
_lock = threading.Lock()
_logger = logging.getLogger('qq-bridge')


def recent_summary():
    with _lock:
        return dict(Counter(_recent))


def _payload(query):
    return dict(ok=False, status='blocked', query=query, encoded_query=quote_plus(query),
                source=_ENGINES[0][0], results=[], warnings=[],
                untrusted_marker='[UNTRUSTED:web]', fallback_used=False)


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))


def _finish(data, start, http_status=None):
    with _lock:
        _recent.append(data['status'])
        counts = dict(Counter(_recent))
    event = dict(timestamp=time.time(), query_hash=hashlib.sha256(
        data['query'].encode()).hexdigest(), encoded_query_len=len(data['encoded_query']),
        source=data['source'], status=data['status'], result_count=len(data['results']),
        duration_ms=round((time.monotonic() - start) * 1000),
        fallback_used=data['fallback_used'], http_status=http_status,
        retry_after=data.get('retry_after'), recent_17=counts)
    _logger.info('web_search %s', _json(event))
    return _json(data)


def blocked(query, reason):
    start = time.monotonic()
    data = _payload(query)
    data['warnings'].append(str(reason))
    return _finish(data, start)


def _result(title, snippet, url):
    if url.startswith('//'):
        url = 'https:' + url
    elif url.startswith('/l/?'):
        url = 'https://duckduckgo.com' + url
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').rstrip('.')
        if host == 'duckduckgo.com' or host.endswith('.duckduckgo.com'):
            if parts.path.rstrip('/') != '/l':
                return None
            url = parse_qs(parts.query).get('uddg', [''])[0]
            parts = urlsplit(url)
        if (parts.scheme not in ('http', 'https') or not parts.hostname or
                parts.username is not None or re.search(r'[\s\x00-\x1f\\]', url)):
            return None
        return dict(title=' '.join(title.split()) or parts.hostname,
                    snippet=' '.join(snippet.split()), url=url, domain=parts.hostname)
    except ValueError:  # malformed host in a single result
        return None


class _Results(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.field = self.end_tag = None
        self.ad_depth = self.depth = 0
        self.text = []
        self.challenge = self.empty = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get('class') or '').lower().split())
        if tag == 'form' and (attrs.get('id') == 'challenge-form' or
                              'anomaly.js' in (attrs.get('action') or '')):
            self.challenge = True
        if classes & {'no-results', 'no-results__message'}:
            self.empty = True
        ad = classes & {'ad', 'result--ad', 'result--sponsored', 'sponsored', 'result-sponsored'}
        if tag in ('div', 'tr', 'li', 'article'):
            self.depth += 1
            if ad and not self.ad_depth:
                self.ad_depth = self.depth
        if tag in ('br', 'tr', 'div', 'p', 'li'):
            self.text.append('\n')
        if tag == 'a' and classes & {'result-link', 'result__a'}:
            href = '' if ad or self.ad_depth else (attrs.get('href') or '')
            self.rows.append(([], [], href))
            self.field, self.end_tag = self.rows[-1][0], tag
        elif self.rows and classes & {'result-snippet', 'result__snippet'}:
            self.field, self.end_tag = self.rows[-1][1], tag

    def handle_endtag(self, tag):
        if tag == self.end_tag or tag in ('tr', 'td', 'h2'):
            self.field = self.end_tag = None
        if tag in ('div', 'tr', 'li', 'article'):
            if self.depth == self.ad_depth:
                self.ad_depth = 0
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data):
        if self.lasttag in ('script', 'style'):
            return
        self.text.append(data)
        if self.field is not None:
            self.field.append(data)


def _numbered(text):
    for block in re.split(r'(?m)^[ \t]*\d+[.)、]\s+', text)[1:]:
        match = re.search(r'https?://[^\s<>]+', block)
        if match:
            before = block[:match.start()].strip().splitlines()
            after = block[match.end():].strip().splitlines()
            lines = before + after
            yield _result(lines[0] if lines else '', ' '.join(lines[1:]), match.group())


def _parse(raw):
    page = _Results()
    page.feed(raw)
    page.close()
    text = ''.join(page.text)
    lower = text.lower()
    if page.challenge or any(s in lower for s in ('bots use duckduckgo', 'verify you are human',
                                                  'complete the following challenge')):
        return 'blocked', [], text
    if page.rows:
        rows = (_result(''.join(title), ''.join(snippet), url)
                for title, snippet, url in page.rows)
    else:
        rows = _numbered(text)
    results = {}
    for row in rows:
        if row:
            results.setdefault(row['url'], row)
    if results:
        return 'ok', list(results.values()), text
    if page.empty or 'no results found' in lower or '没有找到相关结果' in lower:
        return 'empty', [], text
    if 'too many requests' in lower:
        return 'rate_limited', [], text
    if 'captcha' in lower or 'access denied' in lower:
        return 'blocked', [], text
    return 'parse_error', [], text


def _fit(data, rows, limit, max_chars):
    # Budget the serialized JSON, preserving complete URLs and required metadata.
    data.update(ok=True, status='ok')
    remaining = max_chars - len(_json(data))
    for row in rows[:max(0, limit)]:
        cost = len(_json(row)) + bool(data['results'])
        for key in ('snippet', 'title'):
            if cost <= remaining:
                break
            old = row[key]
            row[key] = old[:max(0, len(old) - (cost - remaining))]
            cost = len(_json(row)) + bool(data['results'])
        if cost <= remaining:
            data['results'].append(row)
            remaining -= cost
    if not data['results']:
        data.update(ok=False, status='empty')


def search(query, *, fetch, timeout=15, limit=5, max_chars=3000, fetcher=None,
           allowed_hosts=None, **options):
    start = time.monotonic()
    data = _payload(query)
    for index, (source, prefix) in enumerate(_ENGINES):
        data.update(source=source, fallback_used=bool(index))
        url = prefix + data['encoded_query']
        meta = {}
        status, rows = 'parse_error', []

        def extract(raw):
            nonlocal status, rows
            status, rows, text = _parse(raw)
            return text

        try:
            if fetcher is not None:
                raw = fetcher(url)
                meta['http_status'] = 200
                extract(raw)
            else:
                fetch(url, timeout=timeout, max_chars=8000, allowed_hosts=allowed_hosts,
                      source='search_engine', extractor=extract, metadata=meta, **options)
        except HTTPError as exc:
            with exc:
                meta.update(http_status=exc.code, retry_after=(exc.headers or {}).get('Retry-After'))
            status = 'network_error'
        except Exception as exc:
            code = str(exc)
            if code.startswith(('host not in allowlist', 'blocked_ip', 'result_redirect_blocked',
                                'unknown_redirect_blocked', 'suspicious_domain')):
                status = 'blocked'
            elif code.startswith('rate_limited'):
                status = 'rate_limited'
            else:
                status = 'parse_error' if meta.get('http_status') == 200 else 'network_error'
        http_status = meta.get('http_status')
        if meta.get('warning'):
            data['warnings'].append(meta['warning'])
        if http_status == 429 or status == 'rate_limited':
            status = 'rate_limited'
            retry = str(meta.get('retry_after'))
            if re.fullmatch(r'[0-9]{1,9}', retry):
                data['retry_after'] = int(retry)
        elif http_status in (401, 403, 202):
            status = 'blocked'
        data['status'] = status
        if status == 'ok':
            _fit(data, rows, limit, max_chars)
        if status in ('ok', 'rate_limited') or index:
            break
        data['warnings'].append(source + ':' + status)
    return _finish(data, start, http_status)
