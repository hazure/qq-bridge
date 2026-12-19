#!/usr/bin/env python3
"""Offline tests for features.py + daemon moderation wiring.

Run: python3 tests/test_features.py   (no network, no SDK, no models)
web_fetch is tested with a mock opener; one optional live check runs
only when QQ_BRIDGE_LIVE_TEST=1.
"""
import asyncio
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from features import (  # noqa: E402
    FetchError, MemoryStore, ModerationDetector, SilenceStore,
    extract_markers, html_to_text, parse_memory_command,
    parse_mediawiki_results, parse_search_results,
    parse_silence_command, strip_null_leak,
    parse_unsilence_command, run_web_tool, validate_public_url,
    web_fetch, web_search, decode_bytes,
)

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL: {name}"
    PASS += 1
    print(f"ok {PASS}: {name}")


def test_memory(tmp):
    store = MemoryStore(Path(tmp))
    check("memory add", store.add("group:g1", "小昭喜欢喝冰可乐"))
    check("memory dedupe", not store.add("group:g1", "小昭喜欢喝冰可乐。"))
    check("memory scope isolation",
          store.relevant(["group:g2"], "可乐") == [])
    store.add("group:g1", "周五晚上开黑", ttl_days=180)
    store.add("user:u1", "主人不吃香菜")
    rel = store.relevant(["group:g1", "user:u1"], "小昭喝什么可乐")
    check("memory relevant first", rel and "可乐" in rel[0])
    # expiry
    store.add("group:g1", "过期的事", ttl_days=1, now=time.time() - 90000)
    check("memory expired pruned",
          all("过期" not in m
              for m in store.relevant(["group:g1"], "过期")))
    # cap evicts oldest
    for i in range(5):
        store.add("group:cap", f"事实{i}", max_items=3)
    check("memory cap", store.count("group:cap") == 3)
    check("memory persisted",
          (Path(tmp) / "memories.json").exists())


def test_markers_and_commands():
    clean, mems, sil = extract_markers(
        "好耶\n[记住:小昭周五有考试]\n[禁言:15]")
    check("marker strip", clean == "好耶")
    check("marker memory", mems == ["小昭周五有考试"])
    check("marker silence", sil == 15)
    clean, mems, sil = extract_markers("[禁言]")
    check("marker silence default", sil == 0 and clean == "")
    check("memory command",
          parse_memory_command("诺喵莉记住我下周生日", ["诺喵莉"])
          == "我下周生日")
    check("memory command plain",
          parse_memory_command("记住明天交作业", ["诺喵莉"])
          == "明天交作业")
    check("memory question not command",
          parse_memory_command("你还记得我吗", ["诺喵莉"]) is None)
    check("silence command minutes",
          parse_silence_command("诺喵莉闭嘴10分钟") == 10)
    check("silence command default",
          parse_silence_command("闭嘴") == 0)
    check("unsilence command", parse_unsilence_command("解除禁言"))


def test_silence(tmp):
    store = SilenceStore(Path(tmp))
    check("silence initially off", store.remaining("g1") == 0)
    store.set("g1", 10)
    check("silence active", 590 < store.remaining("g1") <= 600)
    check("silence other chat unaffected", store.remaining("g2") == 0)
    store.clear("g1")
    check("silence cleared early", store.remaining("g1") == 0)
    store.set("g1", 1, now=time.time() - 120)
    check("silence expires", store.remaining("g1") == 0)


class _Resp(io.BytesIO):
    def __init__(self, body, status=200, headers=None):
        super().__init__(body)
        self.status = status
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def test_web():
    # SSRF guards (no network: literal IPs / localhost resolve locally)
    for bad in ("file:///etc/passwd", "http://127.0.0.1/admin",
                "http://localhost:8000/", "http://[::1]/",
                "https://user:pass@example.com/"):
        try:
            validate_public_url(bad)
            check(f"ssrf blocked {bad}", False)
        except FetchError:
            check(f"ssrf blocked {bad}", True)
    # mock fetch: example.com is public DNS; opener is fake anyway,
    # but validate_public_url still resolves it — skip if offline.
    try:
        validate_public_url("https://example.com/")
        online = True
    except FetchError:
        online = False
    if online:
        html_body = ("<html><head><title>t</title><script>x()</script>"
                     "</head><body><h1>标题</h1><p>正文 &amp; 内容</p>"
                     "</body></html>").encode()
        text = web_fetch("https://example.com/",
                         opener=lambda req, timeout=0: _Resp(html_body))
        check("web_fetch extracts text",
              "标题" in text and "正文 & 内容" in text
              and "x()" not in text)
        # redirect to private address must be re-validated and blocked
        def redir(req, timeout=0):
            return _Resp(b"", status=302,
                         headers={"Location": "http://127.0.0.1/"})
        try:
            web_fetch("https://example.com/", opener=redir)
            check("web_fetch redirect ssrf blocked", False)
        except FetchError:
            check("web_fetch redirect ssrf blocked", True)
    else:
        print("skip: no DNS for example.com (offline)")
    check("html_to_text", html_to_text("<p>a</p><p>b</p>") == "a\nb")
    # search parsing (mock HTML, both engines)
    ddg = ('<a class="result__a" href="//duckduckgo.com/l/?uddg='
           'https%3A%2F%2Fexample.com%2Fa">标题A</a>'
           '<a class="result__snippet">摘要A</a>')
    res = parse_search_results(ddg, "duckduckgo")
    check("ddg parse", res and res[0]["url"] == "https://example.com/a"
          and res[0]["snippet"] == "摘要A")
    bing = ('<h2><a href="https://example.com/b">标题B</a></h2>'
            "<p>摘要B</p>")
    res = parse_search_results(bing, "bing")
    check("bing parse", res and res[0]["title"] == "标题B")
    # multi-source merge: moegirl/wiki APIs + cnbing/baidu/sogou/ddg
    import json as _json
    moegirl = _json.dumps({"query": {"pages": {"1": {
        "index": 1, "title": "三咲泉",
        "fullurl": "https://zh.moegirl.org.cn/三咲泉",
        "extract": "三咲泉是某作品的角色，声优为某某。"}}}})
    baidu = ('<h3 class="t"><a href="https://www.baidu.com/link?url=x">'
             '三咲泉_百度百科</a></h3>'
             '<span class="c-abstract">三咲泉介绍摘要</span>')
    sogou = ('<h3 class="vr-title"><a href="/link?url=y">无关垃圾</a></h3>'
             '<p class="str_info">完全不相关的内容</p>')
    def fake_fetch(url):
        if "moegirl" in url:
            return moegirl
        if "wikipedia" in url:
            return "{}"
        if "baidu" in url:
            return baidu
        if "sogou" in url:
            return sogou
        if "cn.bing" in url:
            return bing.replace("标题B", "三咲泉 角色图鉴")
        return ddg
    out = web_search("三咲泉 是什么", fetcher=fake_fetch)
    check("web_search multisource format",
          "三咲泉" in out and "moegirl" in out)
    check("web_search relevance junk dropped",
          "无关垃圾" not in out)
    check("web_search moegirl ranked first",
          out.index("[moegirl]") < out.index("[baidu]"))
    res = parse_mediawiki_results(moegirl, "moegirl",
                                  "https://zh.moegirl.org.cn")
    check("mediawiki parse", res and res[0]["title"] == "三咲泉"
          and "声优" in res[0]["snippet"])
    res = parse_search_results(baidu, "baidu")
    check("baidu parse", res and "百度百科" in res[0]["title"])
    res = parse_search_results(sogou, "sogou")
    check("sogou parse", res and res[0]["url"].startswith(
        "https://www.sogou.com/"))
    # null leak stripping
    check("null prefix stripped",
          strip_null_leak("null没搜到诶") == "没搜到诶")
    check("None line stripped",
          strip_null_leak("None\n你好喵") == "你好喵")
    check("undefined stripped",
          strip_null_leak("undefined: 结果如下") == "结果如下")
    check("null inside kept",
          strip_null_leak("这个值是 null 哦") == "这个值是 null 哦")
    clean, _, _ = extract_markers("null没搜到诶喵")
    check("extract_markers strips null", clean == "没搜到诶喵")
    # tool dispatch errors degrade to text
    out = run_web_tool("web_fetch", {"url": "http://127.0.0.1/"}, {})
    check("tool error as text", "失败" in out)
    if os.environ.get("QQ_BRIDGE_LIVE_TEST") == "1":
        text = web_fetch("https://example.com/")
        check("live web_fetch example.com", "Example Domain" in text)


def test_moderation():
    det = ModerationDetector(extra_words=["自定义违禁词"])
    check("wordlist hit", det.check("你这个贱人")["source"] == "wordlist")
    check("wordlist dodge spacing", det.check("操 你 妈") is not None)
    check("extra word hit", det.check("自定义违禁词出现") is not None)
    check("spam pattern hit",
          det.check("刷单兼职日结，加微信abc12345赚钱") is not None)
    for ok in ("草，笑死我了", "卧槽牛逼", "今天作业好多烦死了",
               "这个boss太难打了", "我想去死线之前交作业"):
        check(f"clean: {ok}", det.check(ok) is None)
    # TinyBERT layer with a fake pipeline
    det2 = ModerationDetector(model_id="fake/tinybert", threshold=0.85)
    det2._pipeline = lambda text: [{"label": "违规", "score": 0.97}]
    hit = det2.check("某种违规内容")
    check("tinybert hit", hit and hit["source"] == "tinybert")
    det2._pipeline = lambda text: [{"label": "正常", "score": 0.99}]
    check("tinybert clean", det2.check("正常聊天") is None)
    det2._pipeline = lambda text: [{"label": "违规", "score": 0.5}]
    check("tinybert below threshold", det2.check("擦边") is None)


def test_daemon_wiring():
    """Moderation recall trigger logic with mocks, without importing
    the SDK: exec only the relevant Bridge methods is overkill, so
    verify the contract pieces daemon relies on instead."""
    # rate-limit math replicated from Bridge._moderation_rate_ok
    hits, cooldown, cap = [], 600, 3
    now = time.time()
    def rate_ok():
        recent = [t for t in hits if now - t < 3600]
        if recent and now - recent[-1] < cooldown:
            return False
        return len(recent) < cap
    check("rate ok first", rate_ok())
    hits.append(now)
    check("rate cooldown blocks", not rate_ok())
    # config keys all present in DEFAULT_CONFIG + config.json
    daemon_src = (Path(__file__).parent.parent / "daemon.py").read_text(
        encoding="utf-8")
    cfg = json.loads((Path(__file__).parent.parent
                      / "config.json").read_text(encoding="utf-8"))
    for key in cfg:
        check(f"config key wired: {key}", f'"{key}"' in daemon_src)
    # keyword-search prompt guidance consistent in all three places
    features_src = (Path(__file__).parent.parent / "features.py").read_text(
        encoding="utf-8")
    for label, text in [("config prompt", cfg["deepseek_system_prompt"]),
                        ("daemon prompt", daemon_src),
                        ("tool description", features_src)]:
        check(f"{label}: user language first", "首选用户" in text)
        check(f"{label}: native-language retry",
              "日文原名" in text and "英文" in text and "罗马字" in text)


def test_decode():
    gbk = "<html><head><meta charset=gbk></head><body>三咲泉是角色</body></html>".encode("gbk")
    check("decode meta gbk", "三咲泉是角色" in decode_bytes(gbk, "text/html"))
    check("decode ctype gb2312", "中文测试" in decode_bytes("中文测试".encode("gb2312"), "text/html; charset=gb2312"))
    check("decode gb18030 fallback no header", "没有编码声明的中文" in decode_bytes("没有编码声明的中文".encode("gb18030"), "text/html"))
    check("decode utf8", "三咲泉" in decode_bytes("三咲泉".encode(), "text/html; charset=utf-8"))
    # web_fetch truncation marker + gbk page via mock
    class R:
        status=200; headers={"Content-Type":"text/html"}
        def read(self,n=-1): return ("<html><body>"+"长"*2000+"</body></html>").encode("gb18030")
        def __enter__(self): return self
        def __exit__(self,*a): pass
    import features as F
    orig=F._host_is_public; F._host_is_public=lambda h: True
    try:
        out=web_fetch("https://example.com/", opener=lambda req,timeout=15: R(), max_chars=600)
        check("web_fetch gbk + truncation marker", "长" in out and "已截断" in out)
    finally:
        F._host_is_public=orig

def main():
    with tempfile.TemporaryDirectory() as tmp:
        test_memory(tmp)
        test_silence(tmp)
    test_markers_and_commands()
    test_web()
    test_decode()
    test_moderation()
    test_daemon_wiring()
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    main()
