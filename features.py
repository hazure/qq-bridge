#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bot feature layer for qq-bridge (2026-12-20): memory, self-silence,
web tools (web_fetch / web_search) and group moderation detection.

Pure standard library on purpose: the daemon imports this module, and
the offline tests (tests/test_features.py) exercise it without the QQ
SDK, httpx, or any model weights.

Design notes
------------
Memory     : state/memories.json, scoped per group / per user.  The
             model stores facts by emitting ``[记住:...]`` markers
             (stripped before sending); members can also say
             「记住xxx」.  Relevant memories are injected into the
             generation context.  Deduped, capped, expiring.
Silence    : state/silence.json, per chat.  The model emits
             ``[禁言:N]`` (minutes) or a member commands it; while
             active the bot is completely silent in that chat, @
             included.  The owner can lift it early.
Web tools  : DeepSeek function calling (tools parameter) with
             web_fetch(url) / web_search(query).  SSRF-guarded:
             http/https only, host must resolve to public addresses,
             redirects re-validated, size/time capped.
Moderation : every group message is screened.  Layers, cheapest
             first: (1) built-in + config sensitive-word list,
             (2) optional TinyBERT-style text-classification model
             (config ``moderation_model``, any HF sequence-
             classification id, loaded lazily via transformers in
             the decision venv; empty = off), (3) the local Laya
             decision model with a moderation question (daemon side,
             config ``moderation_use_laya``).  A hit bypasses the
             reply-decision model: the daemon recalls the member's
             message and asks the LLM for a short reminder.  The
             word list is deliberately conservative (severe abuse /
             threats / spam patterns only) — a false recall costs
             far more than a missed one.  Replace/extend via config
             ``moderation_extra_words``; swap the model via
             ``moderation_model`` without code changes.
"""

from __future__ import annotations

import html
import ipaddress
import logging
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

# ── shared JSON state helpers ─────────────────────────────────────────

def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    os.replace(tmp, path)


# ── memory ────────────────────────────────────────────────────────────

_MEMORY_MARKER_RE = re.compile(r"\[\s*记住\s*[:：]\s*([^\]]{1,200})\]")
_SILENCE_MARKER_RE = re.compile(r"\[\s*禁言\s*[:：]?\s*(\d{1,4})?\s*\]")


_NULL_LEAK_RE = re.compile(
    r"(?i)^\s*(?:null|none|undefined|nil|nan)(?![a-z])[\s:：,，。.!！?？\-—]*")
_NULL_LINE_RE = re.compile(r"(?im)^\s*(?:null|none|undefined)\s*$")


def strip_null_leak(text: str) -> str:
    """Drop leaked null/None/undefined prefixes and standalone lines
    (model/tool artifacts, e.g. a reply starting with 'null没搜到')."""
    text = _NULL_LINE_RE.sub("", str(text or ""))
    prev = None
    while prev != text:
        prev = text
        text = _NULL_LEAK_RE.sub("", text, count=1)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_markers(text: str) -> tuple:
    """Pull [记住:...] / [禁言:N] markers out of a model reply.

    Returns (clean_text, memories, silence_minutes_or_None).  Markers
    are internal instructions and must never reach the group."""
    memories = [m.strip() for m in _MEMORY_MARKER_RE.findall(text or "")
                if m.strip()]
    silence = None
    m = _SILENCE_MARKER_RE.search(text or "")
    if m:
        silence = int(m.group(1)) if m.group(1) else 0  # 0 = default
    clean = _MEMORY_MARKER_RE.sub("", text or "")
    clean = _SILENCE_MARKER_RE.sub("", clean)
    clean = strip_null_leak(clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, memories, silence


def _norm_memory(text: str) -> str:
    return re.sub(r"[\s，。！？!?、,.~～…]+", "", str(text or "")).lower()


class MemoryStore:
    """state/memories.json: {scope: [{text, at, expires_at, source}]}.

    Scope is ``group:<group_openid>`` for shared group facts and
    ``user:<openid>`` for per-person facts.  Caps and TTL come from
    config at call time so hot-reloaded values apply immediately."""

    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / "memories.json"

    def _load(self) -> dict:
        data = _read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _prune(entries: list, now: float) -> list:
        return [e for e in entries
                if isinstance(e, dict) and e.get("text")
                and float(e.get("expires_at") or 0) > now]

    def add(self, scope: str, text: str, *, max_items: int = 200,
            ttl_days: float = 180, source: str = "",
            now: Optional[float] = None) -> bool:
        """Store one memory.  False when empty or a duplicate."""
        text = re.sub(r"\s+", " ", str(text or "")).strip()[:200]
        if not scope or len(text) < 2:
            return False
        now = time.time() if now is None else now
        data = self._load()
        entries = self._prune(data.get(scope, []), now)
        key = _norm_memory(text)
        if any(_norm_memory(e["text"]) == key for e in entries):
            return False
        entries.append({
            "text": text, "at": now,
            "expires_at": now + max(1.0, float(ttl_days)) * 86400,
            "source": str(source or "")[:40],
        })
        data[scope] = entries[-max(1, int(max_items)):]
        _write_json_atomic(self.path, data)
        return True

    def relevant(self, scopes: list, query: str, *, limit: int = 8,
                 now: Optional[float] = None) -> list:
        """Memories for these scopes, best first: keyword overlap with
        the current message, then recency.  Expired entries are
        dropped (and the file rewritten) on read."""
        now = time.time() if now is None else now
        data = self._load()
        changed = False
        pool: list = []
        for scope in scopes:
            raw = data.get(scope, [])
            kept = self._prune(raw, now)
            if len(kept) != len(raw):
                data[scope] = kept
                changed = True
            pool.extend(kept)
        if changed:
            try:
                _write_json_atomic(self.path, data)
            except Exception:
                pass
        q = _norm_memory(query)
        qgrams = {q[i:i + 2] for i in range(len(q) - 1)}

        def score(entry):
            t = _norm_memory(entry["text"])
            grams = {t[i:i + 2] for i in range(len(t) - 1)}
            overlap = len(qgrams & grams)
            age_days = max(0.0, (now - float(entry.get("at") or now))
                           / 86400)
            return overlap * 10 - min(age_days, 30) * 0.1

        pool.sort(key=score, reverse=True)
        seen, out = set(), []
        for entry in pool:
            key = _norm_memory(entry["text"])
            if key in seen:
                continue
            seen.add(key)
            out.append(entry["text"])
            if len(out) >= max(1, int(limit)):
                break
        return out

    def count(self, scope: str) -> int:
        return len(self._prune(self._load().get(scope, []), time.time()))


_MEMORY_COMMAND_RE = re.compile(
    r"^(?:帮我|帮忙)?记住[，,：:\s]*(.{2,200})$", re.S)


def parse_memory_command(content: str, aliases: list) -> Optional[str]:
    """「记住xxx」 (optionally addressed to the bot) -> xxx, else None.
    Questions about memory (「你还记得吗」) do not match."""
    text = re.sub(r"<@[0-9A-Za-z]+>", "", str(content or "")).strip()
    for alias in sorted((str(a) for a in aliases), key=len, reverse=True):
        if alias:
            text = re.sub(r"@?" + re.escape(alias) + r"[，,：:\s]*", "",
                          text, count=1, flags=re.I)
    text = text.strip().rstrip("。！!")
    m = _MEMORY_COMMAND_RE.match(text)
    if not m:
        return None
    fact = m.group(1).strip()
    if fact.endswith(("吗", "么")) or "记得" in fact:
        return None
    return fact or None


# ── self-silence ──────────────────────────────────────────────────────

class SilenceStore:
    """state/silence.json: {chat_id: {until, reason, set_at}}."""

    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / "silence.json"

    def _load(self) -> dict:
        data = _read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    def set(self, chat_id: str, minutes: float, *, reason: str = "",
            now: Optional[float] = None) -> float:
        now = time.time() if now is None else now
        until = now + max(0.0, float(minutes)) * 60
        data = self._load()
        data[str(chat_id)] = {"until": until, "reason": str(reason)[:80],
                              "set_at": now}
        _write_json_atomic(self.path, data)
        return until

    def clear(self, chat_id: str) -> bool:
        data = self._load()
        if str(chat_id) not in data:
            return False
        data.pop(str(chat_id), None)
        _write_json_atomic(self.path, data)
        return True

    def remaining(self, chat_id: str,
                  now: Optional[float] = None) -> float:
        """Seconds of silence left in this chat (0 = not silenced).
        Expired entries are cleaned up on read."""
        now = time.time() if now is None else now
        data = self._load()
        entry = data.get(str(chat_id))
        if not isinstance(entry, dict):
            return 0.0
        left = float(entry.get("until") or 0) - now
        if left <= 0:
            data.pop(str(chat_id), None)
            try:
                _write_json_atomic(self.path, data)
            except Exception:
                pass
            return 0.0
        return left


_SILENCE_COMMAND_RE = re.compile(
    r"(?:闭嘴|禁言自己|自己禁言|安静一会儿|别说话了)"
    r"(?:\s*(\d{1,4})\s*分钟)?")
_UNSILENCE_COMMAND_RE = re.compile(
    r"解除禁言|可以说话了|说话吧|解禁")


def parse_silence_command(content: str) -> Optional[int]:
    """Explicit member command to silence the bot -> minutes (0 =
    config default), else None.  Only fires when the message is
    addressed to the bot; the daemon checks that part."""
    text = str(content or "")
    m = _SILENCE_COMMAND_RE.search(text)
    if not m:
        return None
    return int(m.group(1)) if m.group(1) else 0


def parse_unsilence_command(content: str) -> bool:
    return bool(_UNSILENCE_COMMAND_RE.search(str(content or "")))


# ── web tools ─────────────────────────────────────────────────────────

class FetchError(Exception):
    pass


def _host_is_public(host: str) -> bool:
    """True only when every resolved address is a public IP.
    Blocks loopback / private / link-local / reserved (SSRF)."""
    host = (host or "").strip().strip("[]").lower()
    if not host or host in ("localhost",) or host.endswith(".local"):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved
                or ip.is_unspecified):
            return False
    return True


def validate_public_url(url: str) -> str:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise FetchError("only http/https URLs are allowed")
    if not parsed.hostname:
        raise FetchError("URL has no host")
    if parsed.username or parsed.password:
        raise FetchError("URLs with credentials are not allowed")
    if not _host_is_public(parsed.hostname):
        raise FetchError("host does not resolve to a public address")
    return parsed.geturl()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript|svg|head)\b.*?</\1>", re.S | re.I)


def html_to_text(raw: str) -> str:
    text = _SCRIPT_STYLE_RE.sub(" ", raw or "")
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</tr>|</h[1-6]>",
                  "\n", text, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip()
             for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def decode_bytes(body: bytes, content_type: str = "") -> str:
    """Decode page bytes: Content-Type charset -> HTML meta charset ->
    utf-8 -> gb18030, picking whichever yields fewest replacement
    chars, so Chinese GBK pages don't come back as mojibake."""
    candidates = []
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    if m:
        candidates.append(m.group(1))
    head = body[:4096].decode("ascii", "ignore")
    m = re.search(r"<meta[^>]+charset=[\"']?([\w-]+)", head, re.I)
    if m:
        candidates.append(m.group(1))
    candidates += ["utf-8", "gb18030"]
    best, best_bad = None, None
    seen = set()
    for enc in candidates:
        enc = enc.lower().replace("gb2312", "gb18030").replace("gbk", "gb18030")
        if enc in seen:
            continue
        seen.add(enc)
        try:
            text = body.decode(enc)
            return text
        except (LookupError, UnicodeDecodeError):
            text = body.decode(enc, "replace") if enc != "utf-8" else body.decode("utf-8", "replace")
            bad = text.count("\ufffd")
            if best_bad is None or bad < best_bad:
                best, best_bad = text, bad
    return best or ""


def web_fetch(url: str, *, timeout: float = 15,
              max_bytes: int = 512_000, max_chars: int = 6000,
              opener=None) -> str:
    """Fetch a public URL and return extracted plain text (truncated).
    Redirects are followed manually so every hop is re-validated."""
    current = validate_public_url(url)
    open_fn = opener or urllib.request.build_opener(_NoRedirect()).open
    for _hop in range(4):
        req = urllib.request.Request(current, headers={
            "User-Agent": "Mozilla/5.0 (compatible; qq-bridge/1.0)",
            "Accept": "text/html,text/plain,application/json;q=0.8",
        })
        try:
            resp = open_fn(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get("Location") or ""
                current = validate_public_url(
                    urllib.parse.urljoin(current, location))
                continue
            raise FetchError(f"HTTP {exc.code} 访问 {current} 失败，换个地址或站点重试") from exc
        except Exception as exc:
            raise FetchError(f"抓取 {current} 失败：{exc}（超时/连接问题可换站点重试）") from exc
        with resp:
            status = getattr(resp, "status", 200) or 200
            if status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location") or ""
                current = validate_public_url(
                    urllib.parse.urljoin(current, location))
                continue
            if status != 200:
                raise FetchError(f"HTTP {status} 访问 {current} 失败，换个地址或站点重试")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and not any(t in ctype for t in (
                    "text/", "json", "xml", "javascript")):
                raise FetchError(f"unsupported content type: {ctype}")
            body = resp.read(max(1024, int(max_bytes)) + 1)
        raw = decode_bytes(body, ctype)
        text = html_to_text(raw) if "<" in raw[:2000] else raw.strip()
        if not text:
            raise FetchError(
                f"页面 {current} 没有可提取的正文（可能需要JS渲染或登录），"
                "换一个页面或用web_search找其他来源")
        limit = max(500, int(max_chars))
        if len(text) > limit:
            return text[:limit] + f"\n…（正文过长已截断，共{len(text)}字）"
        return text
    raise FetchError("too many redirects")


logger = logging.getLogger("qq-bridge")

_DDG_RESULT_RE = re.compile(
    r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>'
    r'(?:.*?class="result__snippet"[^>]*>(.*?)</a>)?', re.S)
_BING_RESULT_RE = re.compile(
    r'<h2[^>]*>\s*<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>'
    r'(?:.*?<p[^>]*>(.*?)</p>)?', re.S)
# Baidu: <h3 ...><a href="https://www.baidu.com/link?url=...">title</a>
_BAIDU_RESULT_RE = re.compile(
    r'<h3[^>]*>\s*<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>'
    r'(?:.*?(?:class="[^"]*(?:c-abstract|content-right)[^"]*"[^>]*>'
    r'(.*?)</(?:span|div)>))?', re.S)
# Sogou: <h3 class="vr-title"><a href="/link?url=..."> or direct
_SOGOU_RESULT_RE = re.compile(
    r'<h3[^>]*class="[^"]*vr-title[^"]*"[^>]*>\s*<a[^>]*'
    r'href="([^"]+)"[^>]*>(.*?)</a>'
    r'(?:.*?(?:class="[^"]*(?:str_info|text-layout|space-txt)'
    r'[^"]*"[^>]*>(.*?)</(?:p|div)>))?', re.S)

_SEARCH_PATTERNS = {
    "duckduckgo": _DDG_RESULT_RE, "bing": _BING_RESULT_RE,
    "cnbing": _BING_RESULT_RE, "baidu": _BAIDU_RESULT_RE,
    "sogou": _SOGOU_RESULT_RE,
}


def _clean_snippet(raw: str) -> str:
    return re.sub(r"\s+", " ",
                  html.unescape(_TAG_RE.sub(" ", raw or ""))).strip()


def parse_search_results(raw_html: str, engine: str,
                         limit: int = 5) -> list:
    pattern = _SEARCH_PATTERNS.get(engine, _BING_RESULT_RE)
    out = []
    for m in pattern.finditer(raw_html or ""):
        url = html.unescape(m.group(1))
        if "uddg=" in url:  # DuckDuckGo redirect wrapper
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            url = (qs.get("uddg") or [url])[0]
        if url.startswith("/"):  # sogou relative redirect
            url = "https://www.sogou.com" + url
        title = _clean_snippet(m.group(2))
        snippet = _clean_snippet(m.group(3) or "")[:300]
        if url.startswith("http") and title:
            out.append({"title": title, "url": url,
                        "snippet": snippet, "source": engine})
        if len(out) >= limit:
            break
    return out


def parse_mediawiki_results(raw_json: str, source: str,
                            base_url: str, limit: int = 5) -> list:
    """MediaWiki generator=search + extracts JSON (Moegirl/Wikipedia)."""
    try:
        data = json.loads(raw_json or "{}")
    except Exception:
        return []
    pages = ((data.get("query") or {}).get("pages") or {})
    items = pages.values() if isinstance(pages, dict) else pages
    out = []
    for page in sorted(items, key=lambda x: x.get("index", 99)):
        title = str(page.get("title") or "").strip()
        if not title:
            continue
        url = page.get("fullurl") or (
            base_url + "/wiki/"
            + urllib.parse.quote(title.replace(" ", "_")))
        snippet = re.sub(r"\s+", " ",
                         str(page.get("extract") or "")).strip()[:300]
        out.append({"title": title, "url": url, "snippet": snippet,
                    "source": source})
        if len(out) >= limit:
            break
    return out


_QUERY_STOP = ("是什么", "是谁", "什么是", "怎么样", "怎么", "为什么",
               "角色", "声优", "介绍", "资料", "百科", "意思")


def _query_terms(query: str) -> list:
    q = re.sub(r'["“”\'‘’]', " ", str(query or ""))
    for stop in _QUERY_STOP:
        q = q.replace(stop, " ")
    terms = [t for t in re.split(r"[\s,，、/]+", q) if len(t) >= 2]
    return terms or [str(query or "").strip()]


def _relevance(result: dict, terms: list) -> float:
    title, snippet = result["title"].lower(), result["snippet"].lower()
    score = 0.0
    for term in terms:
        t = term.lower()
        if t in title:
            score += 10 + len(t)
        if t in snippet:
            score += 4 + len(t) * 0.5
        # partial credit: character bigrams (Chinese names split up
        # by search engines still rank above unrelated junk)
        grams = {t[i:i + 2] for i in range(len(t) - 1)}
        if grams:
            score += 3 * len([g for g in grams if g in title]) / len(grams)
            score += 1.5 * len([g for g in grams
                                if g in snippet]) / len(grams)
    if result["source"] in ("moegirl", "wikipedia"):
        score += 2  # encyclopedia hit on a name query is usually it
    return score


def _search_sources(query: str) -> list:
    q = urllib.parse.quote_plus(query)
    wiki = ("action=query&generator=search&gsrsearch={q}&gsrlimit=5"
            "&prop=extracts|info&exintro=1&explaintext=1&exchars=300"
            "&inprop=url&format=json")
    return [
        ("moegirl", "https://zh.moegirl.org.cn/api.php?"
         + wiki.format(q=q), "mediawiki", "https://zh.moegirl.org.cn"),
        ("wikipedia", "https://zh.wikipedia.org/w/api.php?"
         + wiki.format(q=q), "mediawiki", "https://zh.wikipedia.org"),
        ("cnbing", f"https://cn.bing.com/search?q={q}&setlang=zh-CN",
         "html", ""),
        ("baidu", f"https://www.baidu.com/s?wd={q}", "html", ""),
        ("sogou", f"https://www.sogou.com/web?query={q}", "html", ""),
        ("duckduckgo", f"https://html.duckduckgo.com/html/?q={q}",
         "html", ""),
    ]


def web_search(query: str, *, timeout: float = 15, limit: int = 5,
               fetcher=None) -> str:
    """Keyless multi-source search, Chinese sources first.

    Moegirl + Chinese Wikipedia APIs, cn.bing, Baidu, Sogou and
    DuckDuckGo are queried in parallel, merged, deduped and ranked
    by query-term relevance — a single engine's junk for obscure
    Chinese names (the 三咲泉 incident) no longer poisons the reply.
    Every search is logged: query, per-source counts, top titles."""
    query = str(query or "").strip()[:200]
    if not query:
        raise FetchError("empty query")
    raw_fetch = fetcher or (lambda u: _raw_fetch(u, timeout=timeout))
    per_source = max(3, int(limit))

    def fetch_one(spec):
        name, url, kind, base = spec
        try:
            raw = raw_fetch(url)
            results = (parse_mediawiki_results(raw, name, base,
                                               per_source)
                       if kind == "mediawiki"
                       else parse_search_results(raw, name, per_source))
            return name, results, ""
        except Exception as exc:
            return name, [], str(exc)[:120]

    from concurrent.futures import ThreadPoolExecutor
    sources = _search_sources(query)
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        fetched = list(pool.map(fetch_one, sources))

    terms = _query_terms(query)
    merged, seen = [], set()
    counts = {}
    for name, results, err in fetched:
        counts[name] = len(results) if not err else f"err:{err}"
        for r in results:
            key = re.sub(r"[?#].*$", "", r["url"]).rstrip("/").lower()
            title_key = re.sub(r"\s+", "", r["title"].lower())
            if key in seen or title_key in seen:
                continue
            seen.add(key)
            seen.add(title_key)
            r["score"] = _relevance(r, terms)
            merged.append(r)
    merged.sort(key=lambda r: r["score"], reverse=True)
    # Drop zero-relevance junk when anything relevant exists.
    relevant = [r for r in merged if r["score"] > 0]
    results = (relevant or merged)[:max(1, int(limit))]
    logger.info(
        "web_search query=%r sources=%s returned=%d top=%s",
        query, counts, len(results),
        [f"{r['source']}:{r['title'][:40]}" for r in results[:3]])
    if not results:
        raise FetchError(f"search failed (sources={counts})")
    lines = [f"搜索「{query}」的结果："]
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. [{r['source']}] {r['title']}\n   {r['url']}"
                     + (f"\n   {r['snippet']}" if r["snippet"] else ""))
    return "\n".join(lines)[:6000]


def _raw_fetch(url: str, *, timeout: float = 15,
               max_bytes: int = 512_000) -> str:
    current = validate_public_url(url)
    req = urllib.request.Request(current, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/120 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read(max_bytes + 1)
        ctype = resp.headers.get("Content-Type") or ""
    return decode_bytes(body, ctype)


WEB_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "搜索互联网找入口，返回标题/链接/摘要。"
                           "不知道确切网址时先用它找到页面，再用"
                           "web_fetch打开详情。关键词首选用户说话的语言；"
                           "搜不到按来源母语换语言重试：日本漫画/游戏/"
                           "动画/声优用日文原名或罗马字，欧美作品用英文"
                           "原名；角色名搜不到换作品名。别乱换不相干语言。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "搜索关键词，首选用户语言，搜不到换来源母语的原名/罗马字"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "相当于无头浏览器：打开你自己决定的任意"
                           "公开网页并返回正文。查资料时自己拼地址直达，"
                           "如萌娘百科 https://zh.moegirl.org.cn/词条、"
                           "维基 https://zh.wikipedia.org/wiki/词条、"
                           "百度百科 https://baike.baidu.com/item/词条，"
                           "或官网/论坛/搜索引擎结果页。失败就换地址、"
                           "换站点重试，不要一次失败就放弃。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string",
                            "description": "你自己拼的完整http/https地址，中文词条可直接写中文"},
                },
                "required": ["url"],
            },
        },
    },
]


def run_web_tool(name: str, arguments: dict, cfg: dict) -> str:
    """Execute one tool call; errors come back as text for the model
    instead of raising, so generation can degrade gracefully."""
    timeout = float(cfg.get("web_tool_timeout_seconds", 15))
    try:
        if name == "web_fetch":
            return web_fetch(
                str(arguments.get("url") or ""), timeout=timeout,
                max_bytes=int(cfg.get("web_fetch_max_bytes", 512_000)),
                max_chars=int(cfg.get("web_fetch_max_chars", 6000)))
        if name == "web_search":
            return web_search(
                str(arguments.get("query") or ""), timeout=timeout,
                limit=int(cfg.get("web_search_max_results", 5)))
        return f"未知工具：{name}"
    except Exception as exc:
        return f"工具调用失败：{exc}"


# ── moderation ────────────────────────────────────────────────────────

# Deliberately conservative: severe directed abuse, threats, and
# obvious spam/scam patterns only.  Ordinary profanity between
# friends （草、卧槽、牛逼） must never trigger a recall.
BUILTIN_SENSITIVE_WORDS = [
    "操你妈", "草你妈", "艹你妈", "你妈死了", "死全家", "全家死光",
    "贱人", "婊子", "贱货", "去死吧你", "杀了你", "弄死你",
    "砍死你", "打死你", "人肉你", "开盒你", "曝光你地址",
    "傻逼玩意", "脑残玩意", "废物东西",
]
_SPAM_PATTERNS = [
    re.compile(r"加\s*(?:微信|vx|VX|qq|QQ)\s*[:：]?\s*[A-Za-z0-9_-]{5,}.*"
               r"(?:赚钱|兼职|刷单|返利|红包|免费领)"),
    re.compile(r"(?:刷单|兼职日结|日赚|月入过万).{0,20}"
               r"(?:加|联系|私聊)"),
    re.compile(r"(?:博彩|赌场|网赌|棋牌).{0,10}"
               r"(?:注册|充值|返水|链接|网址)"),
]


def _squash(text: str) -> str:
    """Remove spacing/punctuation games used to dodge word filters."""
    return re.sub(r"[\s\W_]+", "", str(text or ""), flags=re.UNICODE)


class ModerationDetector:
    """Word-list layer + optional TinyBERT-style classifier.

    ``model_id`` is any HuggingFace sequence-classification model
    (e.g. a TinyBERT Chinese text classifier); it is loaded lazily
    through transformers when available (decision venv) and any
    failure silently disables that layer — the word list and the
    daemon's Laya layer still run.  ``positive_labels`` are the
    label substrings counted as a violation (default covers the
    usual 违规/sensitive/toxic naming)."""

    def __init__(self, extra_words: Optional[list] = None,
                 model_id: str = "", threshold: float = 0.85,
                 positive_labels: Optional[list] = None) -> None:
        self.words = list(BUILTIN_SENSITIVE_WORDS) + [
            str(w) for w in (extra_words or []) if str(w).strip()]
        self.model_id = str(model_id or "").strip()
        self.threshold = float(threshold)
        self.positive_labels = [str(x).lower() for x in (
            positive_labels or
            ["违规", "敏感", "sensitive", "toxic", "abuse", "hate",
             "label_1"])]
        self._pipeline = None
        self._pipeline_failed = False

    def check_words(self, text: str) -> Optional[dict]:
        squashed = _squash(text)
        for word in self.words:
            if _squash(word) and _squash(word) in squashed:
                return {"hit": True, "source": "wordlist",
                        "score": 1.0, "detail": word}
        for pattern in _SPAM_PATTERNS:
            if pattern.search(str(text or "")):
                return {"hit": True, "source": "spam_pattern",
                        "score": 1.0, "detail": pattern.pattern[:40]}
        return None

    def _load_pipeline(self):
        if self._pipeline is not None or self._pipeline_failed:
            return self._pipeline
        try:
            from transformers import pipeline  # decision venv only
            self._pipeline = pipeline(
                "text-classification", model=self.model_id,
                tokenizer=self.model_id)
        except Exception:
            self._pipeline_failed = True
            self._pipeline = None
        return self._pipeline

    def check_model(self, text: str) -> Optional[dict]:
        if not self.model_id:
            return None
        pipe = self._load_pipeline()
        if pipe is None:
            return None
        try:
            out = pipe(str(text or "")[:512])
            if isinstance(out, list) and out:
                out = out[0]
            label = str(out.get("label") or "").lower()
            score = float(out.get("score") or 0.0)
        except Exception:
            self._pipeline_failed = True
            return None
        if score >= self.threshold and any(
                p in label for p in self.positive_labels):
            return {"hit": True, "source": "tinybert",
                    "score": round(score, 4), "detail": label}
        return {"hit": False, "source": "tinybert",
                "score": round(score, 4), "detail": label}

    def check(self, text: str) -> Optional[dict]:
        """First hitting layer wins; None = clean so far (the daemon
        may still run the Laya layer)."""
        hit = self.check_words(text)
        if hit:
            return hit
        result = self.check_model(text)
        if result and result.get("hit"):
            return result
        return None
