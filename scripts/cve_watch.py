"""Read-only feeds, append reviewed-format candidates; never execute remote text."""
import argparse
import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
DEBT = ROOT / 'SECURITY_DEBT.md'
ID = re.compile(r'CVE-\d{4}-\d{4,}')
WORDS = ('qqbot', 'QQ Bot', 'OpenClaw', 'LLM agent', 'prompt injection', 'memory poisoning')
OWASP = 'https://genai.owasp.org/agentic-applications-2026/'


def read(url):
    with urlopen(url, timeout=30) as response:
        return response.read(16_000_000).decode('utf8')


def nvd(since, until):
    for word in WORDS:
        start = 0
        while True:
            time.sleep(6.2)  # unauthenticated NVD: five requests per 30s
            query = urlencode(dict(keywordSearch=word, lastModStartDate=since,
                                   lastModEndDate=until, startIndex=start))
            data = json.loads(read('https://services.nvd.nist.gov/rest/json/cves/2.0?' + query))
            for item in data['vulnerabilities']:
                cve = item['cve']
                if cve['vulnStatus'] != 'Rejected':
                    yield cve['id'], ' '.join(d['value'] for d in cve['descriptions'])
            start += len(data['vulnerabilities'])
            if start >= data['totalResults'] or not data['vulnerabilities']:
                break


def github(since):
    # This endpoint ignores page=N. gh follows the Link: rel=next cursor;
    # the timeout bounds the entire scan rather than each individual request.
    query = urlencode(dict(modified='>='+since, per_page=100))
    pages = json.loads(subprocess.check_output(
        ['gh', 'api', '--hostname', 'github.com', '--paginate', '--slurp',
         'advisories?' + query], timeout=180, stderr=subprocess.DEVNULL))
    seen = set()
    for rows in pages:
        if rows:
            first = rows[0]['ghsa_id']
            if first in seen:
                raise ValueError('GHSA repeated page')
            seen.add(first)
        for row in rows:
            text = f"{row['summary']} {row.get('description','')}"
            if row.get('cve_id') and not row.get('withdrawn_at') and any(w.lower() in text.lower() for w in WORDS):
                yield row['cve_id'], text


def owasp():
    for page in ('asi01-agent-goal-hijack', 'asi02-tool-misuse-and-exploitation',
                 'asi03-identity-and-privilege-abuse', 'asi05-unexpected-code-execution-rce',
                 'asi06-memory-context-poisoning'):
        for ident in ID.findall(read(OWASP + page + '/')):
            yield ident, page


def boundary(text):
    for pattern, label in [('ssrf|redirect|media|download','出站白名单'), ('memory|poison','记忆来源'),
                           ('auth|access control|privilege','授权'), ('qqbot|qq bot|markup','QQ 出口')]:
        if re.search(pattern, text, re.I):
            return label
    return '工具注入'


def check(doc):
    tests = ast.parse((ROOT/'tests/test_security.py').read_text())
    functions = {n.name for n in tests.body if isinstance(n, ast.FunctionDef)}
    for number, line in enumerate(doc.splitlines(), 1):
        if not line.startswith('| CVE-') or not ('待验' in line or '待修' in line):
            continue
        if not functions.intersection(re.findall(r'\btest_\w+', line)):
            print(f'::warning file=SECURITY_DEBT.md,line={number}::缺少 tests/test_security.py 行为测试')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--refresh', action='store_true')
    args = parser.parse_args()
    doc = DEBT.read_text()
    if args.check:
        return check(doc)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    since, until = [(now-timedelta(days=d)).strftime('%Y-%m-%dT%H:%M:%SZ') for d in (14,0)]
    known = set(ID.findall(doc))
    errors = []
    for source, rows in [('NVD',nvd(since,until)), ('GHSA',github(since)), ('OWASP',owasp())]:
        try:
            for ident, text in rows:
                if not ID.fullmatch(ident) or ident in known:
                    continue
                known.add(ident)
                doc += f'| {ident} | 待判定：{boundary(text)} ({source}) | 待验 | 待修 | — | 分级后补独立回归 |\n'
                print('New:', ident, source)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            errors.append(source)
            print(f'::warning::{source} feed incomplete: {type(exc).__name__} {getattr(exc,"code","")}')
    DEBT.write_text(doc)
    check(doc)
    if errors:
        raise SystemExit('Incomplete feeds: ' + ', '.join(errors))


if __name__ == '__main__':
    main()
