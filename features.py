#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bot feature layer for qq-bridge (2026-12-20): memory, self-silence,
web tools (web_fetch / web_search) and group moderation detection.

Pure standard library on purpose: the daemon imports this module, and
the offline tests (tests/test_features.py) exercise it without the QQ
SDK, httpx, or any model weights.

Design notes
------------
Memory     : state/memories.json, scoped per group / per user.  A
             first-class built-in tool (memory_save / memory_recall
             via DeepSeek function calling, same level as the web
             tools): the model decides what to save and what it has
             forgotten.  ``[记住:...]`` markers, member 「记住xxx」
             commands and relevant-memory injection stay as fallback.
             Deduped, capped, expiring.  Entries bind the speaker's
             openid (injected by tool dispatch, never typed by the
             model) + an oid-xxxxxx tag: nicknames change and
             collide, openid is how she tells people apart.
Identity   : state/identities.json label registry extended with
             "_profiles": per-person nickname history, message
             count, first/last seen, bot's call name.  Long-term
             observation, not one-shot guessing: the generation
             context carries the current speaker's identity card
             so she reviews who she is talking to every round.
Silence    : state/silence.json, per chat.  The model emits
             ``[禁言:N]`` (minutes) or a member commands it; while
             active the bot is completely silent in that chat, @
             included.  The owner can lift it early.
Web tools  : DeepSeek function calling (tools parameter) with
             web_fetch(url) / web_search(query).  SSRF-guarded:
             http/https only, host must resolve to public addresses,
             redirects re-validated, size/time capped.
Timezone   : context timestamps (YYYY-MM-DD HH:MM, 24h) in an
             explicit zone (default Asia/Shanghai, never the system
             zone); the model can switch a chat's zone itself with
             the set_timezone tool (state/timezone.json, per chat).
Feedback   : state/feedback.jsonl queue via the feature_feedback
             tool.  There is no inbound channel from the bridge host
             to Muse, so feedback is NOT delivered in real time:
             Muse reads the queue on the daily check, reports it to
             the owner for approval, and only then is a feature
             built / real-tested / uploaded.  Deduped by similar
             title, rate-limited per hour.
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

import hmac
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
import urllib.parse as _urlparse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Optional

logger = logging.getLogger("qq-bridge")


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

_MEMORY_MARKER_RE = re.compile(
    r"[\[【]\s*记住\s*[:：]\s*([^\]】\n]{1,200}?)\s*(?:[\]】]|$)",
    re.M)
_SILENCE_MARKER_RE = re.compile(
    r"[\[【]\s*禁言\s*[:：]?\s*(\d{1,4})?\s*(?:[\]】]|$)", re.M)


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


def _memory_similar(a: str, b: str) -> bool:
    """Near-duplicate facts (one contains the other, or bigram
    Jaccard >= 0.8) count as the same memory."""
    if not a or not b:
        return False
    if min(len(a), len(b)) >= 6 and (a in b or b in a):
        return True
    ga = {a[i:i + 2] for i in range(len(a) - 1)}
    gb = {b[i:i + 2] for i in range(len(b) - 1)}
    if not ga or not gb:
        return False
    return len(ga & gb) / len(ga | gb) >= 0.8


# Category tags auto-added when the model supplies none (or merged
# with the model's own tags, e.g. person names).
_MEMORY_TAG_RULES = [
    ("喜好", ("喜欢", "不喝", "不吃", "讨厌", "怕辣", "爱喝", "爱吃",
              "最爱", "不喜欢", "过敏")),
    ("约定", ("约定", "说好", "答应", "一起", "周五", "周六", "周日",
              "明天", "下周", "开黑", "聚餐")),
    ("日子", ("生日", "考试", "纪念日", "节日", "面试", "答辩")),
    ("梗", ("梗", "群里都说", "外号")),
    ("关系", ("朋友", "对象", "女友", "男友", "同桌", "室友", "cp")),
    ("状态", ("最近", "在忙", "熬夜", "加班", "心情", "累", "生病",
              "胃不好", "失眠")),
]


def _clean_tags(tags) -> list:
    out = []
    if isinstance(tags, str):
        tags = re.split(r"[,，、/\s]+", tags)
    for tag in tags or []:
        tag = re.sub(r"\s+", "", str(tag or "")).strip("#")[:12]
        if tag and tag not in out:
            out.append(tag)
        if len(out) >= 6:
            break
    return out


def _auto_tags(text: str) -> list:
    return [tag for tag, words in _MEMORY_TAG_RULES
            if any(w in text for w in words)]


def _activity_bonus(entry: dict, now: float) -> float:
    """Active memories rank higher: often-used and recently-used
    facts surface first; long-unused ones sink but are not deleted
    (their TTL is renewed whenever they are used again)."""
    uses = min(int(entry.get("uses") or 0), 10)
    last = float(entry.get("last_used") or entry.get("at") or now)
    idle_days = max(0.0, (now - last) / 86400)
    return uses * 0.3 + max(0.0, 2.0 - idle_days * 0.1)


def _confidence_for_source(source: str) -> float:
    """Provenance confidence: a member explicitly saying 记住 or a
    correction (update) is ground truth; the bot's own tool save is
    strong; a passive [记住:] marker is weakest."""
    s = str(source or "")
    if s.startswith("command") or s.startswith("tool-update"):
        return 1.0
    if s.startswith("tool"):
        return 0.85
    if s.startswith("model"):
        return 0.75
    return 0.8


def openid_short(openid: str) -> str:
    """Stable short code for an openid, e.g. oid-4B5D8F.  Shown to
    the model (identity card / recall annotation / memory tag) so
    it can tell same-nickname people apart without the full id
    flooding the prompt; the full openid stays in the entry."""
    oid = str(openid or "").strip()
    return f"oid-{oid[:6]}" if oid else ""


def _oid_tag(openid: str) -> str:
    return openid_short(openid)


class MemoryStore:
    """state/memories.json: {scope: [entry, ...]} — this file is
    also the export format (plain JSON, self-describing fields).

    Entry: {id, text, at, expires_at, source, confidence, tags,
    uses, last_used, status, supersedes/superseded_by} where status
    is "active", "superseded" (replaced by memory_update) or
    "deleted" (soft-deleted by memory_forget); non-active entries
    are kept as history, never injected/recalled.  Retrieval is
    hybrid: keyword bigrams + tags + recency + activity +
    confidence re-ranking (no embeddings/SQLite at this scale).
    Scope is ``group:<group_openid>`` / ``user:<openid>``.  Caps
    and TTL come from config at call time.  Counters for recall
    hit-rate / update / forget live in state/memory_stats.json."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "memories.json"
        self.stats_path = self.state_dir / "memory_stats.json"

    def bump_stat(self, key: str, amount: int = 1) -> None:
        """Evaluation counters (recall hits/misses, saves, updates,
        forgets) — queryable in memory_stats.json and the log."""
        try:
            stats = _read_json(self.stats_path, {})
            if not isinstance(stats, dict):
                stats = {}
            stats[key] = int(stats.get(key) or 0) + amount
            stats["updated_at"] = time.time()
            _write_json_atomic(self.stats_path, stats)
            logger.info("memory stats %s=%d (recall hit-rate %s)",
                        key, stats[key],
                        self._hit_rate(stats))
        except Exception:
            logger.debug("memory stats bump failed", exc_info=True)

    @staticmethod
    def _hit_rate(stats: dict) -> str:
        hits = int(stats.get("recall_hits") or 0)
        misses = int(stats.get("recall_misses") or 0)
        if hits + misses == 0:
            return "n/a"
        return f"{hits}/{hits + misses}"

    def _load(self) -> dict:
        data = _read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _prune(entries: list, now: float) -> list:
        return [e for e in entries
                if isinstance(e, dict) and e.get("text")
                and float(e.get("expires_at") or 0) > now]

    @staticmethod
    def _ensure_fields(data: dict) -> bool:
        """Backfill id/tags/uses/last_used/status on legacy entries."""
        changed = False
        for entries in data.values():
            if not isinstance(entries, list):
                continue
            for e in entries:
                if not isinstance(e, dict):
                    continue
                if not e.get("id"):
                    e["id"] = uuid.uuid4().hex[:8]
                    changed = True
                if not isinstance(e.get("tags"), list):
                    e["tags"] = _auto_tags(str(e.get("text") or ""))
                    changed = True
                if "uses" not in e:
                    e["uses"] = 0
                    changed = True
                if "last_used" not in e:
                    e["last_used"] = float(e.get("at") or 0)
                    changed = True
                if not e.get("status"):
                    e["status"] = "active"
                    changed = True
                if "confidence" not in e:
                    e["confidence"] = _confidence_for_source(
                        str(e.get("source") or ""))
                    changed = True
                if e.get("openid") and not e.get("openid_short"):
                    e["openid_short"] = openid_short(e["openid"])
                    changed = True
        return changed

    @staticmethod
    def _touch(entry: dict, now: float, ttl_days: float) -> None:
        """Mark used: activity up, TTL renewed (active memories
        live longer; unused ones sink in ranking, not deleted)."""
        entry["uses"] = int(entry.get("uses") or 0) + 1
        entry["last_used"] = now
        entry["expires_at"] = now + max(1.0, float(ttl_days)) * 86400

    @staticmethod
    def _is_active(entry: dict) -> bool:
        return entry.get("status") not in ("superseded", "deleted")

    def add(self, scope: str, text: str, *, max_items: int = 200,
            ttl_days: float = 180, source: str = "", tags=None,
            openid: str = "", nickname: str = "",
            union_openid: str = "",
            now: Optional[float] = None) -> bool:
        """Store one memory.  False when empty or a duplicate.
        Tags: model's own (person/category) merged with auto tags.
        ``openid`` binds the entry to a person (injected by the
        dispatcher from the current speaker, never model-typed);
        the oid-xxxxxx tag rides along for recall filtering."""
        text = re.sub(r"\s+", " ", str(text or "")).strip()[:200]
        if not scope or len(text) < 2:
            return False
        now = time.time() if now is None else now
        data = self._load()
        self._ensure_fields(data)
        entries = self._prune(data.get(scope, []), now)
        openid = str(openid or "").strip()
        merged_tags = _clean_tags(
            ([_oid_tag(openid)] if openid else [])
            + _clean_tags(tags) + _auto_tags(text))
        key = _norm_memory(text)
        for e in entries:
            if not self._is_active(e):
                continue
            # Same words about two different people are two
            # memories: never consolidate across openids, or the
            # second person's fact silently becomes the first's.
            if openid and e.get("openid") \
                    and e["openid"] != openid:
                continue
            other = _norm_memory(e["text"])
            if other == key or _memory_similar(key, other):
                # Consolidation: same fact again strengthens the
                # existing memory (confidence + activity), one copy.
                e["at"] = now
                if openid and not e.get("openid"):
                    e["openid"] = openid
                    e["openid_short"] = openid_short(openid)
                if union_openid and not e.get("union_openid"):
                    e["union_openid"] = str(union_openid)
                if nickname and not e.get("nickname"):
                    e["nickname"] = str(nickname)[:40]
                e["tags"] = _clean_tags(
                    list(e.get("tags") or []) + merged_tags)
                e["confidence"] = min(
                    1.0, max(float(e.get("confidence") or 0),
                             _confidence_for_source(source)) + 0.05)
                self._touch(e, now, ttl_days)
                data[scope] = entries
                _write_json_atomic(self.path, data)
                self.bump_stat("saves_duplicate")
                logger.info("memory duplicate refreshed in %s: %s",
                            scope, text[:80])
                return False
        entries.append({
            "id": uuid.uuid4().hex[:8],
            "text": text, "at": now,
            "expires_at": now + max(1.0, float(ttl_days)) * 86400,
            "source": str(source or "")[:40],
            "confidence": _confidence_for_source(source),
            "tags": merged_tags, "uses": 0, "last_used": now,
            "status": "active",
            "openid": openid,
            "openid_short": openid_short(openid),
            "union_openid": str(union_openid or ""),
            "nickname": str(nickname or "")[:40],
        })
        data[scope] = entries[-max(1, int(max_items)):]
        _write_json_atomic(self.path, data)
        self.bump_stat("saves")
        logger.info("memory stored in %s (%s) tags=%s: %s",
                    scope, source or "-", merged_tags, text[:80])
        return True

    def relevant(self, scopes: list, query: str, *, limit: int = 8,
                 recent: int = 3, ttl_days: float = 180,
                 now: Optional[float] = None) -> list:
        return [e["text"] for e in self.relevant_entries(
            scopes, query, limit=limit, recent=recent,
            ttl_days=ttl_days, now=now)]

    def relevant_entries(self, scopes: list, query: str, *,
                         limit: int = 8, recent: int = 3,
                         ttl_days: float = 180,
                         now: Optional[float] = None) -> list:
        """Memories for these scopes: keyword-overlap + activity
        matches first, with up to ``recent`` slots guaranteed for
        the newest memories.  Superseded entries never surface.
        Injected memories count as used: activity refreshed and
        TTL renewed.  Expired entries are dropped on read."""
        now = time.time() if now is None else now
        data = self._load()
        changed = self._ensure_fields(data)
        pool: list = []
        for scope in scopes:
            raw = data.get(scope, [])
            kept = self._prune(raw, now)
            if len(kept) != len(raw):
                data[scope] = kept
                changed = True
            pool.extend(e for e in kept if self._is_active(e))
        q = _norm_memory(query)
        qgrams = {q[i:i + 2] for i in range(len(q) - 1)}

        def score(entry):
            t = _norm_memory(entry["text"])
            grams = {t[i:i + 2] for i in range(len(t) - 1)}
            overlap = len(qgrams & grams)
            tag_hit = sum(1 for tag in entry.get("tags") or []
                          if tag and tag in query)
            age_days = max(0.0, (now - float(entry.get("at") or now))
                           / 86400)
            return (overlap * 10 + tag_hit * 5
                    - min(age_days, 30) * 0.1
                    + _activity_bonus(entry, now)
                    + float(entry.get("confidence") or 0.8) * 2)

        limit = max(1, int(limit))
        recent = max(0, min(int(recent), limit))
        by_score = sorted(pool, key=score, reverse=True)
        by_time = sorted(pool,
                         key=lambda e: float(e.get("at") or 0),
                         reverse=True)
        # Relevant matches fill all but the reserved recent slots;
        # newest memories take those; leftover space back to relevant.
        ordered = (by_score[:limit - recent] + by_time[:recent]
                   + by_score[limit - recent:] + by_time[recent:])
        seen, out, used = set(), [], []
        for entry in ordered:
            key = (_norm_memory(entry["text"]),
                   str(entry.get("openid") or ""))
            if key in seen:
                continue
            seen.add(key)
            out.append(dict(entry))
            used.append(entry)
            if len(out) >= limit:
                break
        if used:
            for entry in used:
                self._touch(entry, now, ttl_days)
            changed = True
        if changed:
            try:
                _write_json_atomic(self.path, data)
            except Exception:
                pass
        return out

    def search(self, scopes: list, query: str, *, limit: int = 8,
               tag: str = "", ttl_days: float = 180,
               now: Optional[float] = None) -> list:
        """Explicit recall for the memory_recall tool: only active
        memories with real keyword overlap (or matching ``tag``),
        ranked by relevance + activity.  Returns entry dicts
        (id/text/tags/uses).  Hits count as used.  Empty query
        returns the most active/recent memories."""
        now = time.time() if now is None else now
        data = self._load()
        changed = self._ensure_fields(data)
        pool: list = []
        for scope in scopes:
            pool.extend(e for e in self._prune(data.get(scope, []), now)
                        if self._is_active(e))
        tag = re.sub(r"\s+", "", str(tag or "")).strip("#")
        if tag:
            pool = [e for e in pool if tag in (e.get("tags") or [])]
        limit = max(1, min(int(limit), 20))
        q = _norm_memory(query)
        if not q:
            pool.sort(key=lambda e: (_activity_bonus(e, now),
                                     float(e.get("at") or 0)),
                      reverse=True)
            ranked = pool
        else:
            qgrams = {q[i:i + 2] for i in range(len(q) - 1)} or {q}

            def score(entry):
                t = _norm_memory(entry["text"])
                grams = {t[i:i + 2] for i in range(len(t) - 1)} or {t}
                overlap = len(qgrams & grams)
                if q in t:
                    overlap += len(qgrams)
                tag_hit = sum(1 for tg in entry.get("tags") or []
                              if tg and tg in query)
                if entry.get("openid_short") and \
                        entry["openid_short"] in query:
                    tag_hit += 2
                if overlap == 0 and tag_hit == 0:
                    return None
                age_days = max(
                    0.0, (now - float(entry.get("at") or now)) / 86400)
                return (overlap * 10 + tag_hit * 5
                        - min(age_days, 30) * 0.1
                        + _activity_bonus(entry, now)
                        + float(entry.get("confidence") or 0.8) * 2)

            scored = [(score(e), e) for e in pool]
            scored = [(s, e) for s, e in scored if s is not None]
            scored.sort(key=lambda pair: pair[0], reverse=True)
            ranked = [e for _, e in scored]
        # Conflict explicit: a hit that replaced an older version
        # carries the old text so recall can annotate 已更新.
        by_id = {}
        for entries in data.values():
            if isinstance(entries, list):
                for e in entries:
                    if isinstance(e, dict) and e.get("id"):
                        by_id[e["id"]] = e
        out, seen = [], set()
        for entry in ranked:
            key = (_norm_memory(entry["text"]),
                   str(entry.get("openid") or ""))
            if key in seen:
                continue
            seen.add(key)
            self._touch(entry, now, ttl_days)
            changed = True
            hit = dict(entry)
            prev = by_id.get(entry.get("supersedes") or "")
            if prev:
                hit["previous_text"] = prev.get("text", "")
            out.append(hit)
            if len(out) >= limit:
                break
        if changed:
            try:
                _write_json_atomic(self.path, data)
            except Exception:
                pass
        return out

    def _locate(self, data: dict, scopes: list, match: str,
                now: float):
        """Find (scope, entry) by exact id, else best keyword match
        among active entries.  (None, None) when nothing matches."""
        match = str(match or "").strip()
        if not match:
            return None, None
        for scope in scopes:
            for entry in self._prune(data.get(scope, []), now):
                if entry.get("id") == match and self._is_active(entry):
                    return scope, entry
        hits = self.search(scopes, match, limit=1, now=now)
        if not hits:
            return None, None
        # search() reloaded/touched its own copy; find the live entry
        data2 = self._load()
        self._ensure_fields(data2)
        for scope in scopes:
            for entry in data2.get(scope, []):
                if entry.get("id") == hits[0].get("id"):
                    data.clear()
                    data.update(data2)
                    return scope, entry
        return None, None

    def update(self, scopes: list, match: str, new_text: str, *,
               tags=None, max_items: int = 200,
               ttl_days: float = 180, source: str = "",
               openid: str = "", nickname: str = "",
               union_openid: str = "",
               now: Optional[float] = None):
        """Replace a memory: old entry marked superseded (history
        kept, never recalled), new entry inherits tags/activity.
        Returns (old_text, new_entry) or None when not located."""
        new_text = re.sub(r"\s+", " ", str(new_text or "")).strip()[:200]
        if len(new_text) < 2:
            return None
        now = time.time() if now is None else now
        data = self._load()
        self._ensure_fields(data)
        scope, old = self._locate(data, scopes, match, now)
        if old is None:
            return None
        entries = self._prune(data.get(scope, []), now)
        data[scope] = entries
        old = next((e for e in entries
                    if e.get("id") == old.get("id")), old)
        # The corrected memory stays bound to its person; an
        # unbound legacy entry adopts the current speaker.
        bound_openid = str(old.get("openid") or openid or "")
        new_entry = {
            "id": uuid.uuid4().hex[:8],
            "text": new_text, "at": now,
            "expires_at": now + max(1.0, float(ttl_days)) * 86400,
            "source": str(source or "")[:40],
            # A correction is ground truth.
            "confidence": max(1.0, _confidence_for_source(source)),
            "tags": _clean_tags(
                ([_oid_tag(bound_openid)] if bound_openid else [])
                + _clean_tags(tags)
                + list(old.get("tags") or [])
                + _auto_tags(new_text)),
            "uses": int(old.get("uses") or 0),
            "last_used": now, "status": "active",
            "supersedes": old.get("id"),
            "openid": bound_openid,
            "openid_short": openid_short(bound_openid),
            "union_openid": str(old.get("union_openid")
                                or union_openid or ""),
            "nickname": str(nickname or old.get("nickname")
                            or "")[:40],
        }
        old["status"] = "superseded"
        old["superseded_by"] = new_entry["id"]
        old["superseded_at"] = now
        entries.append(new_entry)
        data[scope] = entries[-max(1, int(max_items)):]
        _write_json_atomic(self.path, data)
        self.bump_stat("updates")
        logger.info("memory updated in %s: %s -> %s", scope,
                    old["text"][:60], new_text[:60])
        return old["text"], dict(new_entry)

    def forget(self, scopes: list, match: str, *,
               now: Optional[float] = None):
        """Soft-delete a memory (wrong/privacy/asked to forget):
        status=deleted, kept in the file as history, never
        injected/recalled.  Returns the removed text or None."""
        now = time.time() if now is None else now
        data = self._load()
        self._ensure_fields(data)
        scope, entry = self._locate(data, scopes, match, now)
        if entry is None:
            return None
        entries = self._prune(data.get(scope, []), now)
        data[scope] = entries
        live = next((e for e in entries
                     if e.get("id") == entry.get("id")), entry)
        live["status"] = "deleted"
        live["deleted_at"] = now
        _write_json_atomic(self.path, data)
        self.bump_stat("forgets")
        logger.info("memory forgotten (soft) in %s: %s", scope,
                    live["text"][:80])
        return live["text"]

    def count(self, scope: str) -> int:
        now = time.time()
        return len([e for e in self._prune(
            self._load().get(scope, []), now) if self._is_active(e)])

    def count_for_openids(self, scopes: list, openids) -> int:
        """Active memories bound to any of these openids (scene id
        or union id), plus the person's user-scope entries — the
        相关记忆条数 on the identity card."""
        ids = {str(x) for x in openids or [] if x}
        if not ids:
            return 0
        now = time.time()
        data = self._load()
        self._ensure_fields(data)
        total, seen = 0, set()
        for scope in scopes:
            for e in self._prune(data.get(scope, []), now):
                if not self._is_active(e) or e.get("id") in seen:
                    continue
                if e.get("openid") in ids \
                        or e.get("union_openid") in ids \
                        or scope in {f"user:{i}" for i in ids}:
                    seen.add(e.get("id"))
                    total += 1
        return total

    def bot_nicknames(self, scopes=None) -> list:
        """Names members call the bot, learned from active memories
        (「X叫我喵莉/莉」) plus explicit 称呼/昵称/外号-tagged entries.
        The decision layer merges these into alias matching so a
        remembered nickname summons her without a config edit."""
        now = time.time()
        data = self._load()
        self._ensure_fields(data)
        texts, tagged = [], []
        for scope, entries in data.items():
            if scopes is not None and scope not in scopes:
                continue
            for e in self._prune(entries, now):
                if not self._is_active(e):
                    continue
                texts.append(str(e.get("text") or ""))
                tags = [str(t) for t in (e.get("tags") or [])]
                if {"称呼", "昵称", "外号", "别名"} & set(tags):
                    for t in tags:
                        if t in ("称呼", "昵称", "外号", "别名", "梗",
                                 "喜好", "约定", "日子", "关系",
                                 "状态") or t.startswith("oid-"):
                            continue
                        tagged.extend(_clean_nickname_candidate(t))
        out = extract_bot_nicknames(texts)
        for name in tagged:
            if name not in out:
                out.append(name)
        return out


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


# ── identity profiles (long-term observation) ────────────────────────
# state/identities.json stays a flat {key: label} registry; profiles
# live under the reserved "_profiles" key so old readers keep
# working.  A profile is built up over many messages — nickname
# history, message count, first/last seen, the bot's call name —
# because who someone is cannot be judged from one message:
# nicknames change, collide, and get reused by other people.
# The openid (scene-scoped, plus union_openid when present) is
# the identity; the nickname is only its current label.

def _clean_nickname(name: str) -> str:
    name = str(name or "").strip()
    for suffix in ("(Hazure本人)", "(机器人自己)"):
        if name.endswith(suffix):
            name = name[:-len(suffix)].strip()
    return name[:40]


def _is_placeholder_nickname(name: str) -> bool:
    return not name or name.startswith("群成员(") or name == "未知"


def identity_profiles(registry: dict) -> dict:
    profiles = registry.get("_profiles")
    if not isinstance(profiles, dict):
        profiles = {}
        registry["_profiles"] = profiles
    return profiles


def find_identity_profile(registry: dict, openids) -> Optional[dict]:
    ids = {str(x) for x in openids or [] if x}
    if not ids:
        return None
    for profile in identity_profiles(registry).values():
        if isinstance(profile, dict) and ids & {
                str(x) for x in profile.get("openids") or []}:
            return profile
    return None


def observe_identity(registry: dict, *, openid: str,
                     nickname: str = "", group_openid: str = "",
                     union_openid: str = "", scene: str = "",
                     count_message: bool = True,
                     max_history: int = 8,
                     now: Optional[float] = None) -> tuple:
    """Record one sighting of a person; returns (profile,
    previous_nickname_or_None).  previous_nickname is set only
    when a known real nickname changed to a different real one —
    the signal to fix call-name memories with memory_update.
    Placeholder labels never overwrite a real nickname."""
    openid = str(openid or "").strip()
    if not openid:
        return None, None
    now = time.time() if now is None else now
    nickname = _clean_nickname(nickname)
    ids = [openid] + ([str(union_openid)] if union_openid else [])
    profiles = identity_profiles(registry)
    profile = find_identity_profile(registry, ids)
    # A second profile matching another of this person's ids
    # (scene id seen before union id, or vice versa) merges in.
    if profile is not None:
        for key, other in list(profiles.items()):
            if other is profile or not isinstance(other, dict):
                continue
            if {str(x) for x in other.get("openids") or []} & set(ids):
                for oid in other.get("openids") or []:
                    if oid not in profile["openids"]:
                        profile["openids"].append(oid)
                profile["messages"] = int(
                    profile.get("messages") or 0) + int(
                    other.get("messages") or 0)
                profile["mentions"] = int(
                    profile.get("mentions") or 0) + int(
                    other.get("mentions") or 0)
                profile["first_seen"] = min(
                    float(profile.get("first_seen") or now),
                    float(other.get("first_seen") or now))
                known = {h.get("name") for h in
                         profile.get("nickname_history") or []}
                for h in other.get("nickname_history") or []:
                    if h.get("name") not in known:
                        profile["nickname_history"].append(h)
                del profiles[key]
    if profile is None:
        if union_openid:
            key = f"u:{union_openid}"
        elif scene == "group" and group_openid:
            key = f"g:{group_openid}:{openid}"
        elif scene == "c2c":
            key = f"c:{openid}"
        else:
            key = f"u:{openid}"
        profile = {
            "key": key, "openid": openid, "openids": [],
            "union_openid": str(union_openid or ""),
            "nickname": "", "call_name": "",
            "call_name_custom": False, "nickname_history": [],
            "messages": 0, "mentions": 0,
            "first_seen": now, "last_seen": now, "groups": [],
        }
        profiles[key] = profile
    for oid in ids:
        if oid not in profile["openids"]:
            profile["openids"].append(oid)
    if union_openid and not profile.get("union_openid"):
        profile["union_openid"] = str(union_openid)
    if group_openid and group_openid not in profile["groups"]:
        profile["groups"].append(str(group_openid))
    profile["last_seen"] = now
    if count_message:
        profile["messages"] = int(profile.get("messages") or 0) + 1
    else:
        profile["mentions"] = int(profile.get("mentions") or 0) + 1
    previous = None
    if not _is_placeholder_nickname(nickname):
        old = str(profile.get("nickname") or "")
        if old and old != nickname \
                and not _is_placeholder_nickname(old):
            previous = old
        profile["nickname"] = nickname
        if not profile.get("call_name_custom"):
            profile["call_name"] = nickname
        history = profile.setdefault("nickname_history", [])
        entry = next((h for h in history
                      if h.get("name") == nickname), None)
        if entry is None:
            history.append({"name": nickname, "first_seen": now,
                            "last_seen": now, "count": 1})
        else:
            entry["last_seen"] = now
            entry["count"] = int(entry.get("count") or 0) + 1
        # Most recently used last; cap keeps the registry small.
        history.sort(key=lambda h: float(h.get("last_seen") or 0))
        profile["nickname_history"] = history[
            -max(1, int(max_history)):]
    elif not profile.get("nickname"):
        profile["nickname"] = nickname
    return profile, previous


def set_identity_call_name(registry: dict, openids,
                           call_name: str) -> bool:
    """Record what the bot calls this person (a nickname they
    asked for); survives later nickname changes."""
    profile = find_identity_profile(registry, openids)
    call_name = _clean_nickname(call_name)
    if profile is None or not call_name:
        return False
    profile["call_name"] = call_name
    profile["call_name_custom"] = True
    return True


def format_identity_card(profile: Optional[dict], *,
                         memory_count: int = 0,
                         tz_spec: str = "Asia/Shanghai",
                         nickname_changed_from: str = "") -> str:
    """Current-speaker identity card for the generation context:
    who this is by openid, nickname history, how long she has
    known them, how many memories are bound to them.  She reviews
    this every round instead of trusting the nickname alone."""
    if not profile:
        return ""
    nickname = str(profile.get("nickname") or "未知")
    short = openid_short(str(profile.get("openid") or ""))
    history = [str(h.get("name")) for h in
               profile.get("nickname_history") or []
               if h.get("name") and h.get("name") != nickname]
    first = format_timestamp(profile.get("first_seen"), tz_spec)
    last = format_timestamp(profile.get("last_seen"), tz_spec)
    messages = int(profile.get("messages") or 0)
    parts = [
        f"当前发言者身份卡：{nickname}（{short}，认人以openid为准，"
        "昵称会改也会重名，不要只凭昵称判断是谁、不要只凭昵称记事）"]
    if history:
        parts.append("历史昵称：" + "、".join(history[-4:]))
    call_name = str(profile.get("call_name") or "")
    if call_name and call_name != nickname:
        parts.append(f"你平时叫他{call_name}")
    seen = f"他第{messages}次发言" if messages else "你还没见过他发言"
    if first:
        seen += f"，首次出现{first[:10]}"
    if last and last[:10] != first[:10]:
        seen += f"，最近出现{last[:10]}"
    parts.append(seen)
    parts.append(f"与他相关的记忆{memory_count}条")
    if nickname_changed_from:
        parts.append(
            f"注意：他刚改了昵称（原来叫{nickname_changed_from}），"
            "还是同一个人；称呼类记忆用memory_update改过来，"
            "别当成新人、别把旧昵称的事记到别人头上")
    elif messages <= 2:
        parts.append(
            "你对他还不熟，第一次见不能断定他是谁/喜欢什么，"
            "靠长期观察慢慢确认，不确定的别说死")
    parts.append(
        "回复前先审视他是谁：涉及他的事按openid对记忆，"
        "每轮都可以memory_recall查、memory_save记新事、"
        "memory_update修正旧事，不必等被问")
    return "；".join(parts) + "。"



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


# Memory as a first-class built-in tool, same level as web_search /
# web_fetch: the model decides what to save and what it has forgotten,
# generates the parameters itself, and reads the result back.
MEMORY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "memory_save",
            "description": "把一件值得长期记住的事存进你的记忆。"
                           "听到群友的喜好习惯、约定、重要日子、群梗、"
                           "关系、上次聊到哪、谁最近的状态，"
                           "知道要记什么就自主调用它存，不用等别人说记住。"
                           "content简短具体、带人名；闲聊流水、临时"
                           "情绪、百科知识不要存。存的时候顺手打标签"
                           "tags：人名加类别（喜好/约定/日子/梗/关系/"
                           "状态），如[\"小昭\",\"喜好\"]，以后好查。"
                           "系统会自动把这条记忆绑定到当前发言者的openid"
                           "（你不用填），认人以openid为准：昵称会改也"
                           "会重名，不要只凭昵称记事，content里带"
                           "昵称只是方便读。每轮回复都可以调它记新事，"
                           "不必等被问。存完看返回确认，回复里别提"
                           "工具、别播报「我记住了」除非对方让你记。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string",
                                "description": "要记住的内容，简短具体、带人名，如「小昭不喝冰的，胃不好」"},
                    "scope": {"type": "string",
                              "enum": ["group", "user"],
                              "description": "group=这个群共同的事/群友的事（默认）；user=只关于正在跟你说话这个人的私事"},
                    "tags": {"type": "array",
                             "items": {"type": "string"},
                             "description": "标签：人名加类别（喜好/约定/日子/梗/关系/状态），如[\"小昭\",\"喜好\"]"},
                    "reason": {"type": "string",
                               "description": "为什么值得记，可选，一句话"},
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_recall",
            "description": "查你自己的记忆。涉及群友的事先recall再答，"
                           "不凭空编。聊到某人某事但想不起来"
                           "细节、或对方问「你还记得吗」、或需要确认"
                           "约定/喜好/上次聊到哪时，知道自己忘了什么"
                           "就自主调用它查，别凭空编、别直接说忘了。"
                           "query用关键词（人名+事情，如「小昭 冰」），"
                           "也可以用tag按标签过滤（如tag=约定）；"
                           "返回带id和标签，常用的记忆排前面。"
                           "返回带openid短码标注，认人以openid为准："
                           "同昵称不同短码是不同的人，别把一个人的"
                           "事安到另一个人头上。查到的自然用进回复，"
                           "像熟人想起来一样，别说「根据我的记忆」；"
                           "返回没查到就换个"
                           "关键词再查一次，还没有就老实说不记得了。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "记忆关键词，人名加事情，如「小昭 生日」；留空返回最活跃/最近记的事"},
                    "tag": {"type": "string",
                            "description": "只查带这个标签的记忆，如「约定」「小昭」，可选"},
                    "limit": {"type": "integer",
                              "description": "最多返回几条，默认8"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_update",
            "description": "修改一条已有的记忆。记错了被纠正、或情况"
                           "变了（换工作、改时间、喜好变了）时用它改，"
                           "不要再新存一条矛盾的。match填memory_recall"
                           "返回的id，或关键词定位旧记忆；content是"
                           "改完的完整内容。旧的会留作历史不再出现。",
            "parameters": {
                "type": "object",
                "properties": {
                    "match": {"type": "string",
                              "description": "旧记忆的id（recall返回的）或定位关键词，如「小昭 冰」"},
                    "content": {"type": "string",
                                "description": "修改后的完整内容，简短具体、带人名"},
                    "tags": {"type": "array",
                             "items": {"type": "string"},
                             "description": "新标签，可选；不填沿用旧标签"},
                    "reason": {"type": "string",
                               "description": "为什么改，可选，一句话"},
                },
                "required": ["match", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_forget",
            "description": "删掉一条记忆。记错了、对方让你忘掉、或"
                           "不该记的隐私，用它删。match填memory_recall"
                           "返回的id，或关键词定位。别乱删，拿不准先"
                           "recall确认是哪条。",
            "parameters": {
                "type": "object",
                "properties": {
                    "match": {"type": "string",
                              "description": "要删记忆的id（recall返回的）或定位关键词"},
                    "reason": {"type": "string",
                               "description": "为什么删，可选，一句话"},
                },
                "required": ["match"],
            },
        },
    },
]


def run_memory_tool(name: str, arguments: dict, cfg: dict,
                    store: MemoryStore, scopes: dict) -> str:
    """Execute memory_save / memory_recall / memory_update /
    memory_forget.

    ``scopes`` maps "group"/"user" to the concrete store scope for
    this conversation (either may be missing) and carries the
    current speaker (speaker_openid / speaker_label /
    union_openid) injected by the daemon: saved memories bind to
    that openid automatically, the model never types it.  Returns
    explicit text for the model: what was saved/changed/deleted,
    how many found (with id/tags/openid annotation), or not
    found.  Errors as text, no raise."""
    scope_list = [s for s in (scopes.get("group"),
                              scopes.get("user")) if s]
    speaker_openid = str(scopes.get("speaker_openid") or "")
    speaker_label = str(scopes.get("speaker_label") or "")
    union_openid = str(scopes.get("union_openid") or "")
    bind = bool(cfg.get("memory_bind_openid", True))
    try:
        if name == "memory_save":
            content = re.sub(r"\s+", " ",
                             str(arguments.get("content") or "")
                             ).strip()
            if len(content) < 2:
                return "没存：content太短或为空，要记什么写具体一点再存。"
            scope_key = str(arguments.get("scope") or "group").strip()
            if scope_key not in ("group", "user"):
                return (f"没存：scope只能是group或user，"
                        f"你给的是「{scope_key}」。")
            scope = scopes.get(scope_key) or scopes.get("group") \
                or scopes.get("user")
            if not scope:
                return "没存：当前会话没有可用的记忆范围。"
            reason = re.sub(r"\s+", " ",
                            str(arguments.get("reason") or "")
                            ).strip()[:80]
            saved = store.add(
                scope, content,
                max_items=int(cfg.get("memory_max_items", 200)),
                ttl_days=float(cfg.get("memory_ttl_days", 180)),
                tags=arguments.get("tags"),
                openid=speaker_openid if bind else "",
                nickname=speaker_label if bind else "",
                union_openid=union_openid if bind else "",
                source="tool:" + reason if reason else "tool")
            label = "群记忆" if scope.startswith("group:") else "个人记忆"
            if saved:
                logger.info("memory tool save %s: %s", scope,
                            content[:80])
                bound = (f"，已绑定{speaker_label or '发言者'}"
                         f"（{openid_short(speaker_openid)}）"
                         if bind and speaker_openid else "")
                return f"已记住（{label}{bound}）：{content}"
            return f"这条已经记过了，不用重复记：{content}"
        if name == "memory_recall":
            query = str(arguments.get("query") or "").strip()
            try:
                limit = int(arguments.get("limit") or 8)
            except (TypeError, ValueError):
                limit = 8
            limit = max(1, min(limit, 20))
            if not scope_list:
                return "没查到：当前会话没有可用的记忆范围。"
            tag = str(arguments.get("tag") or "").strip()
            hits = store.search(
                scope_list, query, limit=limit, tag=tag,
                ttl_days=float(cfg.get("memory_ttl_days", 180)))
            logger.info("memory tool recall query=%r tag=%r hits=%d",
                        query[:80], tag, len(hits))
            store.bump_stat("recall_hits" if hits else "recall_misses")
            if not hits:
                if query or tag:
                    return (f"没查到关于「{query or tag}」的记忆。"
                            "可以换个关键词再查一次；"
                            "还没有就老实说不记得了，别编。")
                return "记忆是空的，还没记过任何事。"
            def _who(h):
                if not h.get("openid"):
                    return ""
                name = h.get("nickname") or "某人"
                return (f"（认人:{name} "
                        f"{h.get('openid_short') or openid_short(h['openid'])}）")
            lines = "\n".join(
                f"- [{h.get('id')}] {h['text']}" + _who(h)
                + (f"（标签:{'/'.join(h.get('tags') or [])}）"
                   if h.get("tags") else "")
                + (f"（已更新，原来是「{h['previous_text'][:60]}」）"
                   if h.get("previous_text") else "")
                for h in hits)
            return f"查到{len(hits)}条记忆：\n{lines}"
        if name == "memory_update":
            match = str(arguments.get("match") or "").strip()
            content = re.sub(r"\s+", " ",
                             str(arguments.get("content") or "")
                             ).strip()
            if not match or len(content) < 2:
                return "没改：match和content都要填，content写具体一点。"
            if not scope_list:
                return "没改：当前会话没有可用的记忆范围。"
            reason = re.sub(r"\s+", " ",
                            str(arguments.get("reason") or "")
                            ).strip()[:80]
            result = store.update(
                scope_list, match, content,
                tags=arguments.get("tags"),
                max_items=int(cfg.get("memory_max_items", 200)),
                ttl_days=float(cfg.get("memory_ttl_days", 180)),
                openid=speaker_openid if bind else "",
                nickname=speaker_label if bind else "",
                union_openid=union_openid if bind else "",
                source="tool-update:" + reason if reason
                else "tool-update")
            if result is None:
                return (f"没改：没找到「{match}」对应的记忆。"
                        "先memory_recall确认id或关键词再改。")
            old_text, new_entry = result
            return (f"已修改记忆：原来是「{old_text}」，"
                    f"现在是「{new_entry['text']}」"
                    f"[{new_entry.get('id')}]。")
        if name == "memory_forget":
            match = str(arguments.get("match") or "").strip()
            if not match:
                return "没删：match要填id或关键词。"
            if not scope_list:
                return "没删：当前会话没有可用的记忆范围。"
            removed = store.forget(scope_list, match)
            if removed is None:
                return (f"没删：没找到「{match}」对应的记忆。"
                        "先memory_recall确认id或关键词再删。")
            return f"已忘掉：{removed}"
        return f"未知工具：{name}"
    except Exception as exc:
        return f"工具调用失败：{exc}"


# Feedback to Muse as a first-class built-in tool, same level as
# web_search / memory_*: the model files feature wishes / bugs /
# limitations it hits.  Honest plumbing: the bridge host has no
# inbound channel to Muse, so entries land in state/feedback.jsonl
# and Muse picks them up on the daily check for the owner to
# approve — never pretend real-time delivery.
FEEDBACK_KINDS = ("feature", "bug", "limitation")
FEEDBACK_PRIORITIES = ("low", "normal", "high")

FEEDBACK_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "feature_feedback",
            "description": "把你想要的功能、遇到的bug、或做不到的"
                           "事反馈给维护你的Claude。有人问你想要什么"
                           "功能、你发现自己缺某个工具/能力、做某事"
                           "出错或做不到时，自己调用它把需求说清楚："
                           "kind选feature（想要新功能）/bug（出错了）/"
                           "limitation（做不到/缺能力），title一句话"
                           "说清想要什么，detail写具体场景（什么时候"
                           "需要、希望怎么用），reason写为什么需要。"
                           "反馈会记进队列，Claude定期查看并转给主人"
                           "审，批准了才会做——不是实时直达，不要承诺"
                           "一定做、不要编造Claude本人已经实时收到。"
                           "调完告诉对方已记下、会转达。普通闲聊不要"
                           "乱调用，一件事只反馈一次，重复的系统会拦。",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string",
                             "enum": ["feature", "bug", "limitation"],
                             "description": "feature=想要新功能；bug=出错了；limitation=做不到/缺能力"},
                    "title": {"type": "string",
                              "description": "一句话说清想要什么/出了什么问题，如「想要发猫猫表情包的功能」"},
                    "detail": {"type": "string",
                               "description": "具体场景：什么时候需要、希望怎么用、现在卡在哪"},
                    "reason": {"type": "string",
                               "description": "为什么需要这个，如「群友斗图我只能打字，接不上梗」"},
                    "priority": {"type": "string",
                                 "enum": ["low", "normal", "high"],
                                 "description": "重要程度，默认normal；影响正常聊天才用high"},
                },
                "required": ["kind", "title", "detail", "reason"],
            },
        },
    },
]


def _feedback_title_similar(a: str, b: str) -> bool:
    """Similar feedback titles = same request.  Lower bar than
    memory dedupe (titles are short: dropping 的 already drops
    bigram Jaccard to ~0.73)."""
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) >= 4 and (a in b or b in a):
        return True
    ga = {a[i:i + 2] for i in range(len(a) - 1)}
    gb = {b[i:i + 2] for i in range(len(b) - 1)}
    if not ga or not gb:
        return False
    return len(ga & gb) / len(ga | gb) >= 0.6


class FeedbackStore:
    """state/feedback.jsonl: one JSON object per line.

    Entry: {id, at, at_ts, kind, title, detail, reason, priority,
    scene, group_openid_short, speaker_label, speaker_openid_short,
    status} with status starting "new" (Muse / the owner flip it
    when reviewed).  Source scene + speaker are injected by tool
    dispatch, never typed by the model.  Deduped on similar title,
    rate-limited per hour so members cannot spam the queue."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "feedback.jsonl"

    def entries(self) -> list:
        out = []
        try:
            lines = self.path.read_text(
                encoding="utf-8").splitlines()
        except OSError:
            return out
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                out.append(entry)
        return out

    def add(self, kind: str, title: str, detail: str, reason: str,
            priority: str = "normal", scene: str = "",
            group_openid: str = "", speaker_label: str = "",
            speaker_openid: str = "", max_per_hour: int = 5,
            now: Optional[float] = None) -> tuple:
        """Append one feedback entry.

        Returns (status, entry): status is "recorded",
        "duplicate" (entry = the existing similar one) or
        "rate_limited" (entry = None)."""
        now = time.time() if now is None else float(now)
        existing = self.entries()
        norm = _norm_memory(title)
        for entry in existing:
            other = _norm_memory(str(entry.get("title") or ""))
            if norm and _feedback_title_similar(norm, other):
                return "duplicate", entry
        if max_per_hour and max_per_hour > 0:
            recent = [e for e in existing
                      if now - float(e.get("at_ts") or 0) < 3600]
            if len(recent) >= int(max_per_hour):
                return "rate_limited", None
        entry = {
            "id": "fb-" + uuid.uuid4().hex[:8],
            "at": datetime.fromtimestamp(
                now, timezone.utc).isoformat(),
            "at_ts": now,
            "kind": kind,
            "title": title,
            "detail": detail,
            "reason": reason,
            "priority": priority,
            "scene": scene,
            "group_openid_short": openid_short(group_openid),
            "speaker_label": speaker_label,
            "speaker_openid_short": openid_short(speaker_openid),
            "status": "new",
        }
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        logger.info("feedback recorded %s [%s] %s",
                    entry["id"], kind, title[:80])
        return "recorded", entry

    def query(self, since: str = "", status: str = "",
              limit: int = 100) -> list:
        """Entries filtered for the connector API.

        ``since`` is either a feedback id (entries after it, file
        order; unknown id returns everything so nothing is lost)
        or a time (epoch seconds or ISO string, entries at/after
        it).  ``status`` filters exact status when given."""
        entries = self.entries()
        since = str(since or "").strip()
        if since:
            ids = [str(e.get("id") or "") for e in entries]
            if since in ids:
                entries = entries[ids.index(since) + 1:]
            else:
                ts = None
                try:
                    ts = float(since)
                except ValueError:
                    moment = _coerce_moment(since)
                    ts = moment.timestamp() if moment else None
                if ts is not None:
                    entries = [e for e in entries
                               if float(e.get("at_ts") or 0) >= ts]
        if status:
            entries = [e for e in entries
                       if str(e.get("status") or "new") == status]
        limit = max(1, min(int(limit or 100), 200))
        return entries[-limit:] if len(entries) > limit else entries

    def ack(self, ids: list, status: str,
            now: Optional[float] = None) -> tuple:
        """Flip entries to seen/done/rejected (Muse processed
        them, so they are not reported twice).  Rewrites the
        jsonl atomically.  Returns (updated_ids, missing_ids)."""
        if status not in ("seen", "done", "rejected"):
            raise ValueError(f"bad ack status: {status}")
        now = time.time() if now is None else float(now)
        wanted = [str(i) for i in ids or []]
        entries = self.entries()
        updated, found = [], set()
        for entry in entries:
            if str(entry.get("id") or "") in wanted:
                entry["status"] = status
                entry["acked_at"] = datetime.fromtimestamp(
                    now, timezone.utc).isoformat()
                updated.append(str(entry["id"]))
                found.add(str(entry["id"]))
        if updated:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".jsonl.tmp")
            tmp.write_text(
                "".join(json.dumps(e, ensure_ascii=False) + "\n"
                        for e in entries), encoding="utf-8")
            os.replace(tmp, self.path)
            logger.info("feedback ack %s -> %s", updated, status)
        missing = [i for i in wanted if i not in found]
        return updated, missing

    def counts(self) -> dict:
        out = {"total": 0, "new": 0}
        for entry in self.entries():
            out["total"] += 1
            if str(entry.get("status") or "new") == "new":
                out["new"] += 1
        return out


def run_feedback_tool(name: str, arguments: dict, cfg: dict,
                      store: FeedbackStore,
                      context: Optional[dict] = None) -> str:
    """Execute feature_feedback; explicit text back for the model
    (recorded id / already recorded / rate-limited), no raise."""
    context = context or {}
    try:
        if name != "feature_feedback":
            return f"未知工具：{name}"
        kind = str(arguments.get("kind") or "").strip()
        if kind not in FEEDBACK_KINDS:
            return (f"没记下：kind只能是feature/bug/limitation，"
                    f"你给的是「{kind}」。想清楚是哪类再反馈。")
        def _clean(key, limit):
            return re.sub(r"\s+", " ",
                          str(arguments.get(key) or "")
                          ).strip()[:limit]
        title = _clean("title", 80)
        detail = _clean("detail", 1000)
        reason = _clean("reason", 300)
        if len(title) < 2:
            return "没记下：title太短或为空，一句话说清想要什么再反馈。"
        if not detail or not reason:
            return ("没记下：detail（什么场景需要）和reason"
                    "（为什么需要）都要写，Claude和主人要靠"
                    "这些判断做不做。")
        priority = str(arguments.get("priority")
                       or "normal").strip()
        if priority not in FEEDBACK_PRIORITIES:
            priority = "normal"
        max_per_hour = int(cfg.get("feedback_max_per_hour", 5))
        status, entry = store.add(
            kind, title, detail, reason, priority=priority,
            scene=str(context.get("scene") or ""),
            group_openid=str(context.get("group_openid") or ""),
            speaker_label=str(context.get("speaker_label") or ""),
            speaker_openid=str(context.get("speaker_openid") or ""),
            max_per_hour=max_per_hour)
        if status == "duplicate":
            return (f"这条已经记录过了（编号{entry.get('id')}："
                    f"「{entry.get('title')}」），不用重复反馈。"
                    "告诉对方这条之前记过、还在队列里等审就行，"
                    "不要承诺一定做。")
        if status == "rate_limited":
            return (f"没记下：这一小时反馈已经记满{max_per_hour}条"
                    "了，防刷屏限频。告诉对方这条先没记上，"
                    "过阵子再说，不要反复重试。")
        return (f"已记录反馈编号{entry['id']}：「{title}」。"
                "它进了反馈队列，Claude定期查看并转给主人审，"
                "批准了才会做，不是实时直达。告诉对方已记下"
                "会转达就行，不要承诺一定做，也不要说Claude"
                "本人已经实时收到了。")
    except Exception as exc:
        return f"工具调用失败：{exc}"



# ── feedback connector API (read-mostly, for Muse) ───────────────────
# Served by app.py on the health port (8000); Altare Network maps an
# extra port + HTTPS domain onto it.  Bearer token from env
# FEEDBACK_API_TOKEN; no token (or feedback_api_enabled=false) ->
# every /api/* route is 403, health root stays as before.  Only
# status/feedback data leaves; never config or secrets.

FEEDBACK_API_MAX_BODY = 16384
FEEDBACK_API_RATE_PER_MINUTE = 60


def detect_bridge_version(state_dir: Path) -> str:
    """Best-effort running commit: updater state, then release dir
    name (releases/<short-commit> is the cwd under the updater)."""
    state = _read_json(Path(state_dir) / "update_state.json", {})
    if isinstance(state, dict) and state.get("current"):
        return str(state["current"])[:40]
    name = Path.cwd().name
    if re.fullmatch(r"[0-9a-f]{7,40}", name):
        return name
    return os.environ.get("QQ_BRIDGE_VERSION", "")[:40]


def make_feedback_api_handler(state_dir: Path, token: str = "",
                              enabled: bool = True,
                              version: str = ""):
    """BaseHTTPRequestHandler subclass for health + feedback API."""
    store = FeedbackStore(Path(state_dir))
    state_path = Path(state_dir)
    hits: dict = {}

    class FeedbackAPIHandler(BaseHTTPRequestHandler):
        server_version = "qq-bridge"
        sys_version = ""

        def log_message(self, *args):  # keep bridge log clean
            pass

        # -- helpers -------------------------------------------------
        def _send_json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type",
                             "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _rate_limited(self) -> bool:
            now = time.time()
            ip = self.client_address[0] if self.client_address else ""
            window = [t for t in hits.get(ip, []) if now - t < 60]
            window.append(now)
            hits[ip] = window
            return len(window) > FEEDBACK_API_RATE_PER_MINUTE

        def _authorized(self) -> bool:
            """403 when API off / no token, 401 on bad token."""
            if not enabled or not token:
                self._send_json(403, {
                    "ok": False,
                    "error": "feedback api disabled "
                             "(no FEEDBACK_API_TOKEN configured)"})
                return False
            header = str(self.headers.get("Authorization") or "")
            presented = header[7:].strip()                 if header.lower().startswith("bearer ") else ""
            if not presented or not hmac.compare_digest(
                    presented, token):
                self._send_json(401, {"ok": False,
                                      "error": "unauthorized"})
                return False
            return True

        # -- routes --------------------------------------------------
        def do_GET(self):
            parsed = _urlparse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path in ("/", "/health"):
                body = b"qq-bridge alive"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not path.startswith("/api/"):
                self._send_json(404, {"ok": False,
                                      "error": "not found"})
                return
            if self._rate_limited():
                self._send_json(429, {"ok": False,
                                      "error": "rate limited"})
                return
            if not self._authorized():
                return
            params = _urlparse.parse_qs(parsed.query)
            def _one(key):
                values = params.get(key) or [""]
                return str(values[0])
            if path == "/api/status":
                hb = _read_json(state_path / "heartbeat.json", {})
                age = None
                if isinstance(hb, dict) and hb.get("ts"):
                    age = round(time.time() - float(hb["ts"]), 1)
                counts = store.counts()
                self._send_json(200, {
                    "ok": True,
                    "version": version
                               or detect_bridge_version(state_path),
                    "heartbeat_age_s": age,
                    "heartbeat_fresh": age is not None and age < 60,
                    "gateway_ready": bool(
                        isinstance(hb, dict)
                        and hb.get("gateway_ready")),
                    "feedback_new": counts["new"],
                    "feedback_total": counts["total"],
                    "server_time": datetime.now(
                        timezone.utc).isoformat(),
                })
                return
            if path == "/api/feedback":
                status = _one("status")
                if status and status not in (
                        "new", "seen", "done", "rejected"):
                    self._send_json(400, {
                        "ok": False,
                        "error": "status must be "
                                 "new/seen/done/rejected"})
                    return
                try:
                    limit = int(_one("limit") or 100)
                except ValueError:
                    limit = 100
                entries = store.query(since=_one("since"),
                                      status=status, limit=limit)
                self._send_json(200, {"ok": True,
                                      "count": len(entries),
                                      "feedback": entries})
                return
            self._send_json(404, {"ok": False,
                                  "error": "not found"})

        def do_POST(self):
            parsed = _urlparse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path != "/api/feedback/ack":
                self._send_json(404, {"ok": False,
                                      "error": "not found"})
                return
            if self._rate_limited():
                self._send_json(429, {"ok": False,
                                      "error": "rate limited"})
                return
            if not self._authorized():
                return
            ctype = str(self.headers.get("Content-Type") or "")
            if "application/json" not in ctype.lower():
                self._send_json(415, {
                    "ok": False,
                    "error": "content-type must be application/json"})
                return
            try:
                length = int(self.headers.get("Content-Length")
                             or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > FEEDBACK_API_MAX_BODY:
                self._send_json(413, {
                    "ok": False,
                    "error": f"body must be 1.."
                             f"{FEEDBACK_API_MAX_BODY} bytes"})
                return
            try:
                payload = json.loads(
                    self.rfile.read(length).decode("utf-8"))
            except Exception:
                self._send_json(400, {"ok": False,
                                      "error": "invalid json"})
                return
            ids = payload.get("ids") if isinstance(payload, dict)                 else None
            status = str(payload.get("status") or "")                 if isinstance(payload, dict) else ""
            if not isinstance(ids, list) or not ids \
                    or len(ids) > 100 \
                    or not all(isinstance(i, str) for i in ids):
                self._send_json(400, {
                    "ok": False,
                    "error": "ids must be a list of 1..100 strings"})
                return
            if status not in ("seen", "done", "rejected"):
                self._send_json(400, {
                    "ok": False,
                    "error": "status must be seen/done/rejected"})
                return
            updated, missing = store.ack(ids, status)
            self._send_json(200, {"ok": True, "updated": updated,
                                  "missing": missing,
                                  "status": status})

    return FeedbackAPIHandler


def run_tool(name: str, arguments: dict, cfg: dict,
             memory_store: Optional[MemoryStore] = None,
             memory_scopes: Optional[dict] = None,
             timezone_store: Optional[TimezoneStore] = None,
             chat_id: str = "",
             feedback_store: Optional[FeedbackStore] = None,
             feedback_context: Optional[dict] = None) -> str:
    """Unified tool dispatch: web + memory + timezone + feedback."""
    if name == "set_timezone":
        if timezone_store is None:
            return "工具调用失败：时区工具未启用。"
        return run_timezone_tool(name, arguments, cfg,
                                 timezone_store, chat_id)
    if name == "feature_feedback":
        if feedback_store is None:
            return "工具调用失败：反馈工具未启用。"
        return run_feedback_tool(name, arguments, cfg,
                                 feedback_store, feedback_context)
    if name in ("memory_save", "memory_recall",
                "memory_update", "memory_forget"):
        if memory_store is None:
            return "工具调用失败：记忆工具未启用。"
        return run_memory_tool(name, arguments, cfg, memory_store,
                               memory_scopes or {})
    return run_web_tool(name, arguments, cfg)

# ── timezone / timestamps ─────────────────────────────────────────────
# Context lines carry [YYYY-MM-DD HH:MM] (24h) so the model knows
# when things were said instead of guessing.  The zone is explicit
# (config ``timezone_default``, default Asia/Shanghai) — the host's
# system zone is never consulted, because the sandbox clock zone is
# arbitrary.  The model can switch a chat's zone with set_timezone
# when members say they are abroad / the time looks wrong; the
# choice persists per chat in state/timezone.json.

DEFAULT_TIMEZONE = "Asia/Shanghai"

_OFFSET_RE = re.compile(
    r"^(?:utc|gmt)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.I)


def parse_timezone(spec) -> tuple:
    """Parse a timezone spec -> (tzinfo, canonical label).

    Accepts IANA names (Asia/Tokyo) and UTC offsets (UTC+8, +08:00,
    GMT-5, +9).  Raises ValueError on anything else."""
    text = str(spec or "").strip()
    if not text:
        raise ValueError("时区为空")
    if text.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc, "UTC"
    m = _OFFSET_RE.match(text)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        if hours > 14 or minutes > 59 or (hours == 14 and minutes):
            raise ValueError(f"UTC偏移超出范围：{text}")
        offset = sign * timedelta(hours=hours, minutes=minutes)
        label = f"UTC{sign * hours:+d}" if not minutes else \
            f"UTC{sign * hours:+d}:{minutes:02d}"
        return timezone(offset), label
    try:
        return ZoneInfo(text), text
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise ValueError(
            f"不认识的时区「{text}」，用IANA名如Asia/Tokyo"
            "或UTC偏移如UTC+8") from None


def _coerce_moment(value) -> Optional[datetime]:
    """Epoch seconds / ISO string / datetime -> aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, (int, float)):
        moment = datetime.fromtimestamp(float(value), timezone.utc)
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is None:  # stored stamps are UTC isoformat
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def format_timestamp(value, tz_spec: str = DEFAULT_TIMEZONE) -> str:
    """``YYYY-MM-DD HH:MM`` (24h) in ``tz_spec``; '' if unparsable.
    An invalid zone falls back to the default instead of raising —
    a bad stored zone must not break generation."""
    moment = _coerce_moment(value)
    if moment is None:
        return ""
    try:
        tz, _label = parse_timezone(tz_spec)
    except ValueError:
        tz, _label = parse_timezone(DEFAULT_TIMEZONE)
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M")


class TimezoneStore:
    """Per-chat timezone choice, state/timezone.json."""

    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / "timezone.json"

    def get(self, chat_id: str,
            default: str = DEFAULT_TIMEZONE) -> str:
        data = _read_json(self.path, {})
        spec = data.get(str(chat_id)) if isinstance(data, dict) else None
        if spec:
            try:
                return parse_timezone(spec)[1]
            except ValueError:
                pass
        try:
            return parse_timezone(default)[1]
        except ValueError:
            return DEFAULT_TIMEZONE

    def set(self, chat_id: str, spec: str) -> str:
        """Validate + persist; returns the canonical label."""
        _tz, label = parse_timezone(spec)
        data = _read_json(self.path, {})
        if not isinstance(data, dict):
            data = {}
        data[str(chat_id)] = label
        _write_json_atomic(self.path, data)
        return label


TIMEZONE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "set_timezone",
            "description": "调整这个群/会话的时间戳时区。上下文里"
                           "每条消息前有[YYYY-MM-DD HH:MM]时间戳，"
                           "默认中国时区Asia/Shanghai。用户说换时区、"
                           "人在国外、或说时间不对时，你自己生成参数"
                           "调用它调整；没人提就别乱调。调完之后"
                           "时间戳和当前时间都按新时区显示，回复里"
                           "自然确认一句就行，别提工具。",
            "parameters": {
                "type": "object",
                "properties": {
                    "timezone": {"type": "string",
                                 "description": "IANA时区名如Asia/Tokyo、America/New_York、Europe/London，或UTC偏移如UTC+8、UTC-5；调回中国填Asia/Shanghai"},
                },
                "required": ["timezone"],
            },
        },
    },
]


def run_timezone_tool(name: str, arguments: dict, cfg: dict,
                      store: "TimezoneStore", chat_id: str) -> str:
    """Execute set_timezone; errors as text for the model."""
    try:
        if name != "set_timezone":
            return f"未知工具：{name}"
        if not chat_id:
            return "没调：当前会话没有可用的聊天标识。"
        default = str(cfg.get("timezone_default")
                      or DEFAULT_TIMEZONE)
        old = store.get(chat_id, default)
        try:
            label = store.set(chat_id,
                              str(arguments.get("timezone") or ""))
        except ValueError as exc:
            return f"没调：{exc}。当前时区还是{old}。"
        now = format_timestamp(time.time(), label)
        logger.info("timezone set %s -> %s for %s", old, label,
                    chat_id)
        return (f"时区已从{old}调成{label}，现在是{now}。"
                "之后的时间戳都按这个时区。")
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


# ── reply-decision blind spots (2026-12-20, zero extra resources) ──
# Scenario thresholds, question addressing, "already answered by
# someone else", uncertainty band, decision_path attribution.  All
# pure functions: the daemon feeds them config + recent context.

DECISION_PATHS = (
    "rule_skip", "stage1_high", "stage2_resolved", "stage3_exhausted",
    "backpressure_skip", "state_decay", "mute_sentinel",
    "already_answered", "uncertain_silence", "direct_reply",
    "silence_streak", "social_gate",
)

_QUESTION_RE = re.compile(
    r"[？?]|吗[。！!？?]?$|什么|怎么|为什么|知道|谁|哪|多少|是不是|有没有")
# Rhetorical / exclamatory / self-answered questions: a "?" that is
# not asking anyone anything (难道…吗, 不是…吗, 谁说…, 怎么可能,
# 这还用问, 为什么？因为…自问自答, ？？？).  The judge model is
# question-mark sensitive; these go to the highest bucket instead
# of being read as must-answer.
_RHETORICAL_RE = re.compile(
    r"难道|不是[^？?。！!]{0,20}吗|谁说|凭什么|怎么可能|这还用问|"
    r"明知故问|还用说吗|有什么好[^？?]{0,10}的|至于吗|"
    r"[？?]{2,}|[？?][！!。]|为什么[？?][^？?]{0,4}因为|"
    r"怎么办[？?][^？?]{0,4}(凉拌|没办法|还能怎么办)|"
    r"谁知道呢|天知道|鬼知道|我怎么知道")
_GENERIC_QUESTION_RE = re.compile(
    r"有人(知道|懂|会|在|吗)|谁知道|谁懂|有没有人|大家|各位|"
    r"群友们|兄弟们|姐妹们|求问|求助|请问一下|问一下大家|"
    r"anyone|anybody|does anyone", re.I)


# ── bot nicknames: config aliases + names learned from memory ─────
# The bot remembers what members call it (「星野梓の猫喵叫我喵莉/莉」)
# but the decision layer never read that memory, so shouting the
# learned name got silence.  Learned names are extracted from active
# memories and merged into alias matching automatically — no config
# edit needed when a new nickname sticks.  Multi-char names are
# strong aliases (plain substring); a single CJK char （莉） is a
# weak alias: it only counts as a summons with summon context
# （莉理理我 / 莉在吗 / 莉，…), never inside another word （茉莉/莉莉）.
BUILTIN_BOT_ALIASES = ("诺喵莉", "诺喵", "喵莉", "AyaSanKo", "aya",
                       "Aya", "机器人", "猫娘")

_NICKNAME_PATTERNS = (
    # X叫我喵莉/莉 · 管我叫喵莉 · 喊我喵莉 · 称呼我为喵莉
    re.compile(r"(?:管我叫|喊我|叫我|称呼我为?|称我为)"
               r"[「『\"'“]?\s*([^\s，。！？!?、；;：:「」『』\"'”]{1,16})"),
    # 我叫你喵莉 · 以后叫你喵莉 · 大家叫你喵莉
    re.compile(r"叫你[「『\"'“]?\s*([^\s，。！？!?、；;：:「」『』\"'”]{1,16})"),
    # 你的昵称/外号/小名是喵莉 · 诺喵莉的昵称是喵莉
    re.compile(r"(?:你的|诺喵莉的|机器人的|猫娘的)(?:昵称|外号|小名|别名)"
               r"(?:是|叫|为)?[「『\"'“]?\s*"
               r"([^\s，。！？!?、；;：:「」『』\"'”]{1,16})"),
)
_NICKNAME_STOP = {
    "什么", "名字", "一声", "一下", "我", "你", "她", "他", "它",
    "机器人", "猫娘", "诺喵莉", "诺喵", "了", "的", "吧", "呀",
    "啊", "呢", "吗", "好吗", "可以吗", "行吗",
}
_NICKNAME_TRAIL = re.compile(
    r"(了|吧|呀|啊|呢|吗|好吗|可以吗|行吗|就行|就好|就可以)+$")


def _clean_nickname_candidate(raw: str) -> list:
    """One captured blob -> nickname candidates.  「喵莉/莉」 splits
    into both; trailing particles and stopwords are dropped."""
    out = []
    for part in re.split(r"[/／、，,或和与·・]+", str(raw or "")):
        name = part.strip("「」『』\"'“”‘’()（）[]【】@# ")
        name = _NICKNAME_TRAIL.sub("", name)
        # A capture that swallowed a verb phrase is not a name.
        if not name or len(name) > 6 or name in _NICKNAME_STOP:
            continue
        if re.search(r"[的了是是在有和跟被把让给对从到去来上下里中]"
                     r".{2,}$", name) and len(name) > 3:
            continue
        if name not in out:
            out.append(name)
    return out


def extract_bot_nicknames(texts) -> list:
    """Learned bot nicknames from memory texts, order-preserving.

    Only first-person / addressed-to-bot phrasings count （叫我X /
    叫你X / 你的昵称是X): 「大家都叫她小莉」is about someone else
    and must not turn 小莉 into a bot alias."""
    out = []
    for text in texts or ():
        for pat in _NICKNAME_PATTERNS:
            for m in pat.finditer(str(text or "")):
                for name in _clean_nickname_candidate(m.group(1)):
                    if name not in out:
                        out.append(name)
    return out


def split_aliases(aliases) -> tuple:
    """(strong, weak): weak = single CJK char, summon-context only."""
    strong, weak = [], []
    for a in aliases or ():
        a = str(a or "").strip()
        if not a:
            continue
        if len(a) == 1 and "\u4e00" <= a <= "\u9fff":
            if a not in weak:
                weak.append(a)
        elif a.lower() not in {s.lower() for s in strong}:
            strong.append(a)
    return strong, weak


def merge_bot_aliases(cfg_aliases=(), learned=()) -> tuple:
    """Effective (strong, weak) aliases: built-ins ∪ config ∪ memory.

    Built-ins always apply: the live config.json is preserved across
    auto-updates, so a nickname added only to the repo config would
    never reach the running bot."""
    return split_aliases(list(BUILTIN_BOT_ALIASES)
                         + list(cfg_aliases or ())
                         + list(learned or ()))


# Summon context after a weak (single-char) nickname: 莉理理我 /
# 莉在吗 / 莉出来 / 莉呢 / 莉？… — but not 莉莉 (a name) or 莉亚.
_WEAK_SUMMON_SUFFIX = re.compile(
    r"^(?:理理我|理我|在吗|在不在|在么|出来|回我|说话|听见|听得到|"
    r"醒醒|别睡|看看|帮我|救我|过来|呢|呀|啊|嘛|哦|喔|啦|"
    r"[？?！!~～…、，,：:\s]|$)")


def _weak_alias_summoned(text: str, weak: str) -> bool:
    """Single-char nickname counts only as a call, not inside a word:
    茉莉花 / 莉莉 / 小莉来了 never summon; 莉理理我 / 莉在吗 do."""
    for m in re.finditer(re.escape(weak), text):
        before = text[:m.start()]
        after = text[m.end():]
        # Preceded by a CJK char -> part of a longer word/name
        # （茉莉、小莉、玛莉）, unless that char is itself a call
        # particle boundary handled by punctuation above.
        if before and "\u4e00" <= before[-1] <= "\u9fff":
            continue
        if _WEAK_SUMMON_SUFFIX.match(after):
            return True
    return False


def alias_summon(content: str, aliases=(), weak_aliases=()):
    """(summoned, matched_alias): strong substring or weak-context."""
    text = str(content or "")
    low = text.lower()
    for a in aliases or ():
        if a and str(a).lower() in low:
            return True, str(a)
    for a in weak_aliases or ():
        if a and _weak_alias_summoned(text, str(a)):
            return True, str(a)
    return False, ""


def bot_alias_context_line(aliases=(), weak_aliases=()) -> str:
    """One line for the judge context: these names all mean the bot,
    so the decision model knows a learned nickname is a summons."""
    names = [str(a) for a in (aliases or ()) if a] + \
            [str(a) for a in (weak_aliases or ()) if a]
    if not names:
        return ""
    return ("（群里叫" + "/".join(names)
            + "都是在叫你，听到这些称呼就是对你说话）")


def classify_question_target(content: str, aliases=(),
                             mentions_bot: bool = False,
                             weak_aliases=()) -> str:
    """Addressing of a group message: 'directed' (@bot / alias call),
    'generic' (泛指提问: 有人知道吗…), 'question' (plain question,
    no explicit addressee), or 'chat'."""
    text = str(content or "")
    if mentions_bot or alias_summon(text, aliases, weak_aliases)[0]:
        return "directed"
    if not _QUESTION_RE.search(text):
        return "chat"
    if _RHETORICAL_RE.search(text):
        return "rhetorical"
    if _GENERIC_QUESTION_RE.search(text):
        return "generic"
    return "question"


def scenario_threshold(base: float, scenario: str, cfg: dict) -> float:
    """Per-scene threshold = base + config offset, clamped [0.05,0.95].
    Directed questions are cheap to miss-answer, so low; idle chat
    and generic questions cost more when barged into, so high."""
    offsets = {
        "directed": float(cfg.get("decision_offset_directed", -0.10)),
        "question": float(cfg.get("decision_offset_question", 0.0)),
        "generic": float(cfg.get("decision_offset_generic", 0.25)),
        "chat": float(cfg.get("decision_offset_chat", 0.15)),
        "rhetorical": float(cfg.get("decision_offset_rhetorical", 0.35)),
    }
    return max(0.05, min(0.95, base + offsets.get(scenario, 0.0)))


def _bigrams(text: str) -> set:
    t = "".join(str(text or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)} or ({t} if t else set())


def already_answered(record: dict, recent: list, cfg: dict,
                     now: Optional[float] = None) -> Optional[dict]:
    """Someone else already replied to this message before the bot
    decided?  ``recent`` entries: dicts with ts/chat_id/sender_openid/
    content_display/mentions_others/is_bot (daemon _recent shape,
    already flattened).  Strong pointer (mentions the original
    sender, or quotes their label) -> hard skip; weak topical
    overlap within the window -> threshold penalty.  Returns
    {strength, by, text} or None."""
    if not cfg.get("decision_already_answered_enabled", True):
        return None
    window = float(cfg.get("decision_already_answered_window_seconds", 180))
    recv = float(record.get("_recv_ts") or 0)
    sender = str(record.get("user_openid") or "")
    label = str(record.get("sender_label_clean")
                or record.get("sender_label") or "").strip()
    chat = str(record.get("group_openid") or "")
    cur_bg = _bigrams(str(record.get("content_display") or ""))
    weak = None
    for entry in recent:
        ts = float(entry.get("ts") or 0)
        if recv and not (recv < ts <= recv + window):
            continue
        if chat and str(entry.get("chat_id") or "") != chat:
            continue
        other = str(entry.get("sender_openid") or "")
        if not other or other == sender or entry.get("is_bot"):
            continue
        text = str(entry.get("content_display") or "")
        if not text:
            continue
        mentioned = {str(m.get("openid") or "")
                     for m in (entry.get("mentions_others") or [])
                     if isinstance(m, dict)}
        if sender and sender in mentioned:
            return {"strength": "strong", "by": other, "text": text[:80]}
        if label and ("@" + label) in text:
            return {"strength": "strong", "by": other, "text": text[:80]}
        bg = _bigrams(text)
        overlap = len(cur_bg & bg) / max(1, len(cur_bg | bg))
        if overlap >= 0.15:
            weak = {"strength": "weak", "by": other,
                    "text": text[:80], "overlap": round(overlap, 3)}
    return weak

def assess_social(content: str, aliases=(), mentions_bot: bool = False,
                  mentions_others: bool = False, recent: list = (),
                  cfg: dict = None, now: Optional[float] = None,
                  weak_aliases=()) -> dict:
    """Social gate first: is this calling me / asking me / needing
    me?  Content being fun to answer must not override a missing
    social basis.  Returns {scenario, social, penalty, reason}
    where social is directed|needed|weak|none and penalty is added
    on top of the scenario bucket threshold.

    directed: @bot / alias call.  needed: a plain question right
    after the bot spoke (follow-up to its own message).
    weak: generic help-seeking (有人知道吗 — needs *someone*, not
    specifically the bot) or a plain question with no addressee.
    none: idle chat, rhetorical questions, talk aimed at others.
    """
    cfg = cfg or {}
    scenario = classify_question_target(content, aliases, mentions_bot,
                                        weak_aliases)
    if scenario == "directed":
        return {"scenario": scenario, "social": "directed",
                "penalty": 0.0, "reason": "called_bot"}
    if mentions_others:
        return {"scenario": scenario, "social": "none",
                "penalty": float(cfg.get(
                    "decision_social_none_penalty", 0.20)),
                "reason": "aimed_at_others"}
    if scenario == "question":
        # Follow-up: bot spoke recently in this chat -> the
        # question plausibly continues with the bot.
        window = float(cfg.get(
            "decision_followup_window_seconds", 300))
        ts_now = float(now if now is not None else 0) or None
        for entry in reversed(list(recent or ())):
            if not entry.get("is_bot"):
                continue
            ets = float(entry.get("ts") or 0)
            if ts_now is None or not ets or ts_now - ets <= window:
                return {"scenario": scenario, "social": "needed",
                        "penalty": float(cfg.get(
                            "decision_followup_offset", -0.05)),
                        "reason": "followup_after_bot"}
            break
        return {"scenario": scenario, "social": "weak",
                "penalty": float(cfg.get(
                    "decision_social_weak_penalty", 0.10)),
                "reason": "question_no_addressee"}
    if scenario == "generic":
        return {"scenario": scenario, "social": "weak",
                "penalty": float(cfg.get(
                    "decision_social_weak_penalty", 0.10)),
                "reason": "generic_help_seeking"}
    return {"scenario": scenario, "social": "none",
            "penalty": float(cfg.get(
                "decision_social_none_penalty", 0.20)),
            "reason": "rhetorical" if scenario == "rhetorical"
            else "idle_chat"}


def effective_threshold(base: float, social: dict, cfg: dict) -> float:
    """Bucket threshold + social-gate penalty, clamped [0.05, 0.95].
    Social basis missing -> bar rises above what interesting
    content alone can clear."""
    thr = scenario_threshold(base, social.get("scenario", "chat"), cfg)
    return max(0.05, min(0.95, thr + float(social.get("penalty") or 0)))


def annotate_context(items: list, cfg: dict = None) -> list:
    """Tag each context message [已有人接] / [无人接] for the judge.

    An item counts as answered when a later message within the
    window, from someone else (bot included), @s its sender,
    quotes their @label, or overlaps it topically (bigram
    Jaccard >= 0.15) — same signals as already_answered, computed
    by the gateway so the model does not have to infer closure.
    Items: dicts with ts/sender_openid/sender_label_clean/is_bot/
    mentions_others/content_display.  Returns copies with
    state_label + answered_by added; input untouched.
    """
    cfg = cfg or {}
    window = float(cfg.get(
        "decision_already_answered_window_seconds", 180))
    out = [dict(it) for it in (items or ())]
    for i, item in enumerate(out):
        label, by = "[无人接]", ""
        sender = str(item.get("sender_openid") or "")
        nick = str(item.get("sender_label_clean")
                   or item.get("sender_label") or "").strip()
        its = float(item.get("ts") or 0)
        cur_bg = _bigrams(str(item.get("content_display") or ""))
        for later in out[i + 1:]:
            lts = float(later.get("ts") or 0)
            if its and lts and not (its < lts <= its + window):
                if lts > its + window:
                    break
                continue
            other = str(later.get("sender_openid") or "")
            if not later.get("is_bot") and other and other == sender:
                continue  # sender's own follow-up is not an answer
            text = str(later.get("content_display") or "")
            if not text:
                continue
            mentioned = {str(m.get("openid") or "")
                         for m in (later.get("mentions_others") or [])
                         if isinstance(m, dict)}
            bg = _bigrams(text)
            overlap = len(cur_bg & bg) / max(1, len(cur_bg | bg))
            if (sender and sender in mentioned) or \
                    (nick and ("@" + nick) in text) or overlap >= 0.15:
                label = "[已有人接]"
                by = str(later.get("sender_label_clean")
                         or later.get("sender_label") or other)
                break
        item["state_label"] = label
        item["answered_by"] = by
    return out


class SilenceStreak:
    """Consecutive-skip counter per chat (anti-纠缠): after N
    judged skips in a row on the same topic/chat, the bar rises
    temporarily so the bot does not suddenly barge into a thread
    it has been ignoring.  @/alias summons break through and
    reset; a reply resets; stale streaks expire."""

    def __init__(self):
        self._data = {}  # chat -> {count, last_ts}

    def penalty(self, chat: str, cfg: dict, directed: bool = False,
                now: Optional[float] = None) -> float:
        if directed or not cfg.get(
                "decision_silence_streak_enabled", True):
            return 0.0
        entry = self._data.get(str(chat or ""))
        if not entry:
            return 0.0
        reset = float(cfg.get(
            "decision_silence_streak_reset_seconds", 600))
        if now is not None and now - entry["last_ts"] > reset:
            self._data.pop(str(chat or ""), None)
            return 0.0
        need = int(cfg.get("decision_silence_streak_after", 3))
        if entry["count"] >= need:
            return float(cfg.get(
                "decision_silence_streak_penalty", 0.10))
        return 0.0

    def count(self, chat: str) -> int:
        return int((self._data.get(str(chat or "")) or {})
                   .get("count") or 0)

    def record(self, chat: str, action: str,
               now: Optional[float] = None) -> int:
        key = str(chat or "")
        if action == "reply":
            self._data.pop(key, None)
            return 0
        entry = self._data.setdefault(key, {"count": 0, "last_ts": 0})
        entry["count"] += 1
        entry["last_ts"] = float(now or 0)
        return entry["count"]

    def reset(self, chat: str) -> None:
        self._data.pop(str(chat or ""), None)



def decide_prob(prob: float, threshold: float, cfg: dict,
                stage: int = 1, stages_total: int = 1,
                decayed: bool = False,
                streak_penalty: float = 0.0) -> tuple:
    """Final (action, decision_path, reason) from a model prob.
    Uncertainty band [threshold, threshold+margin) defaults to
    silence — only clearly-high probs reply."""
    margin = float(cfg.get("decision_uncertain_margin", 0.10))
    if prob >= threshold + margin:
        path = ("stage1_high" if stage <= 1 else
                "stage2_resolved" if stage == 2 else "stage3_exhausted")
        return "reply", path, "model_reply"
    if prob >= threshold:
        return "skip", "uncertain_silence", "uncertain_band_silence"
    if streak_penalty and prob >= threshold - streak_penalty:
        # Would have cleared the bar without the silence-streak
        # raise: attribute the skip to the streak, not the model.
        return "skip", "silence_streak", "consecutive_silence_raise"
    if decayed:
        return "skip", "state_decay", "attention_decay"
    if stage >= stages_total and stages_total > 1:
        return "skip", "stage3_exhausted", "model_low_prob"
    return "skip", ("stage1_high" if stage <= 1 else "stage2_resolved"), \
        "model_low_prob"
