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
    FEEDBACK_TOOLS, FeedbackStore, FetchError, MEMORY_TOOLS,
    MemoryStore, ModerationDetector, make_feedback_api_handler,
    run_feedback_tool,
    SilenceStore, TIMEZONE_TOOLS, TimezoneStore, WEB_TOOLS,
    find_identity_profile, format_identity_card, format_timestamp,
    observe_identity, openid_short, parse_timezone,
    set_identity_call_name,
    extract_markers, html_to_text, parse_memory_command,
    parse_mediawiki_results, parse_search_results,
    parse_silence_command, strip_null_leak,
    parse_unsilence_command, run_memory_tool, run_tool, run_web_tool,
    validate_public_url,
    web_fetch, web_search, decode_bytes,
    SilenceStreak, annotate_context, assess_social,
    already_answered, classify_question_target, decide_prob,
    effective_threshold, scenario_threshold,
    alias_summon, bot_alias_context_line, extract_bot_nicknames,
    merge_bot_aliases, split_aliases,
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
    # near-duplicate refresh, not a second copy
    check("memory near-dup", not store.add(
        "group:g1", "小昭喜欢喝冰可乐真的"))
    check("memory near-dup single copy",
          sum("冰可乐" in m for m in
              store.relevant(["group:g1"], "可乐", limit=10)) == 1)
    # recent memories guaranteed slots even without keyword overlap
    for i in range(10):
        store.add("group:many", f"旧事实{i}号内容", now=time.time() - 86400 * (20 - i))
    store.add("group:many", "小昭昨天说要去漫展")
    rel = store.relevant(["group:many"], "完全不相关的话题xyz",
                         limit=4, recent=2)
    check("memory recent guaranteed",
          any("漫展" in m for m in rel) and len(rel) == 4)


def test_memory_tools(tmp):
    store = MemoryStore(Path(tmp) / "tools")
    scopes = {"group": "group:g1", "user": "user:u1"}
    cfg = {"memory_max_items": 200, "memory_ttl_days": 180}
    # tool schemas: same level as web tools, params as specified
    names = [t["function"]["name"] for t in MEMORY_TOOLS]
    check("memory tools names", names == ["memory_save",
                                          "memory_recall",
                                          "memory_update",
                                          "memory_forget"])
    save_schema = MEMORY_TOOLS[0]["function"]["parameters"]
    check("memory_save params",
          save_schema["required"] == ["content"]
          and set(save_schema["properties"])
          == {"content", "scope", "tags", "reason"}
          and save_schema["properties"]["scope"]["enum"]
          == ["group", "user"])
    recall_schema = MEMORY_TOOLS[1]["function"]["parameters"]
    check("memory_recall params",
          recall_schema["required"] == ["query"]
          and set(recall_schema["properties"])
          == {"query", "tag", "limit"})
    check("memory_update params",
          MEMORY_TOOLS[2]["function"]["parameters"]["required"]
          == ["match", "content"])
    check("memory_forget params",
          MEMORY_TOOLS[3]["function"]["parameters"]["required"]
          == ["match"])
    # save -> explicit confirmation; duplicate -> explicit no-op
    out = run_memory_tool(
        "memory_save",
        {"content": "小昭不喝冰的，胃不好", "scope": "group",
         "reason": "喜好"}, cfg, store, scopes)
    check("memory_save confirms", out.startswith("已记住（群记忆）")
          and "小昭不喝冰的" in out)
    out = run_memory_tool(
        "memory_save", {"content": "小昭不喝冰的，胃不好"},
        cfg, store, scopes)
    check("memory_save duplicate", "已经记过了" in out)
    out = run_memory_tool(
        "memory_save", {"content": "主人下周生日", "scope": "user"},
        cfg, store, scopes)
    check("memory_save user scope", "个人记忆" in out)
    # bad params degrade to explicit text, nothing stored
    out = run_memory_tool("memory_save", {"content": "x"},
                          cfg, store, scopes)
    check("memory_save too short", out.startswith("没存"))
    out = run_memory_tool(
        "memory_save", {"content": "某件事", "scope": "everywhere"},
        cfg, store, scopes)
    check("memory_save bad scope", out.startswith("没存"))
    # recall: hits with count, scoped across group+user
    out = run_memory_tool("memory_recall", {"query": "小昭 冰"},
                          cfg, store, scopes)
    check("memory_recall hit", out.startswith("查到1条记忆")
          and "胃不好" in out)
    out = run_memory_tool("memory_recall", {"query": "生日"},
                          cfg, store, scopes)
    check("memory_recall user scope", "下周生日" in out)
    # no match is honest, suggests re-query, no padding
    out = run_memory_tool("memory_recall", {"query": "完全没记过的事xyz"},
                          cfg, store, scopes)
    check("memory_recall miss", out.startswith("没查到")
          and "换个关键词" in out)
    # limit clamps; empty query returns newest
    for i in range(5):
        run_memory_tool("memory_save",
                        {"content": f"群友聚餐第{i}次定在周六"},
                        cfg, store, scopes)
    out = run_memory_tool(
        "memory_recall", {"query": "聚餐", "limit": 2},
        cfg, store, scopes)
    check("memory_recall limit", out.startswith("查到2条记忆"))
    out = run_memory_tool("memory_recall", {"query": ""},
                          cfg, store, scopes)
    check("memory_recall empty query recent", "查到" in out)
    # search() itself: only real overlap, no recent padding
    check("memory search no padding",
          store.search(["group:g1"], "不存在的词qqq") == [])
    # unified dispatch routes memory + web, unknown degrades
    out = run_tool("memory_recall", {"query": "小昭"}, cfg,
                   store, scopes)
    check("run_tool memory dispatch", "小昭" in out)
    out = run_tool("memory_save", {"content": "某件事"}, cfg)
    check("run_tool memory disabled text", "未启用" in out)
    check("run_tool unknown", "未知工具" in run_tool("nope", {}, cfg))
    # tool descriptions teach autonomous save/recall + reading results
    desc = json.dumps(MEMORY_TOOLS, ensure_ascii=False)
    for phrase in ("自主调用", "知道要记什么", "知道自己忘了什么",
                   "带人名", "没查到", "别提工具", "打标签",
                   "先recall再答", "不要再新存一条矛盾的", "别乱删"):
        check(f"memory tool desc: {phrase}", phrase in desc)
    # tags: model tags kept, auto category tags merged, tag filter
    out = run_memory_tool(
        "memory_save",
        {"content": "小明周五晚上开黑", "tags": ["小明"]},
        cfg, store, scopes)
    hits = store.search(["group:g1"], "开黑")
    check("tags model+auto merged",
          hits and "小明" in hits[0]["tags"]
          and "约定" in hits[0]["tags"])
    out = run_memory_tool(
        "memory_recall", {"query": "", "tag": "约定"},
        cfg, store, scopes)
    check("recall tag filter", "开黑" in out and "胃不好" not in out)
    check("recall returns id+tags", "[" in out and "标签:" in out)
    # confidence by provenance; duplicate consolidation boosts it
    data = json.loads((Path(tmp) / "tools" / "memories.json")
                      .read_text(encoding="utf-8"))
    entry = next(e for e in data["group:g1"]
                 if "不喝冰" in e["text"])
    check("confidence tool save", entry["confidence"] >= 0.85)
    check("entry has source/time",
          entry["source"].startswith("tool") and entry["at"] > 0)
    store2 = MemoryStore(Path(tmp) / "conf")
    store2.add("group:g", "阿强喜欢吃辣", source="model")
    store2.add("group:g", "阿强喜欢吃辣", source="command")
    e2 = json.loads((Path(tmp) / "conf" / "memories.json")
                    .read_text(encoding="utf-8"))["group:g"][0]
    check("consolidation boosts confidence", e2["confidence"] == 1.0)
    # activity: recall/injection touch uses+last_used, renews TTL
    before = hits[0]["uses"]
    store.search(["group:g1"], "开黑")
    after = store.search(["group:g1"], "开黑")[0]
    check("activity uses increments", after["uses"] > before)
    # update by keyword: old superseded+kept, recall annotates 已更新
    out = run_memory_tool(
        "memory_update",
        {"match": "小昭 冰", "content": "小昭现在能喝冰的了，胃好了"},
        cfg, store, scopes)
    check("memory_update confirms", out.startswith("已修改记忆")
          and "胃好了" in out)
    out = run_memory_tool("memory_recall", {"query": "小昭 冰"},
                          cfg, store, scopes)
    check("recall annotates updated",
          "胃好了" in out and "已更新" in out and "胃不好" in out)
    data = json.loads((Path(tmp) / "tools" / "memories.json")
                      .read_text(encoding="utf-8"))
    old = next(e for e in data["group:g1"] if "胃不好" in e["text"])
    check("superseded kept as history", old["status"] == "superseded")
    check("superseded not injected",
          all("胃不好" not in m for m in
              store.relevant(["group:g1"], "小昭喝冰的", recent=0)))
    # update by id + miss is explicit
    new_id = store.search(["group:g1"], "胃好了")[0]["id"]
    out = run_memory_tool(
        "memory_update",
        {"match": new_id, "content": "小昭胃好了，能喝冰可乐"},
        cfg, store, scopes)
    check("memory_update by id", out.startswith("已修改记忆"))
    out = run_memory_tool(
        "memory_update",
        {"match": "不存在的东西qqq", "content": "随便什么内容"},
        cfg, store, scopes)
    check("memory_update miss explicit", out.startswith("没改"))
    # forget: soft delete, gone from recall, kept in file
    out = run_memory_tool("memory_forget", {"match": "主人 生日"},
                          cfg, store, scopes)
    check("memory_forget confirms", out.startswith("已忘掉"))
    out = run_memory_tool("memory_recall", {"query": "生日"},
                          cfg, store, scopes)
    check("forgotten not recalled", out.startswith("没查到"))
    data = json.loads((Path(tmp) / "tools" / "memories.json")
                      .read_text(encoding="utf-8"))
    gone = next(e for e in data["user:u1"] if "生日" in e["text"])
    check("forget is soft delete", gone["status"] == "deleted")
    # stats: recall hit-rate + update/forget counters queryable
    stats = json.loads((Path(tmp) / "tools" / "memory_stats.json")
                       .read_text(encoding="utf-8"))
    check("stats recall counters",
          stats["recall_hits"] >= 1 and stats["recall_misses"] >= 1)
    check("stats update/forget counters",
          stats["updates"] == 2 and stats["forgets"] == 1)
    check("stats saves counter", stats["saves"] >= 1)



def test_identity(tmp):
    cfg = {"memory_max_items": 200, "memory_ttl_days": 180,
           "memory_bind_openid": True}
    store = MemoryStore(Path(tmp) / "identity")
    scopes = {"group": "group:g1", "user": "user:AAA111xyz",
              "speaker_openid": "AAA111xyz", "speaker_label": "小昭",
              "union_openid": "UNION999"}
    # save binds speaker openid automatically + oid tag
    out = run_memory_tool(
        "memory_save",
        {"content": "小昭不喝冰的，胃不好", "tags": ["小昭", "喜好"]},
        cfg, store, scopes)
    check("save binds openid in reply",
          "已绑定小昭" in out and "oid-AAA111" in out)
    data = json.loads((Path(tmp) / "identity" / "memories.json")
                      .read_text(encoding="utf-8"))
    entry = data["group:g1"][0]
    check("entry openid bound",
          entry["openid"] == "AAA111xyz"
          and entry["openid_short"] == "oid-AAA111"
          and entry["union_openid"] == "UNION999"
          and entry["nickname"] == "小昭")
    check("entry oid tag", "oid-AAA111" in entry["tags"])
    # recall annotates who by openid
    out = run_memory_tool("memory_recall", {"query": "小昭 冰"},
                          cfg, store, scopes)
    check("recall openid annotation",
          "认人:小昭 oid-AAA111" in out)
    # same nickname, different person: no cross-person consolidation
    scopes2 = dict(scopes, user="user:BBB222xyz",
                   speaker_openid="BBB222xyz", union_openid="")
    out = run_memory_tool(
        "memory_save", {"content": "小昭不喝冰的，胃不好"},
        cfg, store, scopes2)
    check("same text other person not deduped",
          out.startswith("已记住"))
    hits = store.search(["group:g1"], "小昭 冰")
    check("both persons kept separate",
          len(hits) == 2
          and {h["openid"] for h in hits}
          == {"AAA111xyz", "BBB222xyz"})
    # update keeps the original person's binding
    out = run_memory_tool(
        "memory_update",
        {"match": hits[0]["id"], "content": "小昭胃好了能喝冰的"},
        cfg, store, scopes2)
    check("update confirms", out.startswith("已修改记忆"))
    data = json.loads((Path(tmp) / "identity" / "memories.json")
                      .read_text(encoding="utf-8"))
    new = next(e for e in data["group:g1"]
               if e["status"] == "active" and "胃好了" in e["text"])
    check("update keeps binding",
          new["openid"] == hits[0]["openid"]
          and f"oid-{hits[0]['openid'][:6]}" in new["tags"])
    # bind switch off: no openid stored
    store_off = MemoryStore(Path(tmp) / "identity-off")
    run_memory_tool("memory_save", {"content": "某人不吃香菜"},
                    dict(cfg, memory_bind_openid=False),
                    store_off, scopes)
    data = json.loads((Path(tmp) / "identity-off" / "memories.json")
                      .read_text(encoding="utf-8"))
    check("bind switch off", not data["group:g1"][0].get("openid"))
    # count_for_openids via scene id, union id, user scope
    check("count by openid",
          store.count_for_openids(["group:g1"], ["AAA111xyz"]) >= 1)
    check("count by union id",
          store.count_for_openids(["group:g1"], ["UNION999"]) >= 1)
    check("count unknown zero",
          store.count_for_openids(["group:g1"], ["ZZZ"]) == 0)
    check("openid_short", openid_short("ABCDEF123") == "oid-ABCDEF"
          and openid_short("") == "")

    # long-term observation: nickname history / counts / change
    registry = {"g:g1:AAA111xyz": "小昭"}  # legacy flat labels kept
    t0 = 1700000000.0
    profile, changed = observe_identity(
        registry, openid="AAA111xyz", nickname="小昭",
        group_openid="g1", union_openid="UNION999", scene="group",
        now=t0)
    check("profile created", profile["messages"] == 1
          and changed is None and profile["nickname"] == "小昭"
          and registry["g:g1:AAA111xyz"] == "小昭")
    profile, changed = observe_identity(
        registry, openid="AAA111xyz", nickname="小昭",
        group_openid="g1", scene="group", now=t0 + 3600)
    check("profile counts messages", profile["messages"] == 2
          and changed is None)
    profile, changed = observe_identity(
        registry, openid="AAA111xyz", nickname="昭昭",
        group_openid="g1", scene="group", now=t0 + 86400)
    check("nickname change detected", changed == "小昭"
          and profile["nickname"] == "昭昭"
          and profile["call_name"] == "昭昭")
    check("nickname history kept",
          [h["name"] for h in profile["nickname_history"]]
          == ["小昭", "昭昭"])
    # placeholder never overwrites a real nickname
    profile, changed = observe_identity(
        registry, openid="AAA111xyz", nickname="群成员(AAA111)",
        group_openid="g1", scene="group", now=t0 + 90000)
    check("placeholder does not overwrite",
          profile["nickname"] == "昭昭" and changed is None)
    # same person via union id in c2c merges into one profile
    profile2, _ = observe_identity(
        registry, openid="C2C555", nickname="昭昭",
        union_openid="UNION999", scene="c2c", now=t0 + 100000)
    check("union id merges profile", profile2 is profile
          and "C2C555" in profile["openids"])
    check("find by any id",
          find_identity_profile(registry, ["C2C555"]) is profile)
    # call name survives nickname changes
    check("set call name",
          set_identity_call_name(registry, ["AAA111xyz"], "昭哥"))
    profile, changed = observe_identity(
        registry, openid="AAA111xyz", nickname="阿昭",
        group_openid="g1", scene="group", now=t0 + 200000)
    check("custom call name kept", profile["call_name"] == "昭哥"
          and changed == "昭昭")
    # history cap
    for i in range(12):
        observe_identity(registry, openid="AAA111xyz",
                         nickname=f"名字{i}", group_openid="g1",
                         scene="group", max_history=8,
                         now=t0 + 300000 + i)
    check("nickname history capped",
          len(profile["nickname_history"]) == 8)
    # identity card contents
    card = format_identity_card(
        profile, memory_count=3, nickname_changed_from="昭昭")
    for phrase in ("身份卡", "oid-AAA111", "认人以openid为准",
                   "不要只凭昵称", "历史昵称", "相关的记忆3条",
                   "改了昵称", "memory_update", "每轮都可以"):
        check(f"identity card: {phrase}", phrase in card)
    check("identity card empty profile",
          format_identity_card(None) == "")
    fresh, _ = observe_identity(
        {}, openid="NEW111", nickname="新人", scene="group", now=t0)
    check("identity card new person cautious",
          "长期观察" in format_identity_card(fresh))


def test_markers_and_commands():
    clean, mems, sil = extract_markers(
        "好耶\n[记住:小昭周五有考试]\n[禁言:15]")
    check("marker strip", clean == "好耶")
    check("marker memory", mems == ["小昭周五有考试"])
    check("marker silence", sil == 15)
    clean, mems, sil = extract_markers("[禁言]")
    check("marker silence default", sil == 0 and clean == "")
    # marker variants must not leak: fullwidth brackets, missing
    # closing bracket, marker inside supplement part
    clean, mems, sil = extract_markers("嗯嗯【补充】对了【记住:小昭怕辣】")
    check("marker fullwidth in supplement",
          mems == ["小昭怕辣"] and "记住" not in clean)
    clean, mems, sil = extract_markers("好\n[记住:小昭周六加班")
    check("marker unclosed", mems == ["小昭周六加班"] and clean == "好")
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
    # autonomous-memory guidance in config + daemon suffix; daemon
    # must append it even when an old live config has [记住 already
    for label, text in [("config prompt", cfg["deepseek_system_prompt"]),
                        ("daemon prompt", daemon_src)]:
        check(f"{label}: autonomous memory", "主动记" in text)
        check(f"{label}: memory with names", "带人名" in text)
        check(f"{label}: not everything", "不要什么都记" in text)
        check(f"{label}: natural recall", "查数据库" in text)
    check("daemon suffix gates on 主动记",
          '"主动记" not in system' in daemon_src)
    check("memory_inject_recent wired",
          cfg.get("memory_inject_recent") == 3
          and "memory_inject_recent" in daemon_src)
    # memory tools: config switch default on, daemon offers them
    # alongside web tools and dispatches through run_tool
    check("memory_tools_enabled default on",
          cfg.get("memory_tools_enabled") is True
          and '"memory_tools_enabled": True' in daemon_src
          and daemon_src.count("memory_tools_enabled") >= 3)
    check("daemon offers MEMORY_TOOLS",
          "MEMORY_TOOLS" in daemon_src and "run_tool" in daemon_src)
    # memory-tool guidance consistent in all three places
    for label, text in [("config prompt", cfg["deepseek_system_prompt"]),
                        ("daemon prompt", daemon_src),
                        ("tool description", features_src)]:
        check(f"{label}: memory_save taught", "memory_save" in text)
        check(f"{label}: memory_recall taught",
              "memory_recall" in text)
        check(f"{label}: autonomous save", "知道要记什么" in text)
        check(f"{label}: autonomous recall",
              "知道自己忘了什么" in text)
        check(f"{label}: memory_update taught",
              "memory_update" in text)
        check(f"{label}: memory_forget taught",
              "memory_forget" in text)
        check(f"{label}: tags taught", "打标签" in text)
        check(f"{label}: recall-first", "先recall再答" in text)
    check("daemon suffix gates on memory_save",
          '"memory_save" not in system' in daemon_src)
    # timestamps/timezone: config default, daemon stamps context
    # lines + current time at dynamic-context end, tool offered
    check("timezone_default config",
          cfg.get("timezone_default") == "Asia/Shanghai"
          and '"timezone_default": "Asia/Shanghai"' in daemon_src)
    check("timezone_tool_enabled default on",
          cfg.get("timezone_tool_enabled") is True
          and '"timezone_tool_enabled": True' in daemon_src
          and daemon_src.count("timezone_tool_enabled") >= 3)
    check("daemon offers TIMEZONE_TOOLS",
          "TIMEZONE_TOOLS" in daemon_src
          and "TimezoneStore" in daemon_src
          and "format_timestamp" in daemon_src)
    check("daemon stamps context lines",
          "_stamp(entry)" in daemon_src
          and "cur_prefix" in daemon_src)
    check("current time at context end",
          "现在是" in daemon_src and "时区{tz_spec}" in daemon_src)
    for label, text in [("config prompt", cfg["deepseek_system_prompt"]),
                        ("daemon prompt", daemon_src),
                        ("tool description", features_src)]:
        check(f"{label}: timestamps taught", "时间戳" in text)
        check(f"{label}: set_timezone taught",
              "set_timezone" in text)
        check(f"{label}: default china tz",
              "Asia/Shanghai" in text or "中国时区" in text)
    check("daemon suffix gates on 时间戳",
          '"时间戳" not in system' in daemon_src)
    # identity: switches default on, daemon observes + cards +
    # injects speaker into tool dispatch
    for key in ("memory_bind_openid", "identity_tracking_enabled",
                "identity_card_enabled"):
        check(f"{key} default on",
              cfg.get(key) is True
              and f'"{key}": True' in daemon_src
              and daemon_src.count(key) >= 3)
    check("identity history max wired",
          cfg.get("identity_nickname_history_max") == 8
          and "identity_nickname_history_max" in daemon_src)
    check("daemon observes identity",
          "observe_identity" in daemon_src
          and "identity_nickname_changed_from" in daemon_src)
    check("daemon identity card in context",
          "format_identity_card" in daemon_src
          and "count_for_openids" in daemon_src)
    check("daemon injects speaker openid",
          '"speaker_openid"' in daemon_src)
    for label, text in [("config prompt", cfg["deepseek_system_prompt"]),
                        ("daemon prompt", daemon_src),
                        ("tool description", features_src)]:
        check(f"{label}: openid identity", "认人以openid为准" in text)
        check(f"{label}: not nickname only",
              "不要只凭昵称" in text)
        check(f"{label}: every round memory",
              "每轮" in text and "不必等被问" in text)
    check("daemon suffix gates on openid identity",
          '"认人以openid为准" not in system' in daemon_src)



def test_timezone(tmp):
    # explicit zone conversion, never system zone
    check("ts shanghai", format_timestamp(0, "Asia/Shanghai")
          == "1970-01-01 08:00")
    check("ts tokyo", format_timestamp(0, "Asia/Tokyo")
          == "1970-01-01 09:00")
    check("ts utc offset", format_timestamp(0, "UTC+8")
          == "1970-01-01 08:00")
    check("ts iso input",
          format_timestamp("2026-12-19T18:57:14+00:00",
                           "Asia/Shanghai") == "2026-12-20 02:57")
    check("ts naive iso as utc",
          format_timestamp("2026-12-20T02:57:00", "UTC+8")
          == "2026-12-20 10:57")
    check("ts bad value empty", format_timestamp("nope") == "")
    check("ts bad zone falls back",
          format_timestamp(0, "Mars/Olympus") == "1970-01-01 08:00")
    check("parse offset label", parse_timezone("+08:00")[1] == "UTC+8")
    check("parse negative offset",
          format_timestamp(0, "UTC-5") == "1969-12-31 19:00")
    try:
        parse_timezone("不是时区")
        check("parse invalid raises", False)
    except ValueError:
        check("parse invalid raises", True)
    # per-chat store + tool
    store = TimezoneStore(Path(tmp))
    check("tz default", store.get("g1") == "Asia/Shanghai")
    out = run_tool("set_timezone", {"timezone": "Asia/Tokyo"}, {},
                   timezone_store=store, chat_id="g1")
    check("tz tool set", "Asia/Tokyo" in out and store.get("g1")
          == "Asia/Tokyo")
    check("tz per-chat isolation",
          store.get("g2") == "Asia/Shanghai")
    check("tz persisted", (Path(tmp) / "timezone.json").exists()
          and TimezoneStore(Path(tmp)).get("g1") == "Asia/Tokyo")
    out = run_tool("set_timezone", {"timezone": "UTC-5"}, {},
                   timezone_store=store, chat_id="g1")
    check("tz tool offset", store.get("g1") == "UTC-5")
    out = run_tool("set_timezone", {"timezone": "火星时间"}, {},
                   timezone_store=store, chat_id="g1")
    check("tz tool invalid keeps old",
          "没调" in out and store.get("g1") == "UTC-5")
    check("tz tool schema",
          TIMEZONE_TOOLS[0]["function"]["name"] == "set_timezone")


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

def test_aliases(tmp):
    # Learned nickname extraction: only bot-addressed phrasings.
    check("nickname extract slash",
          extract_bot_nicknames(["星野梓の猫喵叫我喵莉/莉"])
          == ["喵莉", "莉"])
    check("nickname extract call-you",
          extract_bot_nicknames(["以后叫你小喵吧"]) == ["小喵"])
    check("nickname extract nickname-is",
          extract_bot_nicknames(["你的昵称是莉莉子"]) == ["莉莉子"])
    check("nickname ignore third person",
          extract_bot_nicknames(["大家都叫她小莉"]) == [])
    check("nickname ignore plain fact",
          extract_bot_nicknames(["小昭喜欢喝冰可乐"]) == [])
    # Memory store -> learned nicknames (the 喵莉 incident).
    store = MemoryStore(Path(tmp) / "alias-mem")
    store.add("group:g1", "星野梓の猫喵叫我喵莉/莉", source="model")
    store.add("group:g1", "小昭胃不好，不喝冰的", source="model")
    learned = store.bot_nicknames()
    check("memory nicknames learned", learned == ["喵莉", "莉"])
    store.add("group:g1", "群里给我的称呼", tags=["称呼", "小诺"],
              source="tool")
    check("memory nicknames tagged",
          "小诺" in store.bot_nicknames())
    # Merge: built-ins always apply even if live config lacks them.
    strong, weak = merge_bot_aliases(
        ["诺喵莉", "诺喵", "AyaSanKo", "aya", "机器人", "猫娘"],
        learned)
    check("alias merge strong has miaoli", "喵莉" in strong)
    check("alias merge weak single char", weak == ["莉"])
    check("alias split", split_aliases(["喵莉", "莉", "aya"])
          == (["喵莉", "aya"], ["莉"]))
    # Summons: the screenshot cases direct-reply.
    for text in ("喵莉", "喵莉理理我", "莉理理我", "莉在吗",
                 "莉", "莉，出来", "诺喵莉在吗"):
        check(f"summon {text}",
              alias_summon(text, strong, weak)[0]
              and classify_question_target(
                  text, strong, weak_aliases=weak) == "directed")
    # Ordinary 莉 words never summon.
    for text in ("茉莉花开了", "莉莉来了", "小莉说她不来",
                 "今天买了茉莉茶", "玛莉亚唱歌真好听",
                 "这个莉字怎么写"):
        check(f"no summon {text}",
              not alias_summon(text, strong, weak)[0]
              and classify_question_target(
                  text, strong, weak_aliases=weak) != "directed")
    soc = assess_social("喵莉理理我", strong, weak_aliases=weak,
                        cfg={})
    check("social directed via learned alias",
          soc["scenario"] == "directed" and soc["social"] == "directed")
    line = bot_alias_context_line(strong, weak)
    check("alias context line",
          "喵莉" in line and "莉" in line and "都是在叫你" in line)
    daemon_src = (Path(__file__).parent.parent / "daemon.py").read_text(
        encoding="utf-8")
    for key in ("bot_alias_dynamic_enabled", "_bot_aliases",
                "alias_summon", "bot_alias_context_line",
                "merge_bot_aliases", "matched_alias", "喵莉"):
        check(f"alias wired: {key}", key in daemon_src)
    cfg_json = json.loads(
        (Path(__file__).parent.parent / "config.json").read_text(
            encoding="utf-8"))
    check("config alias miaoli", "喵莉" in cfg_json["bot_aliases"])
    check("config alias dynamic flag",
          cfg_json.get("bot_alias_dynamic_enabled") is True)


def test_decision():
    aliases = ["诺喵莉", "诺喵", "aya"]
    check("directed alias", classify_question_target(
        "诺喵莉你知道吗", aliases) == "directed")
    check("directed mention", classify_question_target(
        "在吗", aliases, mentions_bot=True) == "directed")
    check("generic question", classify_question_target(
        "有人知道这个怎么弄吗", aliases) == "generic")
    check("generic who knows", classify_question_target(
        "谁知道几点开门", aliases) == "generic")
    check("plain question", classify_question_target(
        "这个多少钱", aliases) == "question")
    check("chat", classify_question_target(
        "今天火锅真好吃", aliases) == "chat")
    cfg = {}
    check("directed low", scenario_threshold(0.3, "directed", cfg) < 0.3)
    check("chat high", scenario_threshold(0.3, "chat", cfg) > 0.3)
    check("generic highest",
          scenario_threshold(0.3, "generic", cfg)
          > scenario_threshold(0.3, "chat", cfg))
    check("offset configurable", scenario_threshold(
        0.3, "generic", {"decision_offset_generic": 0.05}) == 0.35)
    rec = {"user_openid": "u1", "sender_label_clean": "小昭",
           "group_openid": "g1", "_recv_ts": 1000,
           "content_display": "这个任务怎么过啊"}
    strong = already_answered(rec, [
        {"ts": 1030, "chat_id": "g1", "sender_openid": "u2",
         "content_display": "@小昭 先打左边那个",
         "mentions_others": [{"openid": "u1"}]}], cfg)
    check("already answered strong", strong["strength"] == "strong")
    weak = already_answered(rec, [
        {"ts": 1030, "chat_id": "g1", "sender_openid": "u2",
         "content_display": "这个任务先打左边那个怪再过"}], cfg)
    check("already answered weak", weak and weak["strength"] == "weak")
    check("already answered none (too late)", already_answered(rec, [
        {"ts": 2000, "chat_id": "g1", "sender_openid": "u2",
         "content_display": "@小昭 答案",
         "mentions_others": [{"openid": "u1"}]}], cfg) is None)
    check("already answered off", already_answered(rec, [
        {"ts": 1030, "chat_id": "g1", "sender_openid": "u2",
         "content_display": "@小昭 答案",
         "mentions_others": [{"openid": "u1"}]}],
        {"decision_already_answered_enabled": False}) is None)
    check("uncertain band silence",
          decide_prob(0.35, 0.3, cfg)[1] == "uncertain_silence")
    check("clear high reply",
          decide_prob(0.5, 0.3, cfg) == ("reply", "stage1_high",
                                          "model_reply"))
    check("low skip", decide_prob(0.1, 0.3, cfg)[0] == "skip")
    check("decay path", decide_prob(
        0.1, 0.6, cfg, decayed=True)[1] == "state_decay")
    check("stage3 path", decide_prob(
        0.1, 0.3, cfg, stage=3, stages_total=3)[1]
        == "stage3_exhausted")
    # rhetorical / self-answered questions: highest bucket
    for text in ("难道你不知道吗", "不是说好了吗", "谁说我不去的",
                 "这还用问吗", "为什么？因为懒啊", "怎么办？凉拌",
                 "真的假的？？？"):
        check(f"rhetorical: {text}", classify_question_target(
            text, aliases) == "rhetorical")
    check("directed rhetorical stays directed",
          classify_question_target("诺喵莉难道你不知道吗",
                                   aliases) == "directed")
    check("rhetorical highest bucket",
          scenario_threshold(0.3, "rhetorical", cfg)
          > scenario_threshold(0.3, "generic", cfg))
    # social gate: content fun cannot override missing basis
    soc_chat = assess_social("今天这个梗太好笑了哈哈哈", aliases,
                             cfg=cfg, now=1000)
    check("social none chat", soc_chat["social"] == "none"
          and soc_chat["penalty"] > 0)
    check("social none raises bar",
          effective_threshold(0.3, soc_chat, cfg)
          > scenario_threshold(0.3, "chat", cfg))
    soc_dir = assess_social("诺喵莉这个怎么弄", aliases, cfg=cfg)
    check("social directed no penalty",
          soc_dir["social"] == "directed" and soc_dir["penalty"] == 0)
    soc_weak = assess_social("这个多少钱", aliases, cfg=cfg, now=1000)
    check("social weak plain question",
          soc_weak["social"] == "weak" and soc_weak["penalty"] > 0)
    soc_follow = assess_social(
        "那这个呢", aliases, cfg=cfg, now=1100,
        recent=[{"ts": 1000, "is_bot": True,
                 "content_display": "那个是三咲泉"}])
    # plain statement after bot: still chat/none (no question mark
    # signal) — follow-up only lowers actual questions
    soc_follow_q = assess_social(
        "那这个多少钱", aliases, cfg=cfg, now=1100,
        recent=[{"ts": 1000, "is_bot": True,
                 "content_display": "那个是三咲泉"}])
    check("social needed followup question",
          soc_follow_q["social"] == "needed"
          and soc_follow_q["penalty"] < 0)
    soc_stale = assess_social(
        "那这个多少钱", aliases, cfg=cfg, now=5000,
        recent=[{"ts": 1000, "is_bot": True,
                 "content_display": "那个是三咲泉"}])
    check("social stale followup weak",
          soc_stale["social"] == "weak")
    soc_others = assess_social("这个多少钱", aliases,
                               mentions_others=True, cfg=cfg)
    check("social none aimed at others",
          soc_others["social"] == "none")
    # context closure labels
    ctx = annotate_context([
        {"ts": 100, "sender_openid": "u1",
         "sender_label_clean": "小昭",
         "content_display": "这个任务怎么过啊"},
        {"ts": 130, "sender_openid": "u2",
         "sender_label_clean": "阿明",
         "content_display": "@小昭 先打左边",
         "mentions_others": [{"openid": "u1"}]},
        {"ts": 140, "sender_openid": "u3",
         "sender_label_clean": "小红",
         "content_display": "今天天气不错"},
        {"ts": 150, "sender_openid": "u3",
         "sender_label_clean": "小红",
         "content_display": "适合出去玩"},
    ], cfg)
    check("ctx answered label", ctx[0]["state_label"] == "[已有人接]"
          and ctx[0]["answered_by"] == "阿明")
    check("ctx unanswered label",
          ctx[2]["state_label"] == "[无人接]")
    check("ctx self followup not answer",
          ctx[2]["answered_by"] == "")
    # silence streak
    streak = SilenceStreak()
    for i in range(3):
        streak.record("g1", "skip", now=1000 + i)
    check("streak penalty after 3",
          streak.penalty("g1", cfg, now=1010) == 0.10)
    check("streak directed breaks",
          streak.penalty("g1", cfg, directed=True, now=1010) == 0.0)
    check("streak other chat unaffected",
          streak.penalty("g2", cfg, now=1010) == 0.0)
    check("streak path attribution",
          decide_prob(0.55, 0.6, cfg, streak_penalty=0.10)[1]
          == "silence_streak")
    streak.record("g1", "reply", now=1020)
    check("streak reset on reply",
          streak.penalty("g1", cfg, now=1021) == 0.0
          and streak.count("g1") == 0)
    for i in range(3):
        streak.record("g1", "skip", now=2000 + i)
    check("streak expires",
          streak.penalty("g1", cfg, now=2002 + 601) == 0.0)
    check("streak configurable off",
          streak.penalty("g1", {"decision_silence_streak_enabled":
                                False}, now=2005) == 0.0)
    daemon_src = (Path(__file__).parent.parent / "daemon.py").read_text(
        encoding="utf-8")
    for key in ("decision_offset_directed", "decision_offset_generic",
                "decision_offset_chat", "decision_uncertain_margin",
                "decision_already_answered_enabled",
                "decision_already_answered_window_seconds",
                "decision_already_answered_penalty", "decision_path",
                "already_answered", "mute_sentinel",
                "backpressure_skip", "decision_offset_rhetorical",
                "decision_social_weak_penalty",
                "decision_social_none_penalty",
                "decision_followup_offset",
                "decision_followup_window_seconds",
                "decision_silence_streak_enabled",
                "decision_silence_streak_after",
                "decision_silence_streak_penalty",
                "decision_silence_streak_reset_seconds",
                "assess_social", "annotate_context",
                "SilenceStreak", "effective_threshold",
                "[已有人接]", "[无人接]", "silence_streak"):
        check(f"decision wired: {key}", key in daemon_src)

def test_feedback(tmp):
    import http.client
    from http.server import ThreadingHTTPServer
    state = Path(tmp) / "feedback"
    store = FeedbackStore(state)
    ctx = {"scene": "group", "group_openid": "GROUPOID123456",
           "speaker_label": "星野梓の猫喵",
           "speaker_openid": "USEROID1234567"}
    cfg = {"feedback_max_per_hour": 2}
    names = [t["function"]["name"] for t in FEEDBACK_TOOLS]
    check("feedback tool registered", names == ["feature_feedback"])
    desc = FEEDBACK_TOOLS[0]["function"]["description"]
    check("feedback tool honest delivery",
          "不是实时直达" in desc and "不要承诺" in desc)
    out = run_tool("feature_feedback",
                   {"kind": "feature", "title": "想要发猫猫表情包的功能",
                    "detail": "群友斗图时只能打字", "reason": "接不上梗",
                    "priority": "normal"},
                   cfg, feedback_store=store, feedback_context=ctx)
    check("feedback recorded with id",
          "已记录反馈编号fb-" in out and "不要承诺一定做" in out)
    entries = store.entries()
    e = entries[0]
    check("feedback entry fields",
          e["kind"] == "feature" and e["status"] == "new"
          and e["scene"] == "group"
          and e["speaker_label"] == "星野梓の猫喵"
          and e["speaker_openid_short"] == "oid-USEROI"
          and e["group_openid_short"] == "oid-GROUPO"
          and "USEROID1234567" not in json.dumps(e))
    check("feedback jsonl persisted",
          (state / "feedback.jsonl").exists())
    dup = run_feedback_tool(
        "feature_feedback",
        {"kind": "feature", "title": "想要发猫猫表情包功能",
         "detail": "x场景", "reason": "y原因"}, cfg, store, ctx)
    check("feedback dedupe similar title",
          "已经记录过了" in dup and len(store.entries()) == 1)
    bad = run_feedback_tool(
        "feature_feedback",
        {"kind": "wish", "title": "想要东西", "detail": "d",
         "reason": "r"}, cfg, store, ctx)
    check("feedback bad kind rejected", "kind只能是" in bad)
    empty = run_feedback_tool(
        "feature_feedback",
        {"kind": "bug", "title": "出错了", "detail": "",
         "reason": ""}, cfg, store, ctx)
    check("feedback detail/reason required", "都要写" in empty)
    # truncation
    long_out = run_feedback_tool(
        "feature_feedback",
        {"kind": "limitation", "title": "题" * 200,
         "detail": "详" * 2000, "reason": "因" * 500},
        {"feedback_max_per_hour": 99}, store, ctx)
    e2 = store.entries()[-1]
    check("feedback truncation",
          "已记录" in long_out and len(e2["title"]) == 80
          and len(e2["detail"]) == 1000 and len(e2["reason"]) == 300)
    # rate limit: cfg allows 2/hour, already 2 recorded
    limited = run_feedback_tool(
        "feature_feedback",
        {"kind": "feature", "title": "想要语音聊天功能",
         "detail": "d场景", "reason": "r原因"}, cfg, store, ctx)
    check("feedback rate limited",
          "限频" in limited and len(store.entries()) == 2)
    # query since id / time / status
    check("feedback query since id",
          [x["id"] for x in store.query(since=e["id"])]
          == [e2["id"]])
    check("feedback query since time",
          len(store.query(since=str(e["at_ts"] - 1))) == 2
          and store.query(since=str(e["at_ts"] + 9999)) == [])
    check("feedback query status filter",
          len(store.query(status="new")) == 2
          and store.query(status="done") == [])
    # ack transitions
    updated, missing = store.ack([e["id"], "fb-nope"], "seen")
    check("feedback ack seen",
          updated == [e["id"]] and missing == ["fb-nope"]
          and store.entries()[0]["status"] == "seen"
          and store.counts() == {"total": 2, "new": 1})
    store.ack([e["id"]], "done")
    check("feedback ack done",
          store.entries()[0]["status"] == "done")
    try:
        store.ack([e["id"]], "new")
        check("feedback ack bad status raises", False)
    except ValueError:
        check("feedback ack bad status raises", True)

    # ── connector API over real HTTP on an ephemeral port ──
    (state / "heartbeat.json").write_text(json.dumps(
        {"ts": time.time(), "gateway_ready": True}),
        encoding="utf-8")
    (state / "update_state.json").write_text(json.dumps(
        {"current": "abc1234deadbeef"}), encoding="utf-8")

    def serve(handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        import threading
        threading.Thread(target=srv.serve_forever,
                         daemon=True).start()
        return srv, srv.server_address[1]

    def call(port, method, path, token=None, body=None,
             ctype="application/json"):
        conn = http.client.HTTPConnection("127.0.0.1", port,
                                          timeout=5)
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = ctype
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8")
        conn.close()
        return resp.status, data

    srv, port = serve(make_feedback_api_handler(
        state, token="test-token-123", enabled=True))
    try:
        code, body = call(port, "GET", "/")
        check("api health root unchanged",
              code == 200 and body == "qq-bridge alive")
        code, _ = call(port, "GET", "/api/status")
        check("api no token header 401", code == 401)
        code, _ = call(port, "GET", "/api/status", token="wrong")
        check("api wrong token 401", code == 401)
        code, body = call(port, "GET", "/api/status",
                          token="test-token-123")
        st = json.loads(body)
        check("api status fields",
              code == 200 and st["version"] == "abc1234deadbeef"
              and st["heartbeat_fresh"] and st["gateway_ready"]
              and st["feedback_new"] == 1
              and st["feedback_total"] == 2)
        code, body = call(port, "GET",
                          "/api/feedback?status=new",
                          token="test-token-123")
        fb = json.loads(body)
        check("api feedback status=new",
              code == 200 and fb["count"] == 1
              and fb["feedback"][0]["id"] == e2["id"])
        code, body = call(
            port, "GET", f"/api/feedback?since={e['id']}",
            token="test-token-123")
        check("api feedback since id",
              json.loads(body)["count"] == 1)
        code, _ = call(port, "GET", "/api/feedback?status=bogus",
                       token="test-token-123")
        check("api feedback bad status 400", code == 400)
        code, body = call(
            port, "POST", "/api/feedback/ack",
            token="test-token-123",
            body=json.dumps({"ids": [e2["id"], "fb-nope"],
                             "status": "rejected"}))
        ack = json.loads(body)
        check("api ack rejected + missing",
              code == 200 and ack["updated"] == [e2["id"]]
              and ack["missing"] == ["fb-nope"]
              and store.entries()[-1]["status"] == "rejected")
        code, _ = call(port, "POST", "/api/feedback/ack",
                       token="test-token-123",
                       body=json.dumps({"ids": [e2["id"]],
                                        "status": "new"}))
        check("api ack bad status 400", code == 400)
        code, _ = call(port, "POST", "/api/feedback/ack",
                       token="test-token-123", body="ids=x",
                       ctype="text/plain")
        check("api ack non-json 415", code == 415)
        code, _ = call(port, "POST", "/api/feedback/ack",
                       token="test-token-123",
                       body="x" * 20000)
        check("api ack oversize body 413", code == 413)
        code, _ = call(port, "GET", "/api/nope",
                       token="test-token-123")
        check("api unknown route 404", code == 404)
    finally:
        srv.shutdown()
    # no token configured -> API closed, health still up
    srv, port = serve(make_feedback_api_handler(
        state, token="", enabled=True))
    try:
        code, _ = call(port, "GET", "/api/status",
                       token="anything")
        check("api no token configured 403", code == 403)
        code, body = call(port, "GET", "/")
        check("api closed health still 200",
              code == 200 and body == "qq-bridge alive")
    finally:
        srv.shutdown()
    # disabled switch -> 403 even with token
    srv, port = serve(make_feedback_api_handler(
        state, token="test-token-123", enabled=False))
    try:
        code, _ = call(port, "GET", "/api/feedback",
                       token="test-token-123")
        check("api disabled switch 403", code == 403)
    finally:
        srv.shutdown()
    # daemon/config wiring
    root = Path(__file__).parent.parent
    daemon_src = (root / "daemon.py").read_text(encoding="utf-8")
    for key in ("feedback_tool_enabled", "feedback_max_per_hour",
                "feedback_api_enabled", "FEEDBACK_TOOLS",
                "FeedbackStore", "feature_feedback"):
        check(f"feedback wired daemon: {key}", key in daemon_src)
    app_src = (root / "app.py").read_text(encoding="utf-8")
    check("feedback wired app token env",
          "FEEDBACK_API_TOKEN" in app_src
          and "make_feedback_api_handler" in app_src)
    cfg_file = json.loads((root / "config.json").read_text(
        encoding="utf-8"))
    check("feedback wired config.json",
          cfg_file.get("feedback_tool_enabled") is True
          and cfg_file.get("feedback_max_per_hour") == 5
          and cfg_file.get("feedback_api_enabled") is True
          and "feature_feedback" in
          cfg_file.get("deepseek_system_prompt", ""))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        test_memory(tmp)
        test_memory_tools(tmp)
        test_identity(tmp)
        test_silence(tmp)
        test_timezone(tmp)
        test_aliases(tmp)
        test_feedback(tmp)
    test_markers_and_commands()
    test_web()
    test_decode()
    test_moderation()
    test_daemon_wiring()
    test_decision()
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    main()
