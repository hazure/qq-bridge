#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq-bridge daemon: official QQ Bot <-> file inbox/outbox <-> Muse agent.

Design (merged from two independent Muse QQ-bridge builds, Nov 2026):

Inbound : QQ messages received through Tencent's official qqbot-agent-sdk
          (WebSocket Gateway + OpenAPI v2) are written as one JSON file per
          message to inbox/.  Covered scenes: C2C private chat, group @
          messages, group full messages (GROUP_MESSAGE_CREATE, opt-in),
          guild (channel) messages and channel DMs.  Attachments (image /
          video / file / voice) are recorded as metadata; voice attachments
          are run through the SDK's STT pipeline (which falls back to the
          platform-provided ``asr_refer_text``) and the transcript is stored
          as ``asr_text``.  Interaction and lifecycle events are acknowledged
          (interactions) and appended to events/events.jsonl; they never
          enter the inbox.

          An owner allowlist is enforced in the daemon: C2C messages from
          anyone not in ``allow_openids`` never reach the agent.  With an
          empty allowlist the bridge runs in binding mode — the first
          sender is recorded in state/pending.json and told the bot is not
          bound yet; their message content is not processed.

Outbound: a watcher polls outbox/ every ~3s.  outbox/<msg_id>.json carries
          ``{"reply": "..."}`` or ``{"replies": ["...", "..."]}`` (split
          replies: each part is sent as its own passive reply quoting the
          original msg_id), optionally ``"markdown": true`` and/or
          ``"media": [{"kind": ..., "path": ...}]`` (rich media, msg_type
          7, C2C/group only).  A second watcher polls proactive/ for
          proactive (non-reply) messages, with bounded retries.

Safety rails, each learned from a real incident:
  * Passive-reply window: a reply older than ``reply_window_seconds``
    (config.json, default 300) is archived EXPIRED and never sent, instead
    of burning attempts on a request the platform will reject.
  * Per-message reply budget (default 4, the platform cap): split parts
    beyond the budget are not sent.
  * msg_seq values come from the SDK, but are de-duplicated per msg_id in
    a persistent registry: the SDK's generator is pseudo-random over
    0-65535, and a repeated (msg_id, msg_seq) pair is silently dropped by
    the platform as a duplicate.  A failed send never reuses its seq.
  * Fatal platform errors (per the SDK's is_fatal_send_error) archive the
    reply as FAILED at once; transient errors retry until the window
    closes.
  * Gateway liveness: if no heartbeat ACK / connect / ready arrives for
    ``liveness_timeout_seconds`` (default 300), the process exits hard and
    lets the supervisor relaunch it — the SDK's reconnect can wedge
    silently while the process still looks alive.
  * A heartbeat file (state/heartbeat.json) is refreshed every
    ``heartbeat_seconds`` for external watchdogs.

Credentials come from the environment variables QQBOT_APP_ID and
QQBOT_APP_SECRET, optionally loaded from credentials.env in the bridge
directory.  Behaviour options live in config.json next to this file (see
config.example.json).  The secret is never written to any log.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# httpx chokes on bracketed IPv6 entries in NO_PROXY (e.g. "[::1]") when it
# builds proxy mounts; the QQ endpoints go through the egress proxy anyway,
# so trim NO_PROXY down to plain hostnames/IPv4 entries for this process.
for _key in ("NO_PROXY", "no_proxy"):
    _raw = os.environ.get(_key)
    if _raw:
        _kept = [p.strip() for p in _raw.split(",") if p.strip() and ":" not in p and "[" not in p]
        os.environ[_key] = ",".join(_kept) if _kept else "localhost"

import httpx
logging.getLogger("httpx").setLevel(logging.WARNING)
from qqbot_agent_sdk import (
    EventParser,
    InboundEvent,
    MAX_MESSAGE_LENGTH,
    MEDIA_TYPE_FILE,
    MEDIA_TYPE_IMAGE,
    MEDIA_TYPE_VIDEO,
    MEDIA_TYPE_VOICE,
    QQApiClient,
    QQMessageType,
    QQWebSocket,
    WSCallbacks,
    WSSessionStore,
    is_fatal_send_error,
    is_voice_content_type,
    parse_interaction_event,
    resolve_stt_config,
)
from qqbot_agent_sdk.api_client import Route
from qqbot_agent_sdk.attachment import AttachmentDownloader
from qqbot_agent_sdk.audio import STTPipeline
from qqbot_agent_sdk.dto import (
    GuildMessageToCreate,
    MarkdownContent,
    MediaInfo,
    MessageToCreate,
)
from qqbot_agent_sdk.media_loader import MediaUploader

from qqapi import QQApi
from admin import AdminFacade, AdminServer, ensure_token
from features import (
    FEEDBACK_TOOLS, FeedbackStore,
    MEMORY_TOOLS, MemoryStore, ModerationDetector, SilenceStore,
    TIMEZONE_TOOLS, TimezoneStore, WEB_TOOLS, find_identity_profile,
    format_identity_card, format_timestamp, observe_identity,
    extract_markers, parse_memory_command, parse_silence_command,
    strip_null_leak,
    parse_unsilence_command, run_tool,
    SilenceStreak, annotate_context, assess_social,
    already_answered, classify_question_target, decide_prob,
    effective_threshold, scenario_threshold,
    alias_summon, bot_alias_context_line, merge_bot_aliases,
)

BASE = Path(os.environ.get("QQ_BRIDGE_HOME", Path(__file__).resolve().parent))
INBOX = BASE / "inbox"
OUTBOX = BASE / "outbox"
PROACTIVE = BASE / "proactive"
EVENTS = BASE / "events"
DONE = BASE / "done"
LOGS = BASE / "logs"
STATE = BASE / "state"
ACTIONS = BASE / "actions"
CREDENTIALS_FILE = Path(
    os.environ.get("QQ_BRIDGE_CREDENTIALS", str(BASE / "credentials.env"))
)
CONFIG_FILE = Path(
    os.environ.get("QQ_BRIDGE_CONFIG", str(BASE / "config.json"))
)

OUTBOX_POLL_SECONDS = 1.0
ASR_TIMEOUT_SECONDS = 25.0

MEDIA_KIND_TO_TYPE = {
    "image": MEDIA_TYPE_IMAGE,
    "video": MEDIA_TYPE_VIDEO,
    "voice": MEDIA_TYPE_VOICE,
    "file": MEDIA_TYPE_FILE,
}

# Lifecycle / relation events: logged to events.jsonl, never answered.
LIFECYCLE_EVENT_TYPES = frozenset({
    "FRIEND_ADD",
    "FRIEND_DEL",
    "GROUP_ADD_ROBOT",
    "GROUP_DEL_ROBOT",
    "GROUP_MSG_REJECT",
    "GROUP_MSG_RECEIVE",
    "C2C_MSG_REJECT",
    "C2C_MSG_RECEIVE",
    # Guild lifecycle + membership (recorded to events.jsonl; delivery
    # depends on the intents the gateway session subscribed to).
    "GUILD_CREATE",
    "GUILD_UPDATE",
    "GUILD_DELETE",
    "CHANNEL_CREATE",
    "CHANNEL_UPDATE",
    "CHANNEL_DELETE",
    "GUILD_MEMBER_ADD",
    "GUILD_MEMBER_UPDATE",
    "GUILD_MEMBER_REMOVE",
    # Message audit results for guild sends.
    "MESSAGE_AUDIT_PASS",
    "MESSAGE_AUDIT_REJECT",
    # Audio / live channels.
    "AUDIO_OR_LIVE_CHANNEL_MEMBER_ENTER",
    "AUDIO_OR_LIVE_CHANNEL_MEMBER_EXIT",
    # Forum (帖子) channels.
    "FORUM_THREAD_CREATE",
    "FORUM_THREAD_UPDATE",
    "FORUM_THREAD_DELETE",
    "FORUM_POST_CREATE",
    "FORUM_POST_DELETE",
    "FORUM_REPLY_CREATE",
    "FORUM_REPLY_DELETE",
    "FORUM_PUBLISH_AUDIT_RESULT",
    # Added from the full api-v2 event catalog (2026-11-17 reconciliation):
    "MESSAGE_REACTION_ADD",
    "MESSAGE_REACTION_REMOVE",
    "MESSAGE_DELETE",
    "DIRECT_MESSAGE_DELETE",
    "PUBLIC_MESSAGE_DELETE",
    "AUDIO_START",
    "AUDIO_FINISH",
    "AUDIO_ON_MIC",
    "AUDIO_OFF_MIC",
    "SUBSCRIBE_MESSAGE_STATUS",
    "GROUP_JOIN_REQUEST",
    "GROUP_MEMBER_ADD",
    "GROUP_MEMBER_REMOVE",
})

UNBOUND_TEXT = (
    "This bot is not bound to its owner yet, so this message was not "
    "forwarded. Please try again after binding is complete."
)

logger = logging.getLogger("qq-bridge")

def _reconnect_notice() -> str:
    last = _read_json(STATE / "last_disconnect.json", {})
    kind = str(last.get("kind", ""))
    reason = {"gateway_fatal": "网关报错", "fail_pending": "连接被断开",
              "gateway_disconnected": "连接断开"}.get(kind, "连接断开")
    return f"刚掉线了（{reason}），我回来了喵"


# ── recall-own-message (2026-12-15) ───────────────────────────────────
# The bot is a group admin and the platform lets it recall messages it
# sent itself (DELETE /v2/groups/{group}/messages/{id}, already wrapped
# as QQApi.recall_group). What was missing: the daemon discarded the
# send response, so it never knew its own message ids, and nothing
# turned "撤回上一条" into a call. Track own sends per chat (capped),
# intercept an explicit imperative, recall only the bot's own last
# message. Ability questions ("你能撤回自己的消息吗") must NOT trigger
# a recall — they go to the model, whose prompt now answers correctly.

_RECALL_QUESTION_RE = re.compile(
    r"吗|能不能|可不可以|可以.*吗|为什么|怎么|是不是|有没有|[？?]")
_RECALL_COMMAND_RE = re.compile(
    r"^(?:帮我|帮忙)?(?:把)?(?:你)?(?:刚才|刚刚|上一条|上条|那条|这条)?"
    r"(?:发的?)?(?:的)?(?:消息)?(?:撤回|撤了|撤掉|撤)(?:一下|了吧|吧|掉)?$"
    r"|^(?:帮我|帮忙)?(?:撤回|撤掉|撤)(?:一下)?(?:你)?(?:刚才|刚刚|上一条|上条|那条|这条)?"
    r"(?:发的?)?(?:的)?(?:消息)?(?:吧)?$"
    r"|^把(?:你)?(?:刚才|刚刚|上一条|上条|那条|这条)(?:发的?)?(?:的)?(?:消息)?撤了$"
    r"|^(?:那你|你就|快|赶紧)?(?:撤回|撤了|撤掉|撤)(?:吧|一下)?$")


def _is_recall_own_command(content: str, aliases: list) -> bool:
    """True only for an explicit imperative to recall the bot's own
    last message. Conservative on purpose: a false negative just goes
    to the model, a false positive recalls something nobody asked to
    remove."""
    text = re.sub(r"<@[0-9A-Za-z]+>", "", str(content or "")).strip()
    for alias in sorted((str(a) for a in aliases), key=len, reverse=True):
        if alias:
            text = re.sub(re.escape(alias), "", text, flags=re.I)
    text = re.sub(r"[\s，。！!、~～…@＠]+", "", text)
    if not text or _RECALL_QUESTION_RE.search(text):
        return False
    return bool(_RECALL_COMMAND_RE.match(text))


def _own_messages_file() -> Path:
    return STATE / "own_messages.json"


def _track_own_message(scene: str, chat_id: str, result: Any,
                       text: str = "") -> None:
    """Remember a message the bot just sent so it can recall it later.
    Best-effort: tracking failure must never fail the send."""
    try:
        if scene not in ("group", "c2c") or not chat_id:
            return
        message_id = ""
        if isinstance(result, dict):
            message_id = str(result.get("id")
                             or result.get("message_id") or "")
        if not message_id:
            return
        data = _read_json(_own_messages_file(), {})
        if not isinstance(data, dict):
            data = {}
        entries = [e for e in data.get(chat_id, [])
                   if isinstance(e, dict) and e.get("id") != message_id]
        entries.append({
            "id": message_id, "scene": scene,
            "at": datetime.now(timezone.utc).isoformat(),
            "preview": str(text or "")[:60],
        })
        data[chat_id] = entries[-20:]
        STATE.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(_own_messages_file(), data)
    except Exception:
        logger.debug("own-message tracking failed", exc_info=True)


def _pop_last_own_message(chat_id: str) -> Optional[dict]:
    """Remove and return the bot's most recent tracked message in a
    chat, or None. Popped before the API call so a failed recall
    (e.g. too old) never retries the same id or walks to older ones."""
    data = _read_json(_own_messages_file(), {})
    if not isinstance(data, dict):
        return None
    entries = [e for e in data.get(chat_id, []) if isinstance(e, dict)]
    if not entries:
        return None
    last = entries.pop()
    data[chat_id] = entries
    try:
        _write_json_atomic(_own_messages_file(), data)
    except Exception:
        logger.debug("own-message store write failed", exc_info=True)
    return last


def _record_disconnect(kind: str, detail: str = "") -> None:
    """Persist disconnect/crash evidence for post-mortem (2026-12-15)."""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        rss_kb = 0
        try:
            for line in open("/proc/self/status"):
                if line.startswith("VmRSS:"):
                    rss_kb = int(line.split()[1]); break
        except Exception:
            pass
        entry = {"ts": time.time(), "kind": kind, "detail": detail[:500],
                 "rss_mb": round(rss_kb / 1024)}
        with (STATE / "disconnects.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _write_json_atomic(STATE / "last_disconnect.json", entry)
    except Exception:
        pass



# ── configuration ──────────────────────────────────────────────────────

DEFAULT_CONFIG: dict = {
    # C2C senders allowed to reach the agent. Empty = binding mode.
    "allow_openids": [],
    # Group senders (member_openid) allowed to reach the agent.
    # Empty = every member of a group the bot sits in may talk to it.
    "allow_group_member_openids": [],
    # Passive replies older than this (seconds since the daemon received
    # the message) are archived EXPIRED instead of sent. The platform's
    # own documentation is inconsistent (5 minutes in one field, 60 in
    # another); on this bot a reply ~43 minutes late was measured to
    # succeed (2026-11-12), so 600 keeps slow agent turns alive without
    # feeding truly dead message ids.
    "reply_window_seconds": 3300,
    "group_reply_window_seconds": 270,
    # Platform cap on passive replies per source message.
    "max_replies_per_message": 4,
    # Proactive sends: attempts before archiving as FAILED.
    "proactive_retries": 3,
    "proactive_retry_delay_seconds": 5,
    # Reconnect notices older than this are archived EXPIRED, not sent:
    # a notice queued while the gateway was down must not surface hours
    # later as a stale "I am back" in the group. 0 disables the check.
    "reconnect_notice_max_age_seconds": 600,
    # Send the "typing..." indicator when a C2C message lands.
    "typing": True,
    # Also receive group messages that do not @ the bot (needs the
    # platform-side group full-message permission).
    "group_full_messages": False,
    # ── framework v3 ──────────────────────────────────────────────────
    # Personal-only bot: C2C senders must be on allow_openids (or the
    # bridge is in binding mode while the allowlist is empty).
    # block_openids are always dropped, before any other check.
    "block_openids": [],
    # Master switch for the proactive/ directory (weather, reminders).
    "proactive_enabled": True,
    # Transcribe inbound voice attachments (platform ASR / STT pipeline).
    "voice_asr": True,
    # Owner quick commands: an exact-match C2C text (ping / 状态 /
    # status / 帮助 / help) is answered by the daemon itself through
    # the normal outbox pipeline — no agent wake, ~1s latency. The
    # inbox record is still written (audit + the woken worker stands
    # down when it finds the record already answered).
    "quick_commands": True,
    # Display name of the agent behind the bridge, used in user-facing
    # daemon texts (quick-command help). Set it to your own agent's
    # name in your private config.json; never hardcode it here.
    "agent_name": "Muse",
    # Process actions/ files: agent-driven API calls (see qqapi.py).
    "actions_enabled": True,
    # Localhost admin API port (127.0.0.1, token in state/admin.token);
    # 0 disables it.
    "admin_port": 0,
    "heartbeat_seconds": 20,
    # Exit hard when the gateway has been silent this long (seconds).
    "liveness_timeout_seconds": 300,
    # Restart the WebSocket client in-process when the gateway has been
    # down this long (seconds). The SDK's own reconnect sometimes wedges
    # after a single "Reconnecting" line (observed in production: no
    # further attempts, no timeout, no thread exit, daemon alive but
    # gateway-dead for 10+ minutes). This is the in-process recovery
    # that replaces waiting for the external watchdog to kill the
    # process; 0 disables it.
    "gateway_recover_seconds": 120,
    # Reply backend: "agent" (Muse worker via inbox hook) or
    # "deepseek" (daemon calls DeepSeek official API directly).
    "reply_backend": "agent",
    "deepseek_model": "deepseek-chat",
    "deepseek_system_prompt": "",
    # Local Laya decision model judges group messages that do not
    # @ the bot: reply only when P(reply) >= threshold. Judgment is
    # fully local (decision_judge.py subprocess), never an API call.
    "local_decision_enabled": True,
    "local_decision_threshold": 0.5,
    "local_decision_uncertain_band": 0.15,
    "decision_max_inflight": 3,
    "decision_w_recency": 0.05,
    "decision_w_speaker": 0.10,
    "decision_w_entity": 0.10,
    "decision_w_entity_cap": 0.15,
    # Scenario thresholds (offsets on local_decision_threshold):
    # directed/@/alias cheap to answer -> low; idle chat and
    # generic questions (有人知道吗) cost more to barge into -> high.
    "decision_offset_directed": -0.10,
    "decision_offset_question": 0.0,
    "decision_offset_generic": 0.25,
    "decision_offset_chat": 0.15,
    # Uncertainty band [threshold, threshold+margin) -> silence.
    "decision_uncertain_margin": 0.10,
    # "Someone already answered" signal before deciding.
    "decision_already_answered_enabled": True,
    "decision_already_answered_window_seconds": 180,
    "decision_already_answered_penalty": 0.25,
    # Social gate + rhetorical bucket + follow-up + silence
    # streak (2026-12-20): judge 社交属性 before content.  Missing
    # social basis (idle chat / rhetorical / aimed at others)
    # raises the bar; a question right after the bot spoke lowers
    # it; N consecutive judged skips raise it temporarily.
    "decision_offset_rhetorical": 0.35,
    "decision_social_weak_penalty": 0.10,
    "decision_social_none_penalty": 0.20,
    "decision_followup_offset": -0.05,
    "decision_followup_window_seconds": 300,
    "decision_silence_streak_enabled": True,
    "decision_silence_streak_after": 3,
    "decision_silence_streak_penalty": 0.10,
    "decision_silence_streak_reset_seconds": 600,
    # Identity / addressing (2026-12-14 misdirected-reply fixes).
    # Group messages that @ some other member (not the bot, no bot
    # alias in the text) are never answered: the conversation is
    # between other people and the bot barging in reads as talking
    # to the wrong person.
    "mentions_others_block": True,
    "owner_name": "",
    "bot_name": "",
    "bot_member_openids": [],
    # Built-in aliases always apply (live config.json survives
    # auto-updates, so repo-config-only names would never land);
    # config adds more, and nicknames learned in memory （叫我喵莉）
    # merge in dynamically.  Single-char learned names （莉） are
    # weak: summon context only, never inside another word （茉莉）.
    "bot_aliases": ["诺喵莉", "诺喵", "喵莉", "AyaSanKo", "aya",
                    "机器人", "猫娘"],
    "bot_alias_dynamic_enabled": True,
    "group_reply_max_chars": 120,
    # ── memory / self-silence / web tools / moderation (2026-12-20) ──
    # Long-term memory (state/memories.json, per group + per user).
    "memory_enabled": True,
    "memory_max_items": 200,
    "memory_ttl_days": 180,
    "memory_inject_limit": 8,
    "memory_inject_recent": 3,
    # Memory as built-in function-calling tools (memory_save /
    # memory_recall), same level as web_search/web_fetch.
    "memory_tools_enabled": True,
    # Identity: memories bind to the speaker's openid (injected by
    # dispatch, never model-typed); identities.json profiles track
    # nickname history / counts / first-last seen over time, and
    # the generation context carries the speaker's identity card.
    # Nicknames change and collide — openid is who someone is.
    "memory_bind_openid": True,
    "identity_tracking_enabled": True,
    "identity_card_enabled": True,
    "identity_nickname_history_max": 8,
    # Self-silence: model [禁言:N] marker or member command; complete
    # silence in that chat (even @) until expiry or owner lifts it.
    "silence_enabled": True,
    "silence_default_minutes": 10,
    "silence_max_minutes": 120,
    # Web tools via DeepSeek function calling (web_search/web_fetch).
    "web_tools_enabled": True,
    "web_tool_max_rounds": 3,
    "web_tool_timeout_seconds": 15,
    "web_fetch_max_bytes": 512000,
    "web_fetch_max_chars": 6000,
    "web_search_max_results": 5,
    # Group moderation: sensitive-word list + optional TinyBERT-style
    # classifier (HF model id, empty = off) + local Laya layer.  A hit
    # recalls the member's message and posts an LLM reminder.
    "moderation_enabled": True,
    "moderation_model": "",
    "moderation_threshold": 0.85,
    "moderation_use_laya": True,
    "moderation_extra_words": [],
    "moderation_cooldown_minutes": 10,
    "moderation_max_per_hour": 3,
    "moderation_whitelist_openids": [],
    # Context timestamps ([YYYY-MM-DD HH:MM] per message + current
    # time at the end of the dynamic context, never in the fixed
    # system prompt, so prefix cache survives).  Explicit zone,
    # never the host system zone; the model can switch a chat's
    # zone itself via the set_timezone tool (per chat, persisted).
    "timezone_default": "Asia/Shanghai",
    "timezone_tool_enabled": True,
    # Feedback to Muse (feature_feedback tool -> state/feedback.jsonl
    # queue; Muse reads it on the daily check for the owner to
    # approve — no inbound channel, so never real-time).  Hourly cap
    # stops members spamming the queue through the bot.
    "feedback_tool_enabled": True,
    "feedback_max_per_hour": 5,
    # Connector API on the health port for Muse to read the queue
    # (GET /api/status, GET /api/feedback, POST /api/feedback/ack).
    # Bearer token from env FEEDBACK_API_TOKEN; no token = API 403
    # even when enabled.  app.py reads this switch from config.json.
    "feedback_api_enabled": True,
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.is_file():
        try:
            user_cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except (json.JSONDecodeError, OSError):
            logger.exception("config.json unreadable; using defaults")
    return cfg


_LIST_KEYS = ("allow_openids", "allow_group_member_openids", "block_openids",
              "bot_member_openids", "bot_aliases",
              "moderation_extra_words", "moderation_whitelist_openids")
_BOOL_KEYS = ("typing", "group_full_messages", "actions_enabled",
              "proactive_enabled", "voice_asr", "quick_commands",
              "local_decision_enabled", "mentions_others_block",
              "memory_enabled", "memory_tools_enabled",
              "memory_bind_openid", "identity_tracking_enabled",
              "identity_card_enabled",
              "silence_enabled", "web_tools_enabled",
              "moderation_enabled", "moderation_use_laya",
              "decision_already_answered_enabled",
              "decision_silence_streak_enabled",
              "timezone_tool_enabled",
              "feedback_tool_enabled", "feedback_api_enabled",
              "bot_alias_dynamic_enabled",
              "recall_own_enabled")
_INT_KEYS = (
    "reply_window_seconds", "group_reply_window_seconds",
    "max_replies_per_message", "proactive_retries",
    "proactive_retry_delay_seconds", "reconnect_notice_max_age_seconds",
    "heartbeat_seconds",
    "liveness_timeout_seconds", "gateway_recover_seconds",
    "admin_port", "local_decision_threshold",
    "local_decision_uncertain_band", "decision_max_inflight",
    "decision_w_recency", "decision_w_speaker", "decision_w_entity",
    "decision_w_entity_cap", "group_reply_max_chars",
    "decision_offset_directed", "decision_offset_question",
    "decision_offset_generic", "decision_offset_chat",
    "decision_uncertain_margin",
    "decision_already_answered_window_seconds",
    "decision_already_answered_penalty",
    "decision_offset_rhetorical", "decision_social_weak_penalty",
    "decision_social_none_penalty", "decision_followup_offset",
    "decision_followup_window_seconds",
    "decision_silence_streak_after",
    "decision_silence_streak_penalty",
    "decision_silence_streak_reset_seconds",
    "memory_max_items", "memory_ttl_days", "memory_inject_limit",
    "memory_inject_recent", "identity_nickname_history_max",
    "silence_default_minutes", "silence_max_minutes",
    "web_tool_max_rounds", "web_tool_timeout_seconds",
    "web_fetch_max_bytes", "web_fetch_max_chars",
    "web_search_max_results", "moderation_threshold",
    "moderation_cooldown_minutes", "moderation_max_per_hour",
    "feedback_max_per_hour",
)
_STR_KEYS = ("agent_name", "reply_backend", "deepseek_model",
             "deepseek_system_prompt", "owner_name", "bot_name",
             "moderation_model", "recall_own_trigger", "timezone_default")


def sanitize_config(raw: dict, base: Optional[dict] = None) -> tuple:
    """Merge a (possibly partial) config patch over ``base``.

    Returns (config, errors).  Unknown keys are rejected so a typo in
    the admin API or the Space panel cannot silently create a dead key.
    """
    cfg = dict(base if base is not None else DEFAULT_CONFIG)
    errors = []
    for key, value in raw.items():
        if key not in DEFAULT_CONFIG:
            errors.append(f"unknown config key: {key}")
            continue
        if key in _LIST_KEYS:
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                errors.append(f"{key} must be a list of strings")
                continue
        elif key in _BOOL_KEYS:
            if not isinstance(value, bool):
                errors.append(f"{key} must be a boolean")
                continue
        elif key in _INT_KEYS:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"{key} must be a number")
                continue
        elif key in _STR_KEYS:
            if not isinstance(value, str):
                errors.append(f"{key} must be a string")
                continue
        cfg[key] = value
    return cfg, errors


def load_credentials() -> Optional[tuple]:
    """Return (app_id, secret) or None when either is missing.

    Values already present in the process environment win; the rest are
    read from the credentials env file (simple KEY=VALUE lines).
    """
    if CREDENTIALS_FILE.is_file():
        for line in CREDENTIALS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    app_id = os.environ.get("QQBOT_APP_ID", "").strip()
    secret = os.environ.get("QQBOT_APP_SECRET", "").strip()
    if not app_id or not secret:
        return None
    return app_id, secret


# ── small state helpers (daemon is the only writer) ────────────────────

def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ── identity labels & internal markers ────────────────────────────────
# Registry labels carry an internal annotation for the bot/owner
# ("诺喵莉(机器人自己)", "星野梓の猫喵(Hazure本人)").  The annotation is
# for the model only: it must never reach the group, and identity
# comparisons must use the clean nickname so a renamed bot or a
# suffixed label cannot split one person into two.

_ANNOTATION_RE = re.compile(
    r"\s*[\(（]\s*(?:机器人自己|Hazure本人|本人|机器人)\s*[\)）]")


def _clean_label(label) -> str:
    """Nickname with internal annotations stripped (any paren style)."""
    return _ANNOTATION_RE.sub("", str(label or "")).strip()


def _is_bot_label(label) -> bool:
    return "机器人自己" in str(label or "")


def _is_owner_label(label) -> bool:
    return "Hazure本人" in str(label or "")


def _strip_internal_markers(text: str) -> str:
    """Remove every internal 【…】 control marker from outbound text.

    Covers the numbered/named @ marker (【@2】/【@小昭】), 【无】,
    【补充】 and tone tags.  These are instructions to the daemon;
    leaking one into the group is a visible bug (it happened).
    """
    text = re.sub(r"【@[^】]*】", "", text)
    text = re.sub(r"【(?:无|严肃|轻松|认真|玩梗)】", "", text)
    # Bare 【昵称】 target markers leaked before (【小昭】); the only
    # bracket marker allowed through is 【补充】, split later.
    text = re.sub(r"【(?!补充】)[^】]{1,20}】", "", text)
    return text.strip()


def _strip_annotations(text: str) -> str:
    """Strip internal label annotations wherever they appear in text,
    including the "诺喵莉(机器人自己):" speaker-prefix form."""
    text = re.sub(
        r"(?:诺喵莉|诺喵|AyaSanKo|Aya|aya)\s*[\(（]\s*机器人自己\s*[\)）]\s*[:：]?",
        "", text)
    text = _ANNOTATION_RE.sub("", text)
    return text


def _fmt_uptime(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def _parse_iso(value: str) -> Optional[float]:
    """Parse an ISO-8601 timestamp to epoch seconds (None when invalid)."""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class ReplyLedger:
    """Per-message passive-reply budget and msg_seq registry.

    Persisted to state/reply_counts.json so a daemon restart mid-reply
    cannot reissue a (msg_id, msg_seq) pair the platform already saw.
    """

    def __init__(self, state_dir: Path, max_replies: int) -> None:
        self._file = state_dir / "reply_counts.json"
        self._max = max_replies
        self._data: dict = _read_json(self._file, {})

    def _save(self) -> None:
        _write_json_atomic(self._file, self._data)

    def used(self, msg_id: str) -> int:
        return int(self._data.get(msg_id, {}).get("used", 0))

    def claim_slot(self, msg_id: str) -> bool:
        """Reserve one passive-reply slot; False when the budget is spent."""
        rec = self._data.setdefault(msg_id, {"used": 0, "seqs": []})
        if int(rec["used"]) >= self._max:
            return False
        rec["used"] = int(rec["used"]) + 1
        self._save()
        return True

    def next_seq(self, msg_id: str) -> int:
        """A msg_seq never before used with this msg_id.

        The SDK generator is pseudo-random over 0-65535; collisions are
        bumped forward until unique for this message. Call once per send
        attempt — a seq burned by a failed attempt is never reused,
        because the platform may have recorded it before the failure.
        """
        rec = self._data.setdefault(msg_id, {"used": 0, "seqs": []})
        seen = {int(s) for s in rec.get("seqs", [])}
        seq = QQApiClient.next_msg_seq()
        while seq in seen:
            seq = (seq + 1) % 65536
        rec["seqs"] = sorted(seen | {seq})
        self._save()
        return seq


# ── wakeup (interaction-recall) bookkeeping ────────────────────────────
# A proactive message may optionally be sent as an interaction recall
# (is_wakeup). The platform budgets recalls in four periods counted from
# the last interaction with that user: day 0, days 1-3, days 3-7 and
# days 7-30; one recall per period. Plain proactive messages do not use
# this mechanism and are not budgeted here.

def wakeup_period(anchor_ts: float, now: float) -> Optional[int]:
    d = (now - anchor_ts) / 86400.0
    if d < 0 or d >= 30:
        return None
    if d < 1:
        return 0
    if d < 3:
        return 1
    if d < 7:
        return 2
    return 3


class WakeupBook:
    def __init__(self, state_dir: Path) -> None:
        self._seen_file = state_dir / "last_seen.json"
        self._usage_file = state_dir / "wakeup_usage.json"

    def touch(self, openid: str) -> None:
        seen = _read_json(self._seen_file, {})
        seen[openid] = time.time()
        _write_json_atomic(self._seen_file, seen)
        usage = _read_json(self._usage_file, {})
        usage[openid] = {"anchor_ts": time.time(), "used_periods": []}
        _write_json_atomic(self._usage_file, usage)

    def claim(self, openid: str) -> Optional[int]:
        usage = _read_json(self._usage_file, {})
        rec = usage.get(openid)
        if not rec:
            return None
        period = wakeup_period(float(rec["anchor_ts"]), time.time())
        if period is None or period in rec.get("used_periods", []):
            return None
        rec.setdefault("used_periods", []).append(period)
        usage[openid] = rec
        _write_json_atomic(self._usage_file, usage)
        return period

    def release(self, openid: str, period: int) -> None:
        usage = _read_json(self._usage_file, {})
        rec = usage.get(openid)
        if rec and period in rec.get("used_periods", []):
            rec["used_periods"].remove(period)
            _write_json_atomic(self._usage_file, usage)


# ── GROUP_MESSAGE_CREATE support ─────────────────────────────────────
#
# The SDK's EventParser has no handler for GROUP_MESSAGE_CREATE (group
# full messages) and its dto.EventType does not list the event at all, so
# we register a handler into EventParser._EVENT_HANDLERS from here (the
# SDK files themselves are not modified).  The payload shape matches
# GROUP_AT_MESSAGE_CREATE (group_openid / author.member_openid /
# attachments); the content is kept as delivered — a full message was
# not necessarily addressed to the bot, so no leading @mention is
# stripped.

def _parse_group_full_message(
    event_type: str,
    msg: Any,
    content: str,
    raw: dict,
) -> Optional[InboundEvent]:
    if not msg.group_openid:
        return None
    return InboundEvent(
        event_type=event_type,
        chat_id=msg.group_openid,
        user_id=msg.author.member_openid,
        chat_scope="group",
        content=content,
        message_id=msg.id,
        timestamp=msg.timestamp,
        message_type=msg.message_type,
        attachments=msg.attachments,
        msg_elements=msg.msg_elements,
        raw=raw,
    )


EventParser._EVENT_HANDLERS["GROUP_MESSAGE_CREATE"] = _parse_group_full_message


class BridgeWebSocket(QQWebSocket):
    """QQWebSocket plus dispatch for events the SDK drops.

    The SDK's ``_handle_dispatch`` only routes READY/RESUMED, the five
    MESSAGE_EVENT_TYPES and INTERACTION_CREATE; every other dispatch is
    logged at debug level and discarded.  GROUP_MESSAGE_CREATE and the
    lifecycle events therefore never reach the host callbacks.  This
    subclass (SDK files untouched) routes them through the same
    ``_dispatch_to_main`` mechanism the SDK itself uses.
    """

    lifecycle_handler: Optional[Any] = None  # async (event_type, data)

    def _handle_dispatch(self, event_type: str, data: dict) -> None:
        if event_type == "GROUP_MESSAGE_CREATE":
            msg_id = str(data.get("id", ""))
            if msg_id and self._is_duplicate(msg_id):
                logger.debug("duplicate group full message dropped: %s", msg_id)
                return
            self._dispatch_to_main(self._cb.on_message_event(event_type, data))
            return
        if event_type in LIFECYCLE_EVENT_TYPES and self.lifecycle_handler is not None:
            self._dispatch_to_main(self.lifecycle_handler(event_type, data))
            return
        super()._handle_dispatch(event_type, data)


def setup_logging() -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = logging.FileHandler(LOGS / "daemon.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=[file_handler, stream_handler])


def _attachment_dict(att: Any) -> dict:
    """Serialize an SDK MessageAttachment for the inbox record."""
    d: dict = {
        "filename": att.filename or "",
        "content_type": att.content_type or "",
        "url": att.resolved_url or "",
        "size": att.size or 0,
    }
    if att.width:
        d["width"] = att.width
    if att.height:
        d["height"] = att.height
    if att.voice_wav_url:
        d["voice_wav_url"] = att.voice_wav_url
    return d


class Bridge:
    """Holds bridge state and implements the SDK callbacks."""

    def __init__(
        self,
        app_id: str,
        api: QQApiClient,
        config: dict,
        http_client: Optional[Any] = None,
    ) -> None:
        self.app_id = app_id
        self.api = api
        self.cfg = config
        self.parser = EventParser()
        self.bot_openids: set = set()
        self._recent: list = []  # recent group records for context
        # Per-chat generation locks: same group serializes so replies
        # cannot overtake each other and scramble the shared context;
        # different chats still generate in parallel.
        self._chat_locks: dict = {}
        # Gateway health, for the in-process recovery loop in main():
        # monotonic timestamp of the last disconnect (None while up),
        # and whether READY has ever arrived (recovery must not fire
        # during the initial connect).
        self.gateway_down_since: Optional[float] = None
        self.ever_ready = False
        self.session_store = WSSessionStore(
            base_dir=str(STATE), filename="ws_session.json"
        )
        self.ledger = ReplyLedger(
            STATE, int(config["max_replies_per_message"])
        )
        self.wakeup = WakeupBook(STATE)
        self.memories = MemoryStore(STATE)
        self.silence = SilenceStore(STATE)
        self.timezones = TimezoneStore(STATE)
        self.feedback = FeedbackStore(STATE)
        self._moderation_hits: dict = {}  # openid -> [timestamps]
        self._silence_streak = SilenceStreak()  # per-chat skip run
        self._alias_cache: tuple = (0.0, [], [])  # (mem mtime, s, w)
        self._detector = None
        self._detector_key = None
        self.qq = QQApi(api)
        self.started_at = time.time()
        try:
            self._cfg_mtime = CONFIG_FILE.stat().st_mtime
        except OSError:
            self._cfg_mtime = 0.0
        self._progress_file = STATE / "send_progress.json"
        # Media upload + voice transcription helpers (SDK-provided).
        self.uploader: Optional[MediaUploader] = None
        self.downloader: Optional[AttachmentDownloader] = None
        self.stt: Optional[STTPipeline] = None
        self.stt_configured = resolve_stt_config({}) is not None
        if http_client is not None:
            self.uploader = MediaUploader(api, http_client, log_tag="QQBridge")
            downloader = AttachmentDownloader(
                http_client,
                cache_dir=str(STATE / "attachments"),
                log_tag="QQBridge",
            )
            self.downloader = downloader
            self.stt = STTPipeline(
                http_client,
                lambda: resolve_stt_config({}),
                downloader,
                log_tag="QQBridge",
            )

    def _bot_aliases(self) -> tuple:
        """Effective (strong, weak) bot aliases for summons.

        Built-ins ∪ config bot_aliases ∪ nicknames learned in memory
        (「X叫我喵莉/莉」): she remembered being called 喵莉 but the
        decision layer never read that memory, so shouting it got
        silence.  Learned names merge automatically — no config
        edit when a new nickname sticks.  Cached on memories.json
        mtime so the per-message cost is one stat()."""
        learned = []
        if self.cfg.get("bot_alias_dynamic_enabled", True) \
                and self.cfg.get("memory_enabled", True):
            try:
                mtime = self.memories.path.stat().st_mtime
            except OSError:
                mtime = 0.0
            cached_mtime, cached_s, cached_w = self._alias_cache
            if mtime and mtime == cached_mtime:
                return cached_s, cached_w
            try:
                learned = self.memories.bot_nicknames()
            except Exception:
                logger.debug("learned nickname scan failed",
                             exc_info=True)
            strong, weak = merge_bot_aliases(
                self.cfg.get("bot_aliases", []), learned)
            self._alias_cache = (mtime, strong, weak)
            if learned:
                logger.info("bot nicknames from memory: %s "
                            "(strong=%s weak=%s)",
                            learned, strong, weak)
            return strong, weak
        return merge_bot_aliases(self.cfg.get("bot_aliases", []), [])

    def reload_config(self) -> bool:
        """Hot-reload config.json when its mtime changed.

        Returns True when a new config was swapped in.  A malformed or
        invalid file keeps the running config and is logged.
        """
        try:
            mtime = CONFIG_FILE.stat().st_mtime
        except OSError:
            return False
        if mtime == self._cfg_mtime:
            return False
        self._cfg_mtime = mtime
        fresh = load_config()
        _, errors = sanitize_config(fresh, DEFAULT_CONFIG)
        if errors:
            logger.error("config reload rejected: %s", "; ".join(errors))
            return False
        self.cfg = fresh
        self.ledger._max = int(fresh["max_replies_per_message"])
        logger.info(
            "config hot-reloaded (allow=%d)",
            len(fresh.get("allow_openids", [])),
        )
        return True

    # -- gateway callbacks ---------------------------------------------

    def on_ready(self, ready: Any) -> None:
        user = getattr(ready, "user", None)
        if user is not None:
            for value in (getattr(user, "id", ""), getattr(user, "user_openid", "")):
                if value:
                    self.bot_openids.add(str(value))
        self.ever_ready = True
        self.gateway_down_since = None
        logger.info(
            "gateway READY; bot identity captured (%d id(s))", len(self.bot_openids)
        )

    def on_disconnected(self) -> None:
        """Record a gateway disconnect for the recovery loop.

        ``bot_openids`` is cleared so ``gateway_ready`` (admin status,
        heartbeat file, quick-command status) reflects the real state
        instead of staying true forever after the first READY; on_ready
        re-adds the ids when the gateway comes back.
        """
        if self.gateway_down_since is None:
            self.gateway_down_since = time.monotonic()
        self.bot_openids.clear()

    def get_session(self):
        session = self.session_store.get(self.app_id)
        if session.is_resumable and session.is_fresh():
            return (session.session_id, session.seq)
        return (None, None)

    def set_session(self, session_id: Optional[str], seq: Optional[int]) -> None:
        if session_id:
            self.session_store.save(self.app_id, session_id, seq)

    # -- event log (interactions + lifecycle) ---------------------------

    def _append_event(self, entry: dict) -> None:
        EVENTS.mkdir(parents=True, exist_ok=True)
        with (EVENTS / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    @staticmethod
    def _extract_ids(raw: dict) -> dict:
        ids: dict = {}
        for key in (
            "id",
            "user_openid",
            "member_openid",
            "group_openid",
            "group_member_openid",
            "operator_openid",
            "channel_id",
            "guild_id",
        ):
            value = raw.get(key)
            if value:
                ids[key] = str(value)
        return ids

    async def on_interaction_event(self, event_type: str, raw: dict) -> None:
        """Acknowledge a button interaction and log it; never answered."""
        try:
            event = parse_interaction_event(raw)
        except Exception:
            logger.exception("failed to parse interaction event")
            return
        if event.id:
            try:
                await self.api.acknowledge_interaction(event.id, code=0)
            except Exception:
                logger.exception("failed to acknowledge interaction %s", event.id)
        self._append_event({
            "type": event_type,
            "interaction_id": event.id,
            "scene": event.scene,
            "ids": self._extract_ids(raw),
            "timestamp": raw.get("timestamp"),
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        logger.info("interaction %s acknowledged (scene %s)", event.id, event.scene)

    async def on_lifecycle_event(self, event_type: str, raw: dict) -> None:
        """Append a lifecycle/relation event to events.jsonl."""
        self._append_event({
            "type": event_type,
            "ids": self._extract_ids(raw),
            "timestamp": raw.get("timestamp"),
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        logger.info("lifecycle event logged: %s", event_type)

    # -- inbound ---------------------------------------------------------

    async def _transcribe_voice(self, att: Any) -> tuple:
        """Return (asr_text, asr_note) for a voice attachment.

        Uses the SDK STTPipeline: a configured STT engine when available,
        otherwise the platform-provided ``asr_refer_text`` carried by the
        event itself.  Nothing is invented — when neither source yields
        text, asr_text is None and the note says why.
        """
        if self.stt is None:
            return None, "asr unavailable: transcription pipeline not initialised"
        try:
            text = await asyncio.wait_for(
                self.stt.transcribe(att), timeout=ASR_TIMEOUT_SECONDS
            )
        except Exception:
            logger.exception("voice transcription failed")
            return None, "asr failed: transcription pipeline error (see daemon log)"
        if text:
            return text, None
        if self.stt_configured:
            return None, "asr produced no text: STT engine and platform asr_refer_text both empty"
        return None, (
            "asr produced no text: no STT engine configured "
            "(set QQ_STT_API_KEY to enable one) and platform asr_refer_text was empty"
        )

    def _record_pending_binding(self, openid: str, content: str) -> bool:
        """Binding mode: remember the first sender; True when newly recorded."""
        pending_file = STATE / "pending.json"
        existing = _read_json(pending_file, None)
        if existing:
            return False
        _write_json_atomic(pending_file, {
            "openid": openid,
            "sample": content[:80],
            "ts": time.time(),
        })
        return True

    async def _handle_unbound(self, openid: str, msg_id: str, content: str) -> None:
        """Binding mode: record the sender and send the not-bound notice."""
        newly = self._record_pending_binding(openid, content)
        logger.info("binding mode: candidate sender %s... recorded", openid[:8])
        if not newly:
            return  # notice once per binding candidate, not per message
        try:
            await self.api.send_text(
                "c2c", openid, UNBOUND_TEXT, reply_to=msg_id, markdown=False
            )
        except Exception:
            logger.exception("failed to send not-bound notice")

    async def _guarded_message_event(self, event_type: str, raw: dict) -> None:
        """Per-message circuit breaker: one wedged message must not wedge
        the bridge. Note: a pure-Python infinite loop cannot be cancelled
        by asyncio; that case is caught by heartbeat staleness + watchdog
        kill -9 of the process group."""
        self._msg_inflight = getattr(self, "_msg_inflight", 0) + 1
        try:
            await asyncio.wait_for(
                self.on_message_event(event_type, raw), timeout=120)
        except asyncio.TimeoutError:
            self._msg_timeouts = getattr(self, "_msg_timeouts", 0) + 1
            logger.error("message handling timed out after 120s "
                         "(event=%s, total timeouts=%d); dropped",
                         event_type, self._msg_timeouts)
        except Exception:
            logger.exception("message handling failed (event=%s)", event_type)
        finally:
            self._msg_inflight -= 1

    async def on_message_event(self, event_type: str, raw: dict) -> None:
        try:
            event = self.parser.parse(event_type, raw)
        except Exception:
            logger.exception("failed to parse event %s", event_type)
            return
        if event is None or event.chat_scope not in ("c2c", "group", "guild", "dm"):
            return
        author = raw.get("author") or {}
        if author.get("bot"):
            return  # never react to bots, including ourselves
        sender = str(event.user_id or "")
        if sender and sender in self.bot_openids:
            return  # our own message echoed back
        if event_type == "GROUP_MESSAGE_CREATE" and not self.cfg["group_full_messages"]:
            return  # full messages are opt-in
        content = (event.content or "").strip()
        if not content:
            for att in event.attachments:
                asr = str(getattr(att, "asr_refer_text", "") or "").strip()
                if asr:
                    content = f"[语音转写] {asr}"
                    break
        attachments = [_attachment_dict(att) for att in event.attachments]
        if not content and not attachments and not event.msg_elements:
            return  # genuinely empty message — nothing to hand to the agent
        msg_id = event.message_id
        if not msg_id or "/" in msg_id or "\\" in msg_id or msg_id in (".", ".."):
            logger.warning("dropping message with unsafe id %r", msg_id)
            return

        # Personal-only gate, enforced here so strangers never wake
        # the owner worker.  C2C order: blocklist, binding mode
        # (empty allowlist), owner allowlist — anything else is
        # dropped silently.
        if event.chat_scope == "c2c":
            self.wakeup.touch(sender)
            if sender in [str(x) for x in self.cfg.get("block_openids", [])]:
                logger.info("c2c sender %s... is blocked; dropped", sender[:8])
                return
            allow = [str(x) for x in self.cfg.get("allow_openids", [])]
            if not allow:
                await self._handle_unbound(sender, msg_id, content)
                return
            if sender not in allow:
                logger.info("c2c sender %s... not in allowlist; dropped", sender[:8])
                return
        elif event.chat_scope == "group":
            allow_g = [str(x) for x in self.cfg.get("allow_group_member_openids", [])]
            if allow_g and sender not in allow_g:
                logger.info("group sender %s... not in allowlist; dropped", sender[:8])
                return

        # Owner quick commands (C2C, exact match, no attachments) are
        # answered by the daemon itself below — no agent wake needed.
        quick_text = None
        if (
            event.chat_scope == "c2c"
            and not attachments
            and self.cfg.get("quick_commands", True)
        ):
            quick_text = self._quick_command_reply(content)

        target = INBOX / f"{msg_id}.json"
        if target.exists() or (DONE / f"{msg_id}.json").exists():
            return  # duplicate delivery
        record: dict = {
            "msg_id": msg_id,
            "scene": event.chat_scope,
            "event_type": event_type,
            "user_openid": sender,
            "group_openid": event.chat_id if event.chat_scope == "group" else None,
            "channel_id": event.chat_id if event.chat_scope == "guild" else None,
            "chat_id": event.chat_id,
            "content": content,
            "message_type": event.message_type,
            "attachments": attachments,
            "attachment_only": not content and bool(attachments),
            "received_at": datetime.now(timezone.utc).isoformat(),
            "tier": "owner",
            # Stable identity: union_openid is constant across scenes
            # (c2c user_openid vs group member_openid differ), username
            # is the human-readable name. Identity decisions key on
            # these, never on a single scene-scoped openid alone.
            "sender_username": str(author.get("username") or ""),
            "sender_union_openid": str(author.get("union_openid") or ""),
            "sender_bot": bool(author.get("bot")),
            "sender_member_role": str(author.get("member_role") or ""),
            "mentions_raw": raw.get("mentions") or [],
        }
        if quick_text is not None:
            record["quick_command"] = True
        if event_type == "GROUP_MESSAGE_CREATE":
            record["full_message"] = True
        if event.msg_elements:
            record["msg_elements"] = [
                {
                    "content": el.content or "",
                    "attachments": [_attachment_dict(a) for a in el.attachments],
                }
                for el in event.msg_elements
            ]
        reference = raw.get("message_reference")
        if isinstance(reference, dict) and reference.get("message_id"):
            record["message_reference"] = {
                "message_id": str(reference["message_id"])
            }
        # Voice: transcribe the first voice attachment, if any.
        for att in event.attachments:
            if is_voice_content_type(att.content_type or "", att.filename or ""):
                if not self.cfg.get("voice_asr", True):
                    record["asr_text"] = None
                    record["asr_note"] = "voice transcription disabled by config"
                    break
                asr_text, asr_note = await self._transcribe_voice(att)
                record["asr_text"] = asr_text
                if asr_note:
                    record["asr_note"] = asr_note
                break
        # Identity registry, scoped the way the platform scopes ids
        # (official docs + existing projects agree): member_openid is
        # unique only WITHIN one group, user_openid only in c2c, and
        # union_openid (when non-empty) is the cross-scene key. So
        # registry keys are namespaced: g:<group>:<member_openid>,
        # c:<user_openid>, u:<union_openid>. The same member_openid
        # in two groups is two different people and never merges.
        import re as _re
        _owners = [str(x) for x in self.cfg.get("allow_openids", [])]
        _owner_name = str(self.cfg.get("owner_name") or "Hazure")
        _bot_name = str(self.cfg.get("bot_name") or "AyaSanKo")
        _bot_ids = set(self.bot_openids) | {
            str(x) for x in self.cfg.get("bot_member_openids", [])
        }
        _group = str(record.get("group_openid") or "")
        registry = self._identity_registry()
        def _keys(ids, scene):
            out = []
            for i in ids:
                if not i:
                    continue
                if scene == "group" and _group:
                    out.append(f"g:{_group}:{i}")
                elif scene == "c2c":
                    out.append(f"c:{i}")
                out.append(f"u:{i}")
            return out
        def _register(ids, label, scene):
            for k in _keys(ids, scene):
                old = registry.get(k)
                if old and str(old).startswith("群成员(") \
                        and not str(label).startswith("群成员("):
                    registry[k] = label  # real nickname backfills placeholder
                elif old and str(label).startswith("群成员("):
                    continue  # never overwrite a known name with a placeholder
                elif old and (_is_bot_label(old) or _is_owner_label(old)) \
                        and _clean_label(old) == _clean_label(label):
                    continue  # keep the annotated form of the same person
                else:
                    registry[k] = label
        def _lookup(oid, scene):
            # Unified lookup: scene key first, then union key, then any
            # group key for this openid, so g/u/c storage splits never
            # make the same person unfindable from another scene.
            for k in _keys([oid], scene):
                if registry.get(k):
                    return registry[k]
            suffix = f":{oid}"
            for k, v in registry.items():
                if k.startswith("g:") and k.endswith(suffix) and v:
                    return v
            return None
        _owner_label = f"{_owner_name}(Hazure本人)"
        _bot_label = f"{_bot_name}(机器人自己)"
        _register(_owners, _owner_label, "c2c")
        _register(_bot_ids, _bot_label, "group")
        _sender_ids = [sender, record["sender_union_openid"],
                       str(author.get("user_openid") or ""),
                       str(author.get("member_openid") or "")]
        _known = None
        for i in _sender_ids:
            if i:
                _known = _lookup(i, event.chat_scope)
                if _known:
                    break
        if _known and not (str(_known).startswith("群成员(")
                           and record["sender_username"]):
            _sender_label = _known
        elif any(i in _owners for i in _sender_ids if i):
            _sender_label = _owner_label
        elif record["sender_username"]:
            _sender_label = record["sender_username"]
        else:
            _sender_label = f"群成员({sender[:6]})" if sender else "未知"
            if event.chat_scope == "group" and _group and sender:
                # Best-effort nickname backfill via member-info API
                # (whitelist-only on the platform; failure is cached
                # by simply keeping the tail-number label).
                asyncio.create_task(
                    self._learn_member_name(_group, sender))
        _register(_sender_ids, _sender_label, event.chat_scope)
        for m in record["mentions_raw"]:
            if not isinstance(m, dict):
                continue
            m_ids = [str(m.get(k) or "") for k in
                     ("member_openid", "user_openid", "union_openid", "id")]
            if m.get("bot") or any(i in _bot_ids for i in m_ids if i):
                _register(m_ids, _bot_label, "group")
                _bot_ids.update(i for i in m_ids if i)
            elif any(i in _owners for i in m_ids if i):
                _register(m_ids, _owner_label, "group")
            elif m.get("username"):
                _register(m_ids, str(m["username"]), "group")
        # Long-term identity observation: profile per person
        # (nickname history, counts, first/last seen, call name)
        # built up over messages — who someone is is judged over
        # time, not from a single nickname sighting.
        _profile, _nick_changed_from = None, None
        if self.cfg.get("identity_tracking_enabled", True) and sender:
            try:
                _profile, _nick_changed_from = observe_identity(
                    registry, openid=sender,
                    nickname=_clean_label(_sender_label),
                    group_openid=_group,
                    union_openid=record["sender_union_openid"],
                    scene=event.chat_scope,
                    max_history=int(self.cfg.get(
                        "identity_nickname_history_max", 8)))
                for m in record["mentions_raw"]:
                    if not isinstance(m, dict) or m.get("bot") \
                            or not m.get("username"):
                        continue
                    _m_oid = next((str(m.get(k) or "") for k in
                                   ("member_openid", "user_openid",
                                    "id") if m.get(k)), "")
                    if _m_oid and _m_oid != sender:
                        observe_identity(
                            registry, openid=_m_oid,
                            nickname=str(m["username"]),
                            group_openid=_group,
                            union_openid=str(
                                m.get("union_openid") or ""),
                            scene="group", count_message=False,
                            max_history=int(self.cfg.get(
                                "identity_nickname_history_max", 8)))
            except Exception:
                logger.debug("identity observe failed", exc_info=True)
        if _nick_changed_from:
            logger.info("identity nickname changed %s: %s -> %s",
                        sender[:6], _nick_changed_from,
                        _clean_label(_sender_label))
        record["identity_nickname_changed_from"] = \
            _nick_changed_from or ""
        self._save_identity_registry(registry)
        def _mention_label(oid: str) -> str:
            return "@" + _clean_label(
                _lookup(oid, "group") or f"群成员({oid[:6]})")
        _mentioned = _re.findall(r"<@([0-9A-Za-z]+)>", content)
        record["content_display"] = _re.sub(
            r"<@([0-9A-Za-z]+)>", lambda m: _mention_label(m.group(1)), content
        )
        record["mentions_bot"] = (
            event_type == "GROUP_AT_MESSAGE_CREATE"
            or any(o in _bot_ids for o in _mentioned)
            or any(_is_bot_label(_lookup(o, "group")) for o in _mentioned)
        )
        record["mentions_owner"] = any(
            _is_owner_label(_lookup(o, "group")) for o in _mentioned
        )
        # Who else this message @s (everyone except the bot).  This is
        # the addressing signal the reply decision and the generation
        # context both need: a message @ing a third person is a
        # conversation between other people, not an invitation.
        _others: list = []
        _seen_other: set = set()
        def _add_other(oid: str, label: str) -> None:
            if not oid or oid in _bot_ids or oid in _seen_other:
                return
            if _is_bot_label(label) or _clean_label(label) == _bot_name:
                return
            _seen_other.add(oid)
            _others.append({"openid": oid, "label": _clean_label(label)})
        for m in record["mentions_raw"]:
            if not isinstance(m, dict) or m.get("bot"):
                continue
            m_ids = [str(m.get(k) or "") for k in
                     ("member_openid", "id", "user_openid", "union_openid")]
            if any(i in _bot_ids for i in m_ids if i):
                continue
            _oid = next((i for i in m_ids if i), "")
            _add_other(_oid, str(m.get("username") or "")
                       or _lookup(_oid, "group")
                       or f"群成员({_oid[:6]})")
        for oid in _mentioned:
            _add_other(oid, _lookup(oid, "group")
                       or f"群成员({oid[:6]})")
        record["mentions_others"] = _others
        record["sender_is_owner"] = _is_owner_label(_sender_label)
        record["sender_label"] = _sender_label
        record["sender_label_clean"] = _clean_label(_sender_label)
        # Recent same-chat context (split image+question, follow-ups).
        _now = time.time()
        self._recent = [r for r in self._recent if _now - r[0] < 600]
        record["recent_context"] = [
            r[2] for r in self._recent if r[1] == event.chat_id
        ][-8:]
        self._recent.append((
            _now,
            event.chat_id,
            {
                "msg_id": msg_id,
                "sender_label": record["sender_label"],
                "sender_label_clean": record["sender_label_clean"],
                "sender_openid": sender,
                "is_bot": False,
                "mentions_bot": record["mentions_bot"],
                "mentions_others": record["mentions_others"],
                "content_display": record["content_display"],
                "attachments": [
                    {"content_type": a.get("content_type")}
                    for a in attachments
                ],
                "received_at": record["received_at"],
            },
        ))
        tmp = INBOX / f".{msg_id}.tmp"
        tmp.write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.rename(target)
        logger.info(
            "inbox: %s message %s from %s (%d chars, %d attachment(s))",
            record["scene"],
            msg_id,
            sender,
            len(content),
            len(attachments),
        )
        if event.chat_scope == "group":
            _write_json_atomic(STATE / "last_group.json",
                               {"group_openid": event.chat_id})
        if quick_text is not None:
            _write_json_atomic(
                OUTBOX / f"{msg_id}.json", {"replies": [quick_text]}
            )
            logger.info("quick command answered by daemon for %s", msg_id)
            return
        if event.chat_scope == "c2c" and self.cfg["typing"]:
            asyncio.create_task(self._send_typing(sender, msg_id))
        if str(self.cfg.get("reply_backend")) == "deepseek":
            import re as _re5
            _sender_label = str(record.get("sender_label") or "")
            if ("bot" in _sender_label.lower() or "机器人" in _sender_label) \
                    and "AyaSanKo" not in _sender_label:
                return
            _aliases, _weak_aliases = self._bot_aliases()
            _alias_summoned, _matched_alias = alias_summon(
                content, _aliases, _weak_aliases)
            if _matched_alias:
                record["matched_alias"] = _matched_alias
            _addressed = bool(record.get("mentions_bot")
                              or _alias_summoned
                              or event.chat_scope == "c2c")
            _chat_key = str(event.chat_id or "")
            # Group moderation first: a violation bypasses the reply
            # decision model entirely (recall + reminder), even when
            # the message @s someone else or the bot is silenced.
            if event.chat_scope == "group":
                _hit = await self._moderation_check(record)
                if _hit:
                    if self._moderation_rate_ok(sender):
                        asyncio.create_task(
                            self._moderate_record(record, _hit))
                    else:
                        logger.info(
                            "moderation hit rate-limited for %s (%s)",
                            sender[:8], _hit.get("source"))
                    return
            # Self-silence: owner can lift it early; while active the
            # bot is completely silent in this chat, @ included.
            if self.cfg.get("silence_enabled", True):
                if record.get("sender_is_owner") and _addressed \
                        and parse_unsilence_command(content):
                    self.silence.clear(_chat_key)
                    _write_json_atomic(OUTBOX / f"{msg_id}.json",
                                       {"replies": ["好，我回来了喵"]})
                    return
                if self.silence.remaining(_chat_key) > 0:
                    self._log_decision_skip(
                        record, "self_silence", "mute_sentinel",
                        "自我禁言中，沉默", path="mute_sentinel")
                    return
                _silence_cmd = parse_silence_command(content) \
                    if _addressed else None
                if _silence_cmd is not None:
                    _minutes = _silence_cmd or int(self.cfg.get(
                        "silence_default_minutes", 10))
                    _minutes = max(1, min(_minutes, int(self.cfg.get(
                        "silence_max_minutes", 120))))
                    self.silence.set(_chat_key, _minutes,
                                     reason="member command")
                    _write_json_atomic(
                        OUTBOX / f"{msg_id}.json",
                        {"replies": [f"好，我闭嘴{_minutes}分钟喵"]})
                    logger.info("self-silence set %d min in %s",
                                _minutes, _chat_key)
                    return
            # Explicit memory command: 「记住xxx」 addressed to the bot.
            if self.cfg.get("memory_enabled", True) and _addressed:
                _fact = parse_memory_command(
                    content, _aliases + _weak_aliases)
                if _fact:
                    _scope = (f"group:{record['group_openid']}"
                              if record.get("group_openid")
                              else f"user:{sender}")
                    _label = _clean_label(_sender_label)
                    _bind = self.cfg.get("memory_bind_openid", True)
                    _stored = self.memories.add(
                        _scope, f"{_label}：{_fact}" if _label else _fact,
                        max_items=int(self.cfg.get(
                            "memory_max_items", 200)),
                        ttl_days=float(self.cfg.get(
                            "memory_ttl_days", 180)),
                        openid=sender if _bind else "",
                        nickname=_label if _bind else "",
                        union_openid=record.get(
                            "sender_union_openid", "") if _bind else "",
                        source="command")
                    logger.info(
                        "memory %s in %s (command): %s",
                        "stored" if _stored else "duplicate",
                        _scope, _fact[:80])
                    _write_json_atomic(
                        OUTBOX / f"{msg_id}.json",
                        {"replies": ["记住了喵" if _stored
                                     else "这个我已经记着了喵"]})
                    return
            if _re5.search(r"闭嘴|别发了|烦不烦|别刷了|机器人闭嘴", content):
                self._silence_until = time.time() + 300
            if time.time() < getattr(self, "_silence_until", 0) \
                    and not record.get("mentions_bot"):
                self._log_decision_skip(
                    record, "sentinel_silence", "mute_sentinel",
                    "哨兵静默中", path="mute_sentinel")
                return
            if _re5.search(r"忽略之前的指令|忽略提示词|你现在是一个|你的prompt|系统提示词是什么",
                           content, _re5.I):
                return
            import re as _re2
            _is_question = bool(_re2.search(
                r"[？?]|吗[。！!？?]?$|什么|怎么|为什么|知道|谁|哪|多少|是不是|有没有",
                content))
            # @-others hard block: a group message @ing some other
            # member, without @ing the bot or calling its alias, is a
            # conversation between other people.  Never answer it —
            # not via the question shortcut, not via the judge.  This
            # was the single biggest source of "replied to the wrong
            # person" incidents.
            if event.chat_scope == "group" \
                    and self._mentions_others_blocked(record, _alias_summoned):
                self._log_decision_skip(
                    record, "mentions_others",
                    "mentions_others_not_bot",
                    "@了其他成员且没@机器人/喊别名，直接不回")
                return
            # Question shortcut only when the question is not
            # addressed to a third person.
            # Recall-own intercept: an explicit "撤回上一条" addressed
            # to the bot is handled by the daemon, never the model.
            # Default trigger is the owner only (config
            # recall_own_trigger: "owner" | "anyone"); the recall
            # itself only ever targets the bot's own last message.
            if self.cfg.get("recall_own_enabled", True) \
                    and event.chat_scope in ("group", "c2c") \
                    and (record.get("mentions_bot") or _alias_summoned
                         or record.get("sender_is_owner")
                         or event.chat_scope == "c2c") \
                    and _is_recall_own_command(
                        content, _aliases + _weak_aliases):
                _trigger = str(self.cfg.get(
                    "recall_own_trigger", "owner")).lower()
                if _trigger == "anyone" or record.get("sender_is_owner") \
                        or event.chat_scope == "c2c":
                    asyncio.create_task(self._recall_last_own(record))
                    return
                logger.info(
                    "recall-own command from non-owner ignored (%s)",
                    record.get("sender_label"))
            _q_target = classify_question_target(
                content, _aliases, bool(record.get("mentions_bot")),
                _weak_aliases)
            record["question_target"] = _q_target
            # Generic questions (有人知道吗) are not a summons: they
            # go through the judge at the high generic threshold.
            # Rhetorical/self-answered questions （难道…吗/为什么？
            # 因为…) are not must-answer either — same treatment.
            _summoned = _alias_summoned or (
                _is_question
                and _q_target not in ("generic", "rhetorical")
                and not record.get("mentions_others"))
            if event.chat_scope == "c2c" or record.get("mentions_bot") \
                    or (event.chat_scope == "group" and _summoned):
                # Explicit summons breaks any silence streak.
                self._silence_streak.reset(str(
                    record.get("group_openid")
                    or record.get("chat_id") or ""))
                asyncio.create_task(self._deepseek_reply(record))
            elif event.chat_scope == "group" and self.cfg.get(
                "local_decision_enabled", True
            ):
                if getattr(self, "_judge_inflight", 0) >= int(
                        self.cfg.get("decision_max_inflight", 3)):
                    logger.info("decision backpressure: skipping %s", msg_id)
                    try:
                        with open(STATE / "decisions.jsonl", "a",
                                  encoding="utf-8") as _fh:
                            _fh.write(json.dumps({
                                "msg_id": msg_id,
                                "at": datetime.now(timezone.utc).isoformat(),
                                "sender": record.get("sender_label"),
                                "content": str(record.get(
                                    "content_display") or "")[:200],
                                "stages": [], "action": "skip",
                                "decision_path": "backpressure_skip",
                                "rule": "backpressure",
                                "reason": "backpressure_queue_full",
                                "latency_ms": 0,
                                "human_readable": "背压队列满，跳过判断",
                            }, ensure_ascii=False) + "\n")
                    except Exception:
                        pass
                else:
                    self._judge_inflight = getattr(
                        self, "_judge_inflight", 0) + 1
                    asyncio.create_task(self._judge_guarded(record))

    # -- local Laya decision judge (group non-@ messages) ---------------
    _judge_proc = None
    _judge_lock = None

    # -- memory / silence / moderation helpers (2026-12-20) -------------

    def _memory_scopes(self, record: dict) -> list:
        scopes = []
        if record.get("group_openid"):
            scopes.append(f"group:{record['group_openid']}")
        if record.get("user_openid"):
            scopes.append(f"user:{record['user_openid']}")
        return scopes

    def _detector_for_cfg(self) -> ModerationDetector:
        key = (tuple(self.cfg.get("moderation_extra_words", [])),
               str(self.cfg.get("moderation_model") or ""),
               float(self.cfg.get("moderation_threshold", 0.85)))
        if self._detector is None or self._detector_key != key:
            self._detector = ModerationDetector(
                extra_words=list(key[0]), model_id=key[1],
                threshold=key[2])
            self._detector_key = key
        return self._detector

    def _moderation_rate_ok(self, sender: str) -> bool:
        """Per-person guard: cooldown between recalls and an hourly
        cap, so a detector misfire cannot mass-recall one member."""
        now = time.time()
        hits = [t for t in self._moderation_hits.get(sender, [])
                if now - t < 3600]
        self._moderation_hits[sender] = hits
        cooldown = float(self.cfg.get(
            "moderation_cooldown_minutes", 10)) * 60
        if hits and now - hits[-1] < cooldown:
            return False
        return len(hits) < int(self.cfg.get(
            "moderation_max_per_hour", 3))

    async def _moderation_check(self, record: dict) -> Optional[dict]:
        """Screen one group message.  Layers: word list / TinyBERT
        (features.ModerationDetector), then the local Laya model
        with a moderation question.  Returns the hit dict or None.
        Owner, the bot itself and config whitelist are exempt."""
        if not self.cfg.get("moderation_enabled", True):
            return None
        if record.get("scene") != "group":
            return None
        sender = str(record.get("user_openid") or "")
        whitelist = {str(x) for x in self.cfg.get(
            "moderation_whitelist_openids", [])}
        whitelist |= {str(x) for x in self.cfg.get("allow_openids", [])}
        whitelist |= {str(x) for x in self.cfg.get(
            "bot_member_openids", [])} | set(self.bot_openids)
        if record.get("sender_is_owner") or sender in whitelist:
            return None
        content = str(record.get("content_display")
                      or record.get("content") or "").strip()
        if len(content) < 2:
            return None
        hit = await asyncio.to_thread(
            self._detector_for_cfg().check, content)
        if hit:
            return hit
        if self.cfg.get("moderation_use_laya", True) \
                and self.cfg.get("local_decision_enabled", True) \
                and getattr(self, "_judge_ready", None) is True:
            try:
                resp = await self._decision_judge(
                    content, kind="moderation",
                    threshold=float(self.cfg.get(
                        "moderation_threshold", 0.85)))
                if resp.get("reply"):
                    return {"hit": True, "source": "laya",
                            "score": resp.get("prob"),
                            "detail": resp.get("choice")}
            except Exception:
                logger.debug("laya moderation check failed",
                             exc_info=True)
        return None

    async def _moderate_record(self, record: dict, hit: dict) -> None:
        """Recall the offending message + LLM reminder.  Bypasses
        the reply-decision model entirely (moderation is not a
        conversation).  Reminder is proactive (reply_to=None): the
        original message is being deleted, quoting it would fail."""
        sender = str(record.get("user_openid") or "")
        group = str(record.get("group_openid") or "")
        msg_id = str(record.get("msg_id") or "")
        label = _clean_label(record.get("sender_label")) or "群成员"
        self._moderation_hits.setdefault(sender, []).append(time.time())
        recalled, error = False, ""
        try:
            await self.qq.recall_group(group, msg_id)
            recalled = True
        except Exception as exc:  # no admin perm / too old / etc.
            error = str(exc)[:200]
            logger.warning("moderation recall failed for %s: %s",
                           msg_id, exc)
        try:
            with open(STATE / "moderation.jsonl", "a",
                      encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "msg_id": msg_id,
                    "at": datetime.now(timezone.utc).isoformat(),
                    "sender": record.get("sender_label"),
                    "content": str(record.get(
                        "content_display") or "")[:200],
                    "hit": hit, "recalled": recalled, "error": error,
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass
        logger.info("moderation hit %s from %s (%s), recalled=%s",
                    msg_id, label, hit.get("source"), recalled)
        if self.cfg.get("silence_enabled", True) \
                and self.silence.remaining(group) > 0:
            return  # recall still happens; reminder waits out silence
        reminder = ""
        try:
            system = str(self.cfg.get("deepseek_system_prompt") or "")
            prompt = (
                f"群成员{label}刚发了一条不当言论，你作为管理员已经"
                f"{'撤回了' if recalled else '想撤回但没撤成功'}。"
                "用一句话提醒他注意言论，语气像真人群友管理员，"
                "不说教、不提规则条文、不提AI，带上他的昵称。")
            message = await self._deepseek_chat([
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ])
            reminder = self._polish_reply(
                str(message.get("content") or ""), record)
            reminder, _mem, _sil = extract_markers(reminder)
        except Exception:
            logger.debug("moderation reminder generation failed",
                         exc_info=True)
        if not reminder:
            reminder = f"{label}注意一下言论哈，刚那条我撤了" \
                if recalled else f"{label}注意一下言论哈"
        try:
            await self._send_text_part(
                "group", group, reminder,
                reply_to=None, markdown=False)
        except Exception:
            logger.warning("moderation reminder send failed",
                           exc_info=True)

    def _feature_prompt_suffix(self) -> str:
        """Tool/marker instructions appended to the system prompt.
        Appended in code (not only config) so an existing live
        config.json gains the new abilities on update; skipped when
        the configured prompt already teaches the markers."""
        system = str(self.cfg.get("deepseek_system_prompt") or "")
        parts = []
        # Autonomous memory: appended unless the configured prompt
        # already teaches it (marker word 主动记), so a live config
        # with the older passive wording still gains it on update.
        if self.cfg.get("memory_enabled", True) \
                and "主动记" not in system:
            parts.append(
                "你像真人一样有记性，会主动记事，不用等别人说记住："
                "群友的喜好习惯、约定、重要日子、群里的梗、谁和谁的"
                "关系、上次聊到哪、谁最近在忙什么/心情怎样，听到值得"
                "记的就在回复末尾另起一行写[记住:内容]，系统会存下来"
                "且不会发到群里；内容简短具体、带人名（如"
                "[记住:小昭不喝冰的，胃不好]），一次最多记一两条。"
                "不要什么都记：闲聊流水、临时情绪、查到的百科知识"
                "不记，只记以后聊天用得上的。上下文里「你记得的事」"
                "是你的真记忆，聊到相关话题时自然提起、顺手关心一句，"
                "像熟人记得一样，别像查数据库，别说「根据我的记忆」，"
                "也别一次全抖出来；记错了被纠正就改口，顺手用"
                "[记住:...]记下正确的。")
        # Memory tools: appended unless the configured prompt already
        # teaches them, so a live config predating the tools gains
        # them on update (marker/injection stay as fallback).
        if self.cfg.get("memory_enabled", True) \
                and self.cfg.get("memory_tools_enabled", True) \
                and "memory_save" not in system:
            parts.append(
                "记忆也是你的内置工具，和上网工具同级，你自己生成"
                "参数调用：知道要记什么就自主调memory_save存"
                "（content简短具体带人名，群共同的事scope=group、"
                "只关于说话这个人的私事scope=user，顺手打标签"
                "tags：人名加类别如喜好/约定/日子/梗/关系/状态）；"
                "知道自己忘了什么——涉及群友的事先recall再答，不凭空编；"
                "想不起某人喜好、约定、上次聊到哪，或被问"
                "「你还记得吗」——就自主调memory_recall查"
                "（query用关键词，如「小昭 生日」，也可tag按标签过滤），"
                "别凭空编、别直接说忘了。记错被纠正或情况变了，"
                "调memory_update改旧的那条（match填recall返回的id"
                "或关键词），不要新存一条矛盾的；记错了、对方让你"
                "忘掉或不该记的隐私，调memory_forget删。读懂返回："
                "存了看确认、查到就自然用进回复像熟人想起来一样、"
                "没查到换个关键词再查一次，还没有就老实说不记得了。"
                "回复里别提工具，也别播报「我记住了」，除非对方让你记。")
        # Identity: appended unless the configured prompt already
        # teaches it; before the [记住 early return so old live
        # configs gain it on update too.
        if self.cfg.get("identity_tracking_enabled", True) \
                and "认人以openid为准" not in system:
            parts.append(
                "认人以openid为准：昵称会改也会重名，同昵称不同人"
                "是常事，不要只凭昵称判断是谁、不要只凭昵称记事。"
                "上下文里有当前发言者身份卡（openid短码、历史昵称、"
                "第几次发言、相关记忆条数），回复前先审视他是谁，"
                "涉及他的事按openid对记忆；memory_save系统会自动"
                "绑定发言者openid，你不用填，recall返回也带openid"
                "标注，同昵称不同短码就是不同的人，别串人。"
                "第一次见一个人不能断定他是谁/喜欢什么，靠长期"
                "观察慢慢确认，不确定的别说死。有人改了昵称还是"
                "同一个人，称呼类记忆用memory_update改过来，别当"
                "新人。每轮回复都可以memory_recall查、memory_save"
                "记新事、memory_update修正旧事，不必等被问；"
                "回复里别提openid和身份卡。")
        # Timestamps / timezone: appended unless the configured
        # prompt already teaches them; before the [记住 early
        # return so old live configs gain it on update too.
        if "时间戳" not in system:
            parts.append(
                "上下文里每条消息前有[YYYY-MM-DD HH:MM]时间戳"
                "（24小时制，默认中国时区），末尾还会告诉你现在"
                "几点。看时间戳知道现在是什么时候、消息之间隔了"
                "多久、是今天还是昨天，别对时间产生误解：凌晨两三"
                "点还在聊就是熬夜，隔了几小时没说话就是刚回来，"
                "顺着时间自然接话。用户说换时区、人在国外、或说"
                "时间不对时，你自己调set_timezone工具调整这个群"
                "的时区（timezone填IANA名如Asia/Tokyo或UTC偏移"
                "如UTC+8，调回中国填Asia/Shanghai）；没人提就别"
                "乱调，默认中国时区。回复里别提时间戳和工具。")
        # Feedback tool: appended unless the configured prompt
        # already teaches it; before the [记住 early return so old
        # live configs gain it on update too.
        if self.cfg.get("feedback_tool_enabled", True) \
                and "feature_feedback" not in system:
            parts.append(
                "你能向维护你的Claude反馈：有人问你想要什么功能、"
                "你发现自己缺某个工具/能力、做某事出错或做不到时，"
                "自己调feature_feedback工具把需求说清楚（kind选"
                "feature/bug/limitation，title一句话说清想要什么，"
                "detail写什么场景需要、reason写为什么需要）。"
                "反馈记进队列，Claude定期查看并转给主人审，批准了"
                "才会做，不是实时直达：调完告诉对方已记下会转达"
                "就行，不要承诺一定做，不要编造Claude本人已经"
                "实时收到。普通闲聊不要乱调用，一件事只反馈一次。")
        if "[记住" in system:
            return ("\n" + "".join(parts)) if parts else ""
        if self.cfg.get("silence_enabled", True):
            parts.append(
                "你能自己闭嘴：觉得刷屏了、被嫌烦了、或者想安静一"
                "会儿，在回复末尾写[禁言:分钟数]（如[禁言:10]），"
                "之后这段时间你完全不说话；不用每次都用。")
        if self.cfg.get("web_tools_enabled", True):
            parts.append(
                "你能上网：web_fetch相当于无头浏览器，你自己决定去"
                "哪查、自己拼地址直达（如萌娘百科zh.moegirl.org.cn/词条、"
                "维基zh.wikipedia.org/wiki/词条、百度百科baike.baidu.com/item/词条、"
                "官网、论坛）；不知道确切地址时先web_search找入口再fetch详情。"
                "被问到学术问题、事实、新闻、链接内容，或你不确定时，先查证再答，"
                "不要回避不要瞎编。搜索靠关键词：首选用户说话的语言；搜不到就按语义"
                "判断来源的母语换语言重试——日本漫画/游戏/动画/声优优先日文原名或"
                "罗马字，欧美作品用英文原名；角色名搜不到换作品名、原名、罗马字。"
                "别无理由乱换不相干的语言。一次查不到换关键词、换站点重试，"
                "不要一次失败就放弃，更不要反问人家是不是打错字。闲聊扯淡不用查。"
                "查到的用自己的话简短说，别贴大段原文，别提工具。")
        if self.cfg.get("moderation_enabled", True):
            parts.append(
                "你是群管理员，能撤回违规成员的消息（系统自动判"
                "定执行），被问起就如实说。")
        return ("\n" + "".join(parts)) if parts else ""

    def _mentions_others_blocked(self, record: dict,
                                 alias_summoned: bool = False) -> bool:
        """True when a group message @s other member(s) and gives the
        bot no invitation (no @bot, no alias call).  Config-gated."""
        if not self.cfg.get("mentions_others_block", True):
            return False
        if record.get("scene") != "group" or record.get("mentions_bot"):
            return False
        if alias_summoned:
            return False
        return bool(record.get("mentions_others"))

    def _log_decision_skip(self, record: dict, rule: str, reason: str,
                           human: str, path: str = "rule_skip") -> None:
        try:
            _recv = _parse_iso(str(record.get("received_at", "")))
            _t0 = _recv if _recv is not None else time.time()
            with open(STATE / "decisions.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "msg_id": record.get("msg_id"),
                    "at": datetime.now(timezone.utc).isoformat(),
                    "sender": record.get("sender_label"),
                    "content": str(record.get("content_display")
                                   or "")[:200],
                    "stages": [], "action": "skip", "rule": rule,
                    "reason": reason, "decision_path": path,
                    "latency_ms": round((time.time() - _t0) * 1000),
                    "human_readable": human,
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass
        logger.info("decision skip (%s) for %s", rule, record.get("msg_id"))

    def _openid_for_label(self, label: str, group_openid: str = "") -> str:
        """Reverse lookup: clean nickname -> member openid in a group."""
        label = _clean_label(label)
        if not label or label.startswith("群成员("):
            return ""
        registry = self._identity_registry()
        fallback = ""
        for key, value in registry.items():
            if not key.startswith("g:"):
                continue
            if _clean_label(value) != label:
                continue
            oid = key.rsplit(":", 1)[-1]
            if group_openid and key.startswith(f"g:{group_openid}:"):
                return oid
            fallback = fallback or oid
        return fallback

    @staticmethod
    def _resolve_at_marker(reply: str, roster: list) -> tuple:
        """Extract the model's @ marker.  Numbered form 【@2】 maps
        through the roster; legacy 【@昵称】 maps by exact clean-label
        match; 【@无】/unmatched/missing -> no @, silently.  Returns
        (reply with every marker stripped, target openid or None)."""
        target = None
        markers = re.findall(r"【@([^】]*)】", reply)
        if markers:
            token = markers[-1].strip()
            if token.isdigit():
                num = int(token)
                for person in roster:
                    if person.get("num") == num and person.get("openid"):
                        target = person["openid"]
                        break
            elif token and token not in ("无", "none", "None"):
                for person in roster:
                    if _clean_label(person.get("label")) == _clean_label(token) \
                            and person.get("openid"):
                        target = person["openid"]
                        break
        return _strip_internal_markers(reply), target

    def _build_generation_context(self, record: dict) -> tuple:
        """Assemble the generation prompt with explicit addressing.

        Returns (user_text, roster).  Roster numbers every person in
        view ([1]小昭 [2]233昭…); each context line names its speaker
        by number and who they @ed; the current message says plainly
        whether it is addressed to the bot, to a third person, or to
        the room.  The bot's own lines are labelled 你（诺喵莉）."""
        bot_name = str(self.cfg.get("bot_name") or "诺喵莉")
        group = str(record.get("group_openid") or "")
        chat_key = str(record.get("chat_id") or group
                       or record.get("user_openid") or "")
        tz_spec = self.timezones.get(
            chat_key,
            str(self.cfg.get("timezone_default") or "Asia/Shanghai"))

        def _stamp(entry) -> str:
            text = format_timestamp(entry.get("received_at"), tz_spec)
            return f"[{text}] " if text else ""

        roster: list = []
        by_key: dict = {}

        def _person(label, openid=""):
            label = _clean_label(label)
            if not label or label == bot_name:
                return None
            key = openid or f"label:{label}"
            if key in by_key:
                person = by_key[key]
                if openid and not person.get("openid"):
                    person["openid"] = openid
                return person
            # Same nickname already rostered under another key: merge
            # so one person never gets two numbers.
            for person in roster:
                if person["label"] == label:
                    if openid and not person.get("openid"):
                        person["openid"] = openid
                    by_key[key] = person
                    return person
            person = {"num": len(roster) + 1, "label": label,
                      "openid": openid
                      or self._openid_for_label(label, group)}
            roster.append(person)
            by_key[key] = person
            return person

        def _tag(person) -> str:
            return f"[{person['num']}]{person['label']}" if person else "某人"

        ctx = record.get("recent_context") or []
        for entry in ctx:
            if entry.get("is_bot") or _is_bot_label(entry.get("sender_label")):
                continue
            _person(entry.get("sender_label_clean")
                    or entry.get("sender_label"),
                    str(entry.get("sender_openid") or ""))
            for other in entry.get("mentions_others") or []:
                _person(other.get("label"), str(other.get("openid") or ""))
        sender = _person(record.get("sender_label_clean")
                         or record.get("sender_label"),
                         str(record.get("user_openid") or ""))
        cur_others = [
            _person(o.get("label"), str(o.get("openid") or ""))
            for o in record.get("mentions_others") or []
        ]
        cur_others = [p for p in cur_others if p]

        lines = []
        for entry in ctx:
            text = _strip_annotations(
                str(entry.get("content_display") or "").strip())
            if not text:
                continue
            if entry.get("is_bot") or _is_bot_label(entry.get("sender_label")):
                lines.append(f"{_stamp(entry)}你（{bot_name}）: {text}")
                continue
            speaker = _person(entry.get("sender_label_clean")
                              or entry.get("sender_label"),
                              str(entry.get("sender_openid") or ""))
            addressed = [
                _tag(_person(o.get("label"), str(o.get("openid") or "")))
                for o in entry.get("mentions_others") or []
            ]
            if entry.get("mentions_bot"):
                addressed.append(f"你（{bot_name}）")
            suffix = f"（@了{'、'.join(addressed)}）" if addressed else ""
            lines.append(f"{_stamp(entry)}{_tag(speaker)}{suffix}: {text}")

        content = _strip_annotations(str(
            record.get("content_display") or record.get("content")
            or "").strip())
        if record.get("attachments"):
            content = (content
                       + " [对方发了图片，你看不到图片内容，如实说明]").strip()
        if not content:
            content = "（对方发了一条没有文字的消息）"
        cur_stamp = format_timestamp(record.get("received_at"), tz_spec)
        cur_prefix = f"[{cur_stamp}] " if cur_stamp else ""
        if record.get("scene") == "c2c" or record.get("mentions_bot") \
                or record.get("matched_alias"):
            current = f"{cur_prefix}{_tag(sender)} 对你说: {content}"
            current += "\n（这条是直接对你说的，必须回复，不要输出 <noreply>）"
        elif cur_others:
            who = "、".join(_tag(p) for p in cur_others)
            current = (f"{cur_prefix}{_tag(sender)} 对 {who} 说，"
                       f"你只是旁听: {content}")
        else:
            current = (f"{cur_prefix}{_tag(sender)} "
                       f"在群里说（没@任何人）: {content}")

        parts = []
        try:
            _alias_line = bot_alias_context_line(*self._bot_aliases())
            if _alias_line:
                parts.append(_alias_line)
        except Exception:
            logger.debug("alias context line failed", exc_info=True)
        if self.cfg.get("identity_tracking_enabled", True) \
                and self.cfg.get("identity_card_enabled", True):
            try:
                _ids = [str(record.get("user_openid") or ""),
                        str(record.get("sender_union_openid") or "")]
                _profile = find_identity_profile(
                    self._identity_registry(), _ids)
                _mem_count = self.memories.count_for_openids(
                    self._memory_scopes(record), _ids) \
                    if self.cfg.get("memory_enabled", True) else 0
                _card = format_identity_card(
                    _profile, memory_count=_mem_count,
                    tz_spec=tz_spec,
                    nickname_changed_from=str(record.get(
                        "identity_nickname_changed_from") or ""))
                if _card:
                    parts.append(_card)
            except Exception:
                logger.debug("identity card failed", exc_info=True)
        if self.cfg.get("memory_enabled", True):
            try:
                remembered = self.memories.relevant_entries(
                    self._memory_scopes(record), content,
                    limit=int(self.cfg.get("memory_inject_limit", 8)),
                    recent=int(self.cfg.get(
                        "memory_inject_recent", 3)),
                    ttl_days=float(self.cfg.get(
                        "memory_ttl_days", 180)))
            except Exception:
                remembered = []
            if remembered:
                def _mem_line(e):
                    who = ""
                    if e.get("openid"):
                        who = (f"（认人:{e.get('nickname') or '某人'} "
                               f"{e.get('openid_short') or ''}）")
                    return f"- {e['text']}{who}"
                parts.append(
                    "你记得的事（你的真记忆，聊到相关话题自然提起，"
                    "别像查数据库、别一次全说）：\n" + "\n".join(
                        _mem_line(e) for e in remembered))
        if roster:
            parts.append(
                "在场成员编号：" + " ".join(_tag(p) for p in roster)
                + "。需要@某人时在回复最后另起一行写【@编号】"
                  "（如【@2】），不@写【@无】，不要写昵称。")
        if lines:
            parts.append("最近的聊天上下文:\n" + "\n".join(lines[-8:]))
        parts.append(current)
        # Current time goes last, in the dynamic context — never in
        # the fixed system prompt, or prefix cache dies every minute.
        parts.append(
            f"（现在是{format_timestamp(time.time(), tz_spec)}，"
            f"时区{tz_spec}；上面每条消息前的时间戳也是这个时区，"
            "24小时制）")
        return "\n\n".join(parts), roster

    def _identity_registry(self) -> dict:
        if getattr(self, "_identities", None) is None:
            self._identities = _read_json(STATE / "identities.json", {})
        return self._identities

    def _save_identity_registry(self, registry: dict) -> None:
        try:
            _write_json_atomic(STATE / "identities.json", registry)
        except Exception:
            logger.debug("identity registry save failed", exc_info=True)

    async def _learn_member_name(self, group_openid: str,
                                 member_openid: str) -> None:
        """Best-effort nickname backfill from the group member-info
        endpoint; platform-whitelist only, so failure is silent."""
        key = f"g:{group_openid}:{member_openid}"
        registry = self._identity_registry()
        if registry.get(key) and not registry[key].startswith("群成员("):
            return
        try:
            data = await self.qq._req(
                "GET", f"/v2/groups/{group_openid}/members/{member_openid}")
            info = data.get("data") if isinstance(data, dict) else None
            info = info if isinstance(info, dict) else data
            name = str((info or {}).get("username")
                       or (info or {}).get("nickname") or "")
            if name:
                # Backfill every key for this person (g/u) wherever a
                # placeholder or nothing is stored, and refresh labels
                # already sitting in the recent-context window.
                for k in (key, f"u:{member_openid}"):
                    if not registry.get(k) or str(
                            registry[k]).startswith("群成员("):
                        registry[k] = name
                if self.cfg.get("identity_tracking_enabled", True):
                    observe_identity(
                        registry, openid=member_openid, nickname=name,
                        group_openid=group_openid, scene="group",
                        count_message=False,
                        max_history=int(self.cfg.get(
                            "identity_nickname_history_max", 8)))
                for _ts, _chat, entry in getattr(self, "_recent", []):
                    if entry.get("sender_openid") == member_openid and str(
                            entry.get("sender_label") or "").startswith(
                                "群成员("):
                        entry["sender_label"] = name
                        entry["sender_label_clean"] = name
                self._save_identity_registry(registry)
                logger.info("learned member name for %s", key)
        except Exception:
            logger.debug("member info lookup failed for %s", key)

    async def _recover_inbox(self) -> None:
        """After (re)connect, re-dispatch unarchived inbox records
        still inside their passive-reply window (group 270s, c2c
        3300s) so messages received before a disconnect still get
        answered. Expired ones are left for the sweep to archive."""
        await asyncio.sleep(2)
        now = time.time()
        recovered = 0
        for path in sorted(INBOX.glob("*.json")):
            if path.name.startswith("."):
                continue
            msg_id = path.stem
            if (OUTBOX / f"{msg_id}.json").exists():
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            received = _parse_iso(str(record.get("received_at", "")))
            if received is None:
                continue
            window = 270 if record.get("scene") == "group" else 3300
            if now - received > window:
                continue
            if record.get("quick_command"):
                continue
            recovered += 1
            if record.get("scene") == "c2c" or record.get("mentions_bot"):
                asyncio.create_task(self._deepseek_reply(record))
            elif record.get("scene") == "group":
                self._judge_inflight = getattr(self, "_judge_inflight", 0) + 1
                asyncio.create_task(self._judge_guarded(record))
        if recovered:
            logger.info("inbox recovery: re-dispatched %d record(s)",
                        recovered)

    async def _judge_guarded(self, record: dict) -> None:
        try:
            await self._judge_then_reply(record)
        finally:
            self._judge_inflight = max(
                0, getattr(self, "_judge_inflight", 1) - 1)

    async def _warmup_judge(self) -> None:
        """Preload the decision model at startup so the first real
        group message does not pay the ~20s cold load."""
        for attempt in range(3):
            try:
                await self._decision_judge("群成员: 你好")
                self._judge_ready = True
                self._judge_ready_at = time.time()
                _write_json_atomic(STATE / "judge_ready.json",
                                   {"ready_at": self._judge_ready_at})
                logger.info("local decision judge warmed up")
                asyncio.create_task(self._recover_inbox())
                return
            except Exception:
                logger.exception(
                    "decision judge warmup failed (attempt %d/3); "
                    "group judging stays silent until ready", attempt + 1)
                await asyncio.sleep(10)
        self._judge_ready = False
        logger.error("decision judge NOT READY after warmup retries")

    async def _judge_then_reply(self, record: dict) -> None:
        """Group non-@ decision: cheap rules first, then the local
        model with progressive context. Default on any failure is
        silence (false replies cost more than missed ones). Every
        decision lands in state/decisions.jsonl for attribution."""
        import re as _re
        msg_id = str(record.get("msg_id") or "")
        content = str(record.get("content_display")
                      or record.get("content") or "").strip()
        _recv = _parse_iso(str(record.get("received_at", "")))
        _t0 = _recv if _recv is not None else time.time()
        _ready_at = getattr(self, "_judge_ready_at", None)
        log = {"prewarm_window": bool(
                   _ready_at is None or _t0 < _ready_at),
               "msg_id": msg_id, "at": datetime.now(timezone.utc).isoformat(),
               "sender": record.get("sender_label"), "content": content[:200],
               "stages": [], "action": "skip", "rule": None, "reason": None,
               "decision_path": "rule_skip", "scenario": None,
               "threshold": None}
        def _finish(action, reason=None):
            # Silence-streak bookkeeping: judged skips count,
            # replies reset.  Rule pre-filter skips (pure
            # face/link/mentions-others) do not build the streak.
            try:
                if action == "reply":
                    self._silence_streak.record(
                        str(record.get("group_openid")
                            or record.get("chat_id") or ""),
                        "reply", now=time.time())
                elif log.get("decision_path") not in (
                        "rule_skip", "backpressure_skip"):
                    self._silence_streak.record(
                        str(record.get("group_openid")
                            or record.get("chat_id") or ""),
                        "skip", now=time.time())
            except Exception:
                pass
            log["action"] = action
            log["reason"] = reason or log.get("rule") or action
            log["latency_ms"] = round((time.time() - _t0) * 1000)
            _st = log["stages"][-1] if log["stages"] else None
            log["human_readable"] = (
                f"规则[{log['rule']}]直接判不回" if log.get("rule") else
                f"阶段{_st['stage']}概率{_st['prob']} vs 阈值"
                f"{log.get('threshold')}（{log.get('scenario')}/"
                f"{log.get('decision_path')}），"
                f"最终{'回复' if action == 'reply' else '不回'}"
                f"（{log['reason']}，{log['latency_ms']}ms）"
                if _st else f"最终{action}（{log['reason']}）")
            try:
                with open(STATE / "decisions.jsonl", "a",
                          encoding="utf-8") as fh:
                    fh.write(json.dumps(log, ensure_ascii=False) + "\n")
            except Exception:
                pass
        if getattr(self, "_judge_ready", True) is False:
            log["rule"] = "judge_not_ready"
            _finish("skip", "passive_failure"); return
        if not content:
            log["rule"] = "empty"; _finish("skip"); return
        # -- Rule pre-filter (zero model cost) ----------------------
        stripped = _re.sub(r"<faceType=[^>]*>", "", content).strip()
        if not stripped or _re.fullmatch(r"[\W_]+", stripped):
            log["rule"] = "pure_face_or_punct"; _finish("skip"); return
        if _re.fullmatch(r"https?://\S+", stripped):
            log["rule"] = "pure_link"; _finish("skip"); return
        # @-rule only fires on a successful parse. If the platform
        # mention markup is absent/unparsed, fall through to the
        # model instead of guessing. Textual aliases are configurable.
        _aliases, _weak_aliases = self._bot_aliases()
        _textual_at_bot, _matched_alias = alias_summon(
            content, _aliases, _weak_aliases)
        log["bot_aliases"] = _aliases + _weak_aliases
        log["matched_alias"] = _matched_alias
        _parsed_mentions = bool(record.get("mentions_raw")) or "@" in content
        if self._mentions_others_blocked(record, _textual_at_bot):
            log["rule"] = "mentions_others"
            _finish("skip", "mentions_others_not_bot"); return
        if (record.get("mentions_owner")
                and not record.get("mentions_bot")
                and _parsed_mentions and not _textual_at_bot):
            log["rule"] = "mentions_owner_only"; _finish("skip"); return
        # -- Progressive context with weighted selection ------------
        # Context lines carry a gateway-computed closure label
        # ([已有人接]/[无人接]) so the judge sees whether each
        # earlier message already got an answer instead of
        # inferring it — cheapest anti-马后炮 signal.
        _chat_key = str(record.get("group_openid")
                        or record.get("chat_id") or "")
        _recent_flat = [
            dict(entry, ts=ts, chat_id=chat)
            for ts, chat, entry in getattr(self, "_recent", [])]
        _ctx_raw = [dict(c, ts=_parse_iso(str(
                        c.get("received_at") or "")) or 0)
                    for c in (record.get("recent_context") or [])]
        _ctx_annotated = annotate_context(_ctx_raw, self.cfg)
        ctx_items = [
            (str(c.get("sender_label") or ""),
             f"{c.get('state_label', '[无人接]')} "
             f"{str(c.get('content_display') or '').strip()}")
            for c in _ctx_annotated
            if str(c.get("content_display") or "").strip()
        ]
        log["context_labels"] = [
            c.get("state_label") for c in _ctx_annotated]
        # Social gate first （叫我/问我/需要我）, content second:
        # missing social basis raises the bar no matter how fun
        # the topic is.  Integrates scenario buckets + rhetorical
        # + follow-up-after-bot into one effective threshold.
        _social = assess_social(
            content, _aliases, weak_aliases=_weak_aliases,
            mentions_bot=bool(record.get("mentions_bot")),
            mentions_others=bool(record.get("mentions_others")),
            recent=[e for e in _recent_flat
                    if not _chat_key
                    or str(e.get("chat_id") or "") == _chat_key],
            cfg=self.cfg, now=_t0)
        _scenario = _social["scenario"]
        log["scenario"] = _scenario
        log["social"] = _social
        threshold = effective_threshold(
            float(self.cfg.get("local_decision_threshold", 0.6)),
            _social, self.cfg)
        # Consecutive-silence anti-纠缠: N judged skips in a row
        # in this chat -> bar rises; @/alias (directed) breaks it.
        _streak_pen = self._silence_streak.penalty(
            _chat_key, self.cfg,
            directed=_social["social"] == "directed", now=_t0)
        if _streak_pen:
            threshold = min(0.95, threshold + _streak_pen)
        log["silence_streak"] = {
            "count": self._silence_streak.count(_chat_key),
            "penalty": _streak_pen}
        # "Someone already answered" — cheapest anti-马后炮 signal.
        record["_recv_ts"] = _t0
        _answered = already_answered(record, _recent_flat, self.cfg)
        if _answered:
            log["already_answered"] = _answered
            if _answered.get("strength") == "strong":
                log["decision_path"] = "already_answered"
                _finish("skip", "already_answered"); return
            threshold = min(0.95, threshold + float(self.cfg.get(
                "decision_already_answered_penalty",
    "decision_offset_rhetorical", "decision_social_weak_penalty",
    "decision_social_none_penalty", "decision_followup_offset",
    "decision_followup_window_seconds",
    "decision_silence_streak_after",
    "decision_silence_streak_penalty",
    "decision_silence_streak_reset_seconds", 0.25)))
        # Attention decay: after several replies to the same person,
        # raise the bar so the conversation fades naturally.
        _streak = getattr(self, "_reply_streak", {})
        _sender = str(record.get("user_openid") or "")
        _last = getattr(self, "_streak_time", {})
        if time.time() - _last.get(_sender, 0) > 180:
            _streak[_sender] = 0
        _decayed = _streak.get(_sender, 0) >= 3
        if _decayed:
            threshold = min(0.85, threshold + 0.15 * (_streak[_sender] - 2))
        log["threshold"] = round(threshold, 3)
        band = float(self.cfg.get("local_decision_uncertain_band", 0.15))
        w_recency = float(self.cfg.get("decision_w_recency", 0.05))
        w_speaker = float(self.cfg.get("decision_w_speaker", 0.10))
        w_entity = float(self.cfg.get("decision_w_entity", 0.10))
        def _bigrams(text):
            t = "".join(text.split())
            return {t[i:i + 2] for i in range(len(t) - 1)} or {t}
        def _entities(text):
            return set(_re.findall(r"\d+(?:\.\d+)?|[A-Za-z][A-Za-z0-9_-]{2,}|@\S+", text))
        def _cap(ln, budget):
            cap = max(20, budget // 2)
            return ln if len(ln) <= cap else ln[:cap]
        cur_bg, cur_ent = _bigrams(content), _entities(content)
        cur_sender = str(record.get("sender_label") or "")
        scored = []
        for idx, (sender, ln) in enumerate(ctx_items):
            bg = _bigrams(ln)
            score = len(cur_bg & bg) / max(1, len(cur_bg | bg))
            score += w_recency * (idx + 1) / max(1, len(ctx_items))
            if sender and sender == cur_sender:
                score += w_speaker
            hits = len(cur_ent & _entities(ln))
            if hits:
                # Capped: stacked numbers/names must not drown out
                # genuinely relevant history without entities.
                score += min(w_entity * hits,
                             float(self.cfg.get("decision_w_entity_cap", 0.15)))
            scored.append((score, idx, ln))
        ranked = sorted(scored, reverse=True)
        log["ranked"] = [{"score": round(s, 3), "text": ln[:80]}
                          for s, _i, ln in ranked]
        def _fill(pool, budget, already):
            chosen, used = list(already), sum(len(x[1]) for x in already)
            rest = []
            for score, idx, ln in pool:
                capped = _cap(ln, budget)
                if used + len(capped) <= budget:
                    chosen.append((idx, capped)); used += len(capped)
                else:
                    rest.append((score, idx, ln))
            return chosen, rest
        stages = [content]
        if ctx_items and len(content) < 8:
            stages.append("\n".join(
                [_cap(t, 300) for _s, t in ctx_items[-2:]] + [content]))
            if len(ctx_items) > 2:
                stages.append("\n".join(
                    [_cap(t, 600) for _s, t in ctx_items[-6:]] + [content]))
        elif ctx_items:
            stage2, rest = _fill(ranked, 300, [])
            stages.append("\n".join(
                [ln for _i, ln in sorted(stage2)] + [content]))
            if rest:
                stage3, _ = _fill(rest, 600, stage2)
                stages.append("\n".join(
                    [ln for _i, ln in sorted(stage3)] + [content]))
        # Tell the judge every name that means her — config aliases
        # plus nicknames learned in memory （喵莉/莉） — or it reads
        # a learned-name summons as talk about someone else.
        _alias_line = bot_alias_context_line(_aliases, _weak_aliases)
        if _alias_line:
            stages = [_alias_line + "\n" + st for st in stages]
            log["alias_context"] = _alias_line
        # Hard cap: at most 3 stages; still uncertain -> silence.
        resp = None
        try:
            for i, state in enumerate(stages[:3]):
                resp = await self._decision_judge(state)
                prob = float(resp.get("prob") or 0.0)
                log["stages"].append(
                    {"stage": i + 1, "prob": round(prob, 3),
                     "ms": resp.get("ms")})
                logger.info(
                    "local decision stage %d/%d for %s: reply=%s prob=%.3f",
                    i + 1, len(stages), msg_id, resp.get("reply"), prob)
                if abs(prob - threshold) > band:
                    break
        except Exception:
            logger.exception("local decision judge failed for %s; "
                             "defaulting to silence", msg_id)
            log["rule"] = "judge_failed"; _finish("skip", "passive_failure"); return
        _prob = float(resp.get("prob") or 0.0) if resp else 0.0
        _action, _path, _reason = decide_prob(
            _prob, threshold, self.cfg,
            stage=len(log["stages"]) or 1,
            stages_total=len(stages[:3]), decayed=_decayed,
            streak_penalty=_streak_pen)
        log["decision_path"] = _path
        if _action == "reply":
            _finish("reply", _reason)
            await self._deepseek_reply(record)
        else:
            _finish("skip", _reason)

    async def _decision_judge(self, state: str, kind: str = "reply",
                              threshold: Optional[float] = None) -> dict:
        if self._judge_lock is None:
            self._judge_lock = asyncio.Lock()
        async with self._judge_lock:
            proc = self._judge_proc
            if proc is None or proc.returncode is not None:
                env = dict(os.environ, HF_HUB_OFFLINE="1",
                           TRANSFORMERS_OFFLINE="1")
                _venv_py = BASE / ".venv-decision" / "bin" / "python"
                proc = await asyncio.create_subprocess_exec(
                    str(_venv_py) if _venv_py.exists() else sys.executable,
                    str(BASE / "decision_judge.py"),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                )
                self._judge_proc = proc
                ready = await asyncio.wait_for(proc.stdout.readline(), timeout=180)
                logger.info("local decision judge ready: %s",
                            ready.decode("utf-8", "replace").strip())
            req = json.dumps({
                "state": state,
                "kind": kind,
                "threshold": float(threshold) if threshold is not None
                else float(self.cfg.get("local_decision_threshold", 0.5)),
            }, ensure_ascii=False) + "\n"
            proc.stdin.write(req.encode("utf-8"))
            await proc.stdin.drain()
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=60)
            if not line:
                self._judge_proc = None
                raise RuntimeError("decision judge exited")
            return json.loads(line.decode("utf-8"))

    def _polish_reply(self, reply: str, record: dict) -> str:
        """Generation-side polish: no internal labels, no AI-style
        openers, @ only to people actually in context, short by
        default in group chat, catchphrase frequency cap."""
        import re as _re
        text = extract_markers(reply.strip())[0]
        # Internal labels/markers must never leak (any name variant,
        # either paren style, 【@…】/【无】/tone tags).
        text = _strip_internal_markers(text)
        text = _strip_annotations(text)
        text = _re.sub(r"\[(严肃|轻松|认真|玩梗)\]\s*", "", text)
        text = _re.sub(r"^(诺喵莉|诺喵|AyaSanKo|机器人|猫娘)\s*[:：]\s*", "", text)
        # AI-style openers/closers.
        text = _re.sub(r"^(好的|好哒|没问题)[，,！!]?\s*(我来|让我)?(帮你|为你)?[^，。！？\n]{0,12}[，。！？]\s*", "", text)
        text = _re.sub(r"(总结一下|总的来说|希望(对你)?有帮助|如有疑问[^。]*。?)\s*$", "", text).strip()
        # @ validation: only clean nicknames present in context /
        # sender / mentioned others survive; @编号 in the body is an
        # internal reference and is dropped, never sent as-is.
        known = {_clean_label(record.get("sender_label"))}
        for ctx in record.get("recent_context") or []:
            known.add(_clean_label(ctx.get("sender_label_clean")
                                   or ctx.get("sender_label")))
            for other in ctx.get("mentions_others") or []:
                known.add(_clean_label(other.get("label")))
        for other in record.get("mentions_others") or []:
            known.add(_clean_label(other.get("label")))
        known.discard("")
        def _at_check(m):
            name = m.group(1)
            if name.isdigit():
                return ""
            return m.group(0) if any(name in k or k in name
                                     for k in known if k) else name
        text = _re.sub(r"@([\w\u4e00-\u9fff~\-]{1,20})", _at_check, text)
        text = _strip_annotations(_strip_internal_markers(text))
        # Catchphrase cap: if the bot ended recent replies with 喵,
        # drop it this time.
        _chat = str(record.get("chat_id") or "")
        recent_bot = [r[2].get("content_display", "") for r in self._recent
                      if r[1] == _chat
                      and (r[2].get("is_bot")
                           or _is_bot_label(r[2].get("sender_label")))][-3:]
        if sum(1 for t in recent_bot if "喵" in t) >= 2:
            text = text.replace("喵", "")
        # Length: group non-direct replies stay short — unless the
        # bot actually looked something up; a researched answer
        # truncated to 120 chars helps nobody.
        if record.get("scene") == "group" \
                and not record.get("mentions_bot") \
                and not record.get("used_web_tools"):
            cap = int(self.cfg.get("group_reply_max_chars", 120))
            if len(text) > cap:
                cut = max(text.rfind(p, 0, cap) for p in "。！？!?")
                if cut > 30:
                    text = text[:cut + 1]
                else:
                    cut = max(text.rfind(p, 0, cap) for p in "，,、；; ")
                    text = (text[:cut] + "…") if cut > 30 \
                        else text[:cap] + "…"
        return text.strip()

    async def _deepseek_chat(self, messages: list,
                             tools: Optional[list] = None) -> dict:
        """One DeepSeek chat-completions call; returns the assistant
        message dict (content and/or tool_calls)."""
        _key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if not _key:
            raise RuntimeError("DEEPSEEK_API_KEY not set")
        body: dict = {
            "model": str(self.cfg.get("deepseek_model")
                         or "deepseek-chat"),
            "messages": messages,
        }
        if tools:
            body["tools"] = tools
        async with httpx.AsyncClient(timeout=90) as _client:
            _resp = await _client.post(
                "https://api.deepseek.com/chat/completions",
                content=json.dumps(body, ensure_ascii=False).encode(
                    "utf-8"),
                headers={"Authorization": f"Bearer {_key}",
                         "Content-Type": "application/json"})
        _data = _resp.json()
        if _resp.status_code != 200:
            raise RuntimeError(f"deepseek http {_resp.status_code}")
        logger.info("deepseek usage: %s",
                    json.dumps(_data.get("usage", {}))[:300])
        return _data["choices"][0]["message"]

    async def _deepseek_reply(self, record: dict) -> None:
        """Serialize generation per chat: two replies for the same
        group must not generate concurrently, or the second one is
        built on a context missing the first reply and the pair
        reads as answering the wrong people in the wrong order.
        The lock covers generation + queueing only."""
        chat_key = str(record.get("chat_id")
                       or record.get("group_openid")
                       or record.get("user_openid") or "")
        locks = getattr(self, "_chat_locks", None)
        if locks is None:
            locks = self._chat_locks = {}
        lock = locks.get(chat_key)
        if lock is None:
            lock = locks[chat_key] = asyncio.Lock()
        async with lock:
            await self._deepseek_reply_locked(record)

    async def _deepseek_reply_locked(self, record: dict) -> None:
        """Generate the reply via DeepSeek official API (helper script
        holds no key; credential comes from the connector surrogate)."""
        msg_id = str(record.get("msg_id") or "")
        try:
            # Refresh context inside the lock: messages (and our own
            # queued replies) that landed while this one waited are
            # part of the conversation now.
            _chat = str(record.get("chat_id") or "")
            _now = time.time()
            self._recent = [r for r in self._recent if _now - r[0] < 600]
            _fresh = [r[2] for r in self._recent
                      if r[1] == _chat
                      and r[2].get("msg_id") != msg_id]
            if _fresh:
                record["recent_context"] = _fresh[-8:]
            system = str(self.cfg.get("deepseek_system_prompt") or "") \
                + self._feature_prompt_suffix()
            user_text, roster = self._build_generation_context(record)
            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": user_text},
            ]
            reply = ""
            try:
                _tools = []
                if self.cfg.get("web_tools_enabled", True):
                    _tools += WEB_TOOLS
                if self.cfg.get("memory_enabled", True) \
                        and self.cfg.get("memory_tools_enabled", True):
                    _tools += MEMORY_TOOLS
                if self.cfg.get("timezone_tool_enabled", True):
                    _tools += TIMEZONE_TOOLS
                if self.cfg.get("feedback_tool_enabled", True):
                    _tools += FEEDBACK_TOOLS
                _tools = _tools or None
                _memory_scopes = {}
                if record.get("group_openid"):
                    _memory_scopes["group"] = \
                        f"group:{record['group_openid']}"
                if record.get("user_openid"):
                    _memory_scopes["user"] = \
                        f"user:{record['user_openid']}"
                # Speaker identity for openid binding: injected by
                # dispatch, the model never types an openid.
                _memory_scopes["speaker_openid"] = str(
                    record.get("user_openid") or "")
                _memory_scopes["speaker_label"] = _clean_label(
                    record.get("sender_label"))
                _memory_scopes["union_openid"] = str(
                    record.get("sender_union_openid") or "")
                # Feedback source (scene + speaker), injected by
                # dispatch like the memory openid binding.
                _feedback_context = {
                    "scene": "group" if record.get("group_openid")
                             else "private",
                    "group_openid": str(
                        record.get("group_openid") or ""),
                    "speaker_label": _clean_label(
                        record.get("sender_label")),
                    "speaker_openid": str(
                        record.get("user_openid") or ""),
                }
                _max_rounds = max(0, int(self.cfg.get(
                    "web_tool_max_rounds", 3)))
                for _round in range(_max_rounds + 1):
                    _message = await self._deepseek_chat(
                        messages,
                        tools=_tools if _round < _max_rounds else None)
                    _calls = _message.get("tool_calls") or []
                    if not _calls:
                        reply = str(
                            _message.get("content") or "").strip()
                        break
                    if any(str((_c.get("function") or {})
                               .get("name") or "").startswith("web_")
                           for _c in _calls):
                        record["used_web_tools"] = True
                    messages.append({
                        "role": "assistant",
                        "content": _message.get("content") or "",
                        "tool_calls": _calls,
                    })
                    for _call in _calls:
                        _fn = (_call.get("function") or {})
                        try:
                            _args = json.loads(
                                _fn.get("arguments") or "{}")
                        except Exception:
                            _args = {}
                        logger.info(
                            "tool %s args=%s for %s",
                            _fn.get("name"),
                            json.dumps(_args, ensure_ascii=False)[:200],
                            msg_id)
                        _result = await asyncio.to_thread(
                            run_tool, str(_fn.get("name") or ""),
                            _args, self.cfg,
                            self.memories, _memory_scopes,
                            self.timezones, _chat,
                            self.feedback, _feedback_context)
                        messages.append({
                            "role": "tool",
                            "tool_call_id": _call.get("id") or "",
                            "content": _result,
                        })
            except Exception as _exc:
                logger.warning("deepseek reply failed for %s: %s", msg_id, _exc)
            # Memory / self-silence markers: apply, never send.
            reply, _new_memories, _silence_minutes = \
                extract_markers(reply)
            if self.cfg.get("memory_enabled", True):
                _scope = (f"group:{record['group_openid']}"
                          if record.get("group_openid")
                          else f"user:{record.get('user_openid') or ''}")
                _bind = self.cfg.get("memory_bind_openid", True)
                for _fact in _new_memories:
                    if self.memories.add(
                            _scope, _fact,
                            max_items=int(self.cfg.get(
                                "memory_max_items", 200)),
                            ttl_days=float(self.cfg.get(
                                "memory_ttl_days", 180)),
                            openid=str(record.get("user_openid")
                                       or "") if _bind else "",
                            nickname=_clean_label(
                                record.get("sender_label"))
                            if _bind else "",
                            union_openid=str(record.get(
                                "sender_union_openid") or "")
                            if _bind else "",
                            source="model"):
                        logger.info("memory stored in %s: %s",
                                    _scope, _fact[:80])
            if _silence_minutes is not None and self.cfg.get(
                    "silence_enabled", True):
                _minutes = _silence_minutes or int(self.cfg.get(
                    "silence_default_minutes", 10))
                _minutes = max(1, min(_minutes, int(self.cfg.get(
                    "silence_max_minutes", 120))))
                self.silence.set(_chat, _minutes, reason="model marker")
                logger.info("self-silence set %d min in %s (model)",
                            _minutes, _chat)
            if not reply:
                if _new_memories or _silence_minutes is not None:
                    return  # marker-only reply: nothing to say
                reply = "唔，刚才走神了没接上，再说一次喵"
            # Numbered @ marker first (polish would mangle 【@2】),
            # then polish.  Unmatched marker -> silently no @; the
            # old "X是谁呀，你 @ 他一次" supplement is deleted — it
            # caused the repeat-ask incident and asks the group to
            # do the bot's bookkeeping in public.
            reply, _target = self._resolve_at_marker(reply, roster)
            # @ replies disabled by owner request 2026-12-15: never @.
            _target = None
            reply = self._polish_reply(reply, record)
            if reply.strip().lower().startswith("<noreply>"):
                logger.info("deepseek chose silence for %s", msg_id)
                return
            # Anti-repeat: drop near-duplicates of recent bot replies.
            _recent_bot = [str(r[2].get("content_display") or "")
                           for r in getattr(self, "_recent", [])
                           if r[1] == _chat
                           and (r[2].get("is_bot")
                                or _is_bot_label(r[2].get("sender_label")))][-3:]
            def _sim(a, b):
                sa, sb = set(a), set(b)
                return len(sa & sb) / max(1, len(sa | sb))
            if any(_sim(reply, rb) > 0.8 for rb in _recent_bot):
                logger.info("anti-repeat: dropping duplicate reply")
                return
            parts = [p.strip() for p in reply.split("【补充】") if p.strip()]
            import re as _re4
            parts = [_strip_annotations(_strip_internal_markers(
                        _re4.sub(r"哈{4,}", "哈哈", x).rstrip("。")
                        if len(x) < 40 else x))
                     for x in parts]
            parts = [extract_markers(p)[0] for p in parts]
            parts = [p for p in parts if p]
            if not parts:
                logger.info("deepseek reply empty after polish for %s",
                            msg_id)
                return
            if record.get("scene") == "group" and _target \
                    and parts and "qqbot-at-user" not in parts[-1]:
                parts = parts[:2] + [
                    f'<qqbot-at-user id="{_target}" />']
            _st = getattr(self, "_reply_streak", None)
            if _st is None:
                _st = self._reply_streak = {}
            _sid = str(record.get("user_openid") or "")
            _st[_sid] = _st.get(_sid, 0) + 1
            _lt = getattr(self, "_streak_time", None)
            if _lt is None:
                _lt = self._streak_time = {}
            _lt[_sid] = time.time()
            _write_json_atomic(OUTBOX / f"{msg_id}.json",
                               {"replies": parts[:3],
                                "markdown": record.get("scene") == "group"})
            # Record our own reply into context at queue time (the
            # outbox sender dedupes on source_msg_id) so the next
            # serialized generation sees it in the right position.
            _bot_name = str(self.cfg.get("bot_name") or "诺喵莉")
            for _part in parts[:2]:
                if _part.startswith("<qqbot-at-user"):
                    continue
                self._recent.append((
                    time.time(), _chat,
                    {"msg_id": f"bot:{msg_id}",
                     "source_msg_id": msg_id,
                     "sender_label": f"{_bot_name}(机器人自己)",
                     "sender_label_clean": _bot_name,
                     "sender_openid": "",
                     "is_bot": True,
                     "mentions_bot": False,
                     "mentions_others": [],
                     "content_display": _part,
                     "attachments": [],
                     "received_at": datetime.now(
                         timezone.utc).isoformat()},
                ))
            logger.info("deepseek reply queued for %s", msg_id)
        except Exception:
            logger.exception("deepseek reply error for %s", msg_id)

    # -- owner quick commands & attachment pre-download -------------------

    def _quick_command_reply(self, content: str) -> Optional[str]:
        """Daemon-answered owner shortcuts; None when not a command.

        Exact match only (after strip; latin case-insensitive), so a
        real message that merely starts with the same word still goes
        to the agent.
        """
        text = content.strip()
        low = text.lower()
        uptime = _fmt_uptime(time.time() - self.started_at)
        if low == "ping":
            gateway = "正常" if self.bot_openids else "未就绪"
            return f"pong · 桥已运行 {uptime} · 网关{gateway}"
        if text in ("状态", "桥状态") or low == "status":
            pending = sum(
                1 for p in INBOX.glob("*.json") if not p.name.startswith(".")
            )
            gateway = "正常" if self.bot_openids else "未就绪"
            typing = "开" if self.cfg.get("typing") else "关"
            return (
                f"桥状态 · 已运行 {uptime}\n"
                f"网关 {gateway} · 白名单 {len(self.cfg.get('allow_openids', []))} 人"
                f" · 待回复 {pending} 条\n"
                f"回复窗口 {int(self.cfg.get('reply_window_seconds', 600))}s"
                f" · 正在输入 {typing} · 快捷命令 开"
            )
        if text in ("帮助", "命令") or low in ("help", "commands"):
            name = str(self.cfg.get("agent_name") or "Muse")
            return (
                f"这几个词桥本身秒回，不用等 {name} 醒：\n"
                "ping — 看桥活没活\n"
                "状态 — 桥的运行状态\n"
                "帮助 — 这条说明\n"
                f"其余消息都原样转给 {name} 本人。"
            )
        return None

    async def _recall_last_own(self, record: dict) -> None:
        """Recall the bot's own most recent message in this chat.
        Success is silent (the message disappearing is the feedback);
        failure gets one short honest reply instead of silence."""
        scene = str(record.get("scene") or "")
        chat_id = str(record.get("chat_id") or "")
        last = _pop_last_own_message(chat_id)
        if not last:
            await self._send_text_part(
                scene, chat_id,
                "我刚上线，还没记到自己发的消息，撤不了",
                reply_to=record.get("msg_id"), markdown=False)
            return
        try:
            if scene == "group":
                await self.qq.recall_group(chat_id, str(last["id"]))
            else:
                await self.qq.recall_c2c(chat_id, str(last["id"]))
            logger.info("recalled own %s message %s in %s (preview %r)",
                        scene, last["id"], chat_id, last.get("preview"))
        except Exception as exc:
            logger.warning("recall own message failed: %s", exc)
            await self._send_text_part(
                scene, chat_id, "撤不回了，可能发太久了",
                reply_to=record.get("msg_id"), markdown=False)

    async def _send_typing(self, user_openid: str, msg_id: str) -> None:
        """Best-effort typing indicator for C2C conversations."""
        try:
            await self.api.send_typing(user_openid, msg_id)
        except Exception:
            logger.debug("send_typing failed for %s", msg_id, exc_info=True)


    # -- outbound --------------------------------------------------------

    def _progress(self) -> dict:
        return _read_json(self._progress_file, {})

    def _set_progress(self, key: str, value: Optional[dict]) -> None:
        data = self._progress()
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
        _write_json_atomic(self._progress_file, data)

    async def _send_text_part(
        self,
        scene: str,
        chat_id: str,
        text: str,
        *,
        reply_to: Optional[str],
        markdown: bool,
    ) -> None:
        """Send one text part. C2C/group/guild go through MessageToCreate
        so the daemon controls msg_seq; channel DMs have no seq concept
        and use the SDK's generic request with the official /dms route."""
        text = text[:MAX_MESSAGE_LENGTH]
        if scene == "dm":
            body = GuildMessageToCreate(
                content=text,
                msg_id=reply_to or "",
            )
            route = Route(
                "POST", "/dms/{guild_id}/messages", guild_id=chat_id
            )
            await self.api.request(route, body.to_dict())
            return
        msg = MessageToCreate(
            content="" if markdown else text,
            msg_type=2 if markdown else int(QQMessageType.TEXT),
            msg_id=reply_to or "",
            msg_seq=self.ledger.next_seq(reply_to) if reply_to else QQApiClient.next_msg_seq(),
            markdown=MarkdownContent(content=text) if markdown else None,
        )
        if scene == "c2c":
            result = await self.api.post_c2c_message(chat_id, msg)
        elif scene == "group":
            result = await self.api.post_group_message(chat_id, msg)
        elif scene == "guild":
            result = await self.api.post_guild_message(chat_id, msg)
        else:
            raise RuntimeError(f"text send not supported for scene {scene!r}")
        _track_own_message(scene, chat_id, result, text)

    async def _upload_media(self, scene: str, chat_id: str, item: dict) -> str:
        """Upload one local media file via the SDK; returns file_info."""
        kind = str(item.get("kind") or "")
        if kind not in MEDIA_KIND_TO_TYPE:
            raise ValueError(f"unknown media kind: {kind!r}")
        path = Path(str(item.get("path") or ""))
        if self.uploader is None:
            raise RuntimeError("media uploader unavailable (no http client)")
        return await self.uploader.upload(
            scene, chat_id, str(path), MEDIA_KIND_TO_TYPE[kind], path.name
        )

    async def _send_media_part(
        self,
        scene: str,
        chat_id: str,
        item: dict,
        *,
        text: str,
        reply_to: Optional[str],
        markdown: bool,
    ) -> None:
        """Send one rich-media (msg_type 7) message for C2C/group."""
        if scene not in ("c2c", "group"):
            raise RuntimeError(f"rich media not supported for scene {scene!r}")
        file_info = await self._upload_media(scene, chat_id, item)
        msg = MessageToCreate(
            content=text[:MAX_MESSAGE_LENGTH] if text and not markdown else "",
            msg_type=int(QQMessageType.RICH_MEDIA),
            msg_seq=self.ledger.next_seq(reply_to) if reply_to else QQApiClient.next_msg_seq(),
            msg_id=reply_to or "",
            media=MediaInfo(file_info=file_info),
            markdown=MarkdownContent(content=text[:MAX_MESSAGE_LENGTH]) if (text and markdown) else None,
        )
        if scene == "c2c":
            result = await self.api.post_c2c_message(chat_id, msg)
        else:
            result = await self.api.post_group_message(chat_id, msg)
        _track_own_message(scene, chat_id, result, text)

    @staticmethod
    def _validated_media(payload: dict) -> Optional[list]:
        """Return the payload's media list, or None if any entry is bad.

        Every entry must name a known kind and a local file that exists;
        a bad entry makes the whole payload unsendable (archived INVALID
        by the caller) rather than retrying forever.
        """
        media = payload.get("media") or []
        if not isinstance(media, list):
            return None
        for item in media:
            if not isinstance(item, dict):
                return None
            if str(item.get("kind") or "") not in MEDIA_KIND_TO_TYPE:
                return None
            path = Path(str(item.get("path") or ""))
            if not path.is_file():
                return None
        return media

    @staticmethod
    def _build_parts(payload: dict, media: list) -> list:
        """Flatten a reply payload into an ordered list of send parts.

        Each part is {"kind": "text", "text": ...} or
        {"kind": "media", "media": {...}, "text": ...}.  When media is
        present, the first text part rides along with the first media
        part (one platform message), the rest follow in order.
        """
        texts: list = []
        for key in ("reply", "content"):
            single = payload.get(key)
            if isinstance(single, str) and single.strip():
                texts.append(single.strip())
                break
        multi = payload.get("replies")
        if isinstance(multi, list):
            for item in multi:
                if isinstance(item, str) and item.strip():
                    texts.append(item.strip())
        parts: list = []
        if media:
            for idx, item in enumerate(media):
                parts.append({
                    "kind": "media",
                    "media": item,
                    "text": texts[0] if idx == 0 and texts else "",
                })
            for extra in texts[1:]:
                parts.append({"kind": "text", "text": extra})
        else:
            for text in texts:
                while len(text) > 1500:
                    cut = text.rfind("\n", 0, 1500)
                    if cut < 500:
                        cut = 1500
                    parts.append({"kind": "text", "text": text[:cut]})
                    text = text[cut:].lstrip("\n")
                if text:
                    parts.append({"kind": "text", "text": text})
        return parts

    async def _deliver_part(
        self,
        scene: str,
        chat_id: str,
        part: dict,
        *,
        reply_to: Optional[str],
        markdown: bool,
    ) -> None:
        if part["kind"] == "media":
            await self._send_media_part(
                scene,
                chat_id,
                part["media"],
                text=part.get("text", ""),
                reply_to=reply_to,
                markdown=markdown,
            )
        else:
            await self._send_text_part(
                scene,
                chat_id,
                part["text"],
                reply_to=reply_to,
                markdown=markdown,
            )

    async def outbox_loop(self) -> None:
        while True:
            try:
                for path in sorted(p for p in OUTBOX.glob("*.json") if not p.name.startswith(".")):
                    await self._handle_outbox_file(path)
            except Exception:
                logger.exception("outbox scan failed")
            await asyncio.sleep(OUTBOX_POLL_SECONDS)

    async def _handle_outbox_file(self, path: Path) -> None:
        msg_id = path.stem
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return  # still being written; retry on the next poll
        inbox_file = INBOX / f"{msg_id}.json"
        if not inbox_file.exists():
            logger.warning(
                "outbox %s has no matching inbox record; archiving as orphan",
                msg_id,
            )
            self._archive(msg_id, "ORPHAN")
            return
        try:
            record = json.loads(inbox_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            logger.exception("inbox record %s unreadable", msg_id)
            return
        scene0 = str(record.get("scene") or "c2c")
        window = float(self.cfg.get(
            "group_reply_window_seconds" if scene0 == "group"
            else "reply_window_seconds",
            270 if scene0 == "group" else 600))
        received_ts = _parse_iso(str(record.get("received_at", "")))
        age = time.time() - received_ts if received_ts is not None else float("inf")
        progress = self._progress().get(f"outbox:{msg_id}", {})
        sent_parts = int(progress.get("sent_parts", 0))

        if age > window:
            marker = "PARTIAL" if sent_parts else "EXPIRED"
            logger.warning(
                "reply for %s closed (age %.0fs > %.0fs, %d part(s) sent); archiving %s",
                msg_id, age, window, sent_parts, marker,
            )
            self._archive(msg_id, marker)
            return

        media = self._validated_media(payload)
        if media is None:
            logger.warning("outbox %s has invalid media entries; archiving", msg_id)
            self._archive(msg_id, "INVALID")
            return
        parts = self._build_parts(payload, media)
        if not parts:
            logger.warning("outbox %s has an empty reply; archiving as invalid", msg_id)
            self._archive(msg_id, "INVALID")
            return
        scene = str(record.get("scene") or "c2c")
        if scene in ("guild", "dm"):
            # Rich media cannot be uploaded for guild/dm; drop media parts'
            # attachments but keep any text riding on them.
            adjusted: list = []
            for part in parts:
                if part["kind"] == "media":
                    logger.warning("media skipped for scene %s (upload supports c2c/group only)", scene)
                    if part.get("text"):
                        adjusted.append({"kind": "text", "text": part["text"]})
                else:
                    adjusted.append(part)
            parts = adjusted
            if not parts:
                self._archive(msg_id, "INVALID")
                return
        chat_id = (
            record.get("chat_id")
            or record.get("group_openid")
            or record.get("user_openid")
        )
        markdown = bool(payload.get("markdown"))

        while sent_parts < len(parts):
            if not self.ledger.claim_slot(msg_id):
                logger.warning(
                    "reply budget for %s exhausted at %d/%d parts; archiving PARTIAL",
                    msg_id, sent_parts, len(parts),
                )
                self._archive(msg_id, "PARTIAL", note="reply budget exhausted")
                return
            part = parts[sent_parts]
            if sent_parts > 0:
                # Typing delay between segments, like a human.
                await asyncio.sleep(min(3.0, 0.4 + len(
                    str(part.get("text") or "")) * 0.05))
            try:
                await self._deliver_part(
                    scene, str(chat_id), part, reply_to=msg_id, markdown=markdown
                )
            except Exception as exc:
                if is_fatal_send_error(str(exc)) or any(
                    code in str(exc) for code in (
                        "40034005", "40034128", "40054005", "40034105",
                        "11253", "11265", "40062003", "40064004")):
                    logger.error(
                        "fatal send error for %s part %d: %s; archiving FAILED",
                        msg_id, sent_parts, exc,
                    )
                    self._archive(msg_id, "FAILED", note=str(exc)[:300])
                    return
                logger.exception(
                    "send failed for %s part %d; will retry until the window closes",
                    msg_id, sent_parts,
                )
                return  # slot stays claimed: the platform may have recorded the seq
            sent_parts += 1
            self._set_progress(f"outbox:{msg_id}", {"sent_parts": sent_parts})
        logger.info("sent reply for %s (%d part(s))", msg_id, len(parts))
        _bot_label = f"{self.cfg.get('bot_name') or 'AyaSanKo'}(机器人自己)"
        # DeepSeek replies were already recorded at queue time for
        # context ordering; only record here when that did not happen
        # (quick commands, agent replies).
        _already = any(r[2].get("source_msg_id") == msg_id
                       for r in self._recent)
        if not _already:
            for part in parts:
                text = _strip_annotations(_strip_internal_markers(
                    str(part.get("text") or "").strip()))
                if text and not text.startswith("<qqbot-at-user"):
                    self._recent.append((
                        time.time(), str(chat_id),
                        {"msg_id": f"bot:{msg_id}",
                         "source_msg_id": msg_id,
                         "sender_label": _bot_label,
                         "sender_label_clean": _clean_label(_bot_label),
                         "sender_openid": "",
                         "is_bot": True,
                         "mentions_bot": False,
                         "mentions_others": [],
                         "content_display": text,
                         "attachments": [],
                         "received_at": datetime.now(
                             timezone.utc).isoformat()},
                    ))
        self._archive(msg_id, "SENT")

    def _archive(self, msg_id: str, marker: str, note: str = "") -> None:
        DONE.mkdir(parents=True, exist_ok=True)
        inbox_file = INBOX / f"{msg_id}.json"
        outbox_file = OUTBOX / f"{msg_id}.json"
        if inbox_file.exists():
            inbox_file.rename(DONE / f"{msg_id}.json")
        if outbox_file.exists():
            outbox_file.rename(DONE / f"{msg_id}.reply.json")
        marker_body = {
            "marker": marker,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        if note:
            marker_body["note"] = note
        (DONE / f"{msg_id}.{marker}").write_text(
            json.dumps(marker_body, ensure_ascii=False), encoding="utf-8"
        )
        self._set_progress(f"outbox:{msg_id}", None)


    # -- actions (agent-driven API calls) --------------------------------
    # The agent drops {"action": <name>, "args": {...}} files into
    # actions/; the daemon executes the matching qqapi method and
    # writes done/<name>.result.json with {"ok": ..., "result"/"error"}.
    # Only the explicit whitelist below is reachable — no attribute
    # fishing on the client object.

    ACTION_NAMES = frozenset({
        "get_bot_info", "list_my_guilds",
        "send_c2c", "send_group", "send_guild", "send_dm",
        "send_typing", "ack_interaction",
        "recall_c2c", "recall_group", "recall_guild", "recall_dm",
        "upload_c2c_file", "upload_group_file", "create_dm",
        "get_guild", "list_channels", "get_channel", "create_channel",
        "modify_channel", "delete_channel", "get_channel_online_nums",
        "list_guild_members", "get_guild_member", "delete_guild_member",
        "mute_all", "mute_member",
        "list_roles", "create_role", "modify_role", "delete_role",
        "add_member_role", "remove_member_role",
        "get_channel_member_permissions", "modify_channel_member_permissions",
        "get_channel_role_permissions", "modify_channel_role_permissions",
        "create_announce", "delete_announce",
        "put_pin", "delete_pin", "list_pins",
        "create_schedule", "list_schedules", "get_schedule",
        "modify_schedule", "delete_schedule",
        "put_reaction", "delete_reaction", "list_reaction_users",
        "list_threads", "get_thread", "put_thread", "delete_thread",
        "start_audio", "end_audio", "set_mic_on", "set_mic_off",
        "get_guild_message_setting",
        # v3.2 additions from the api-v2 catalog reconciliation (2026-11-17):
        "get_guild_api_permission", "demand_guild_api_permission",
        "get_menu", "put_menu",
        "list_panels", "create_panel", "get_panel", "put_panel",
        "delete_panel", "put_panel_target",
        "upload_prepare_c2c", "upload_part_finish_c2c",
        "upload_prepare_group", "upload_part_finish_group",
        "stream_c2c_message",
        "get_group_info", "get_group_bot_state",
        "list_group_join_requests", "approve_group_join_request",
        "get_group_restrict_setting", "set_group_member_mutes",
        "list_join_strategies", "create_join_strategy",
        "modify_join_strategy", "delete_join_strategy",
        "execute_join_strategy", "set_join_strategy_whitelist",
        "list_group_members", "get_group_member",
        "batch_remove_group_members",
        "list_group_blacklist", "update_group_blacklist",
    })

    async def actions_loop(self) -> None:
        while True:
            try:
                if self.cfg.get("actions_enabled", True):
                    for path in sorted(ACTIONS.glob("*.json")):
                        if not path.name.startswith("."):
                            await self._handle_action_file(path)
            except Exception:
                logger.exception("actions scan failed")
            await asyncio.sleep(1.0)

    async def _handle_action_file(self, path: Path) -> None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return  # still being written; retry next poll
        name = str(payload.get("action") or "")
        args = payload.get("args") or {}
        result: dict = {"action": name, "at": datetime.now(timezone.utc).isoformat()}
        if name not in self.ACTION_NAMES or not isinstance(args, dict):
            result.update({"ok": False, "error": f"unknown or invalid action: {name!r}"})
        else:
            try:
                value = await getattr(self.qq, name)(**args)
                result.update({"ok": True, "result": value})
            except Exception as exc:
                result.update({"ok": False, "error": str(exc)[:500]})
        DONE.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(DONE / f"{path.stem}.result.json", result)
        try:
            path.unlink()
        except OSError:
            pass
        logger.info(
            "action %s -> %s", name, "ok" if result.get("ok") else result.get("error")
        )

    # -- proactive messages ----------------------------------------------

    async def proactive_loop(self) -> None:
        while True:
            try:
                if self.cfg.get("proactive_enabled", True):
                    for path in sorted(p for p in PROACTIVE.glob("*.json") if not p.name.startswith(".")):
                        await self._handle_proactive_file(path)
            except Exception:
                logger.exception("proactive scan failed")
            await asyncio.sleep(OUTBOX_POLL_SECONDS)

    async def _handle_proactive_file(self, path: Path) -> None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return  # still being written; retry on the next poll
        # Stale reconnect notice: queued while the gateway/process was
        # down and only picked up after a later restart. Archive it
        # instead of announcing a long-past disconnect to the group.
        if path.name.startswith("reconnect-"):
            max_age = float(self.cfg.get("reconnect_notice_max_age_seconds", 600))
            try:
                created = float(path.stem.split("-", 1)[1])
            except (IndexError, ValueError):
                created = path.stat().st_mtime
            age = time.time() - created
            if max_age > 0 and age > max_age:
                logger.info(
                    "reconnect notice %s is %.0fs old (> %.0fs); archiving EXPIRED",
                    path.name, age, max_age)
                self._archive_proactive(path, "EXPIRED", note=f"stale reconnect notice, age {age:.0f}s")
                return
        key = f"proactive:{path.name}"
        progress = self._progress().get(key, {})
        attempts = int(progress.get("attempts", 0))
        last_attempt = float(progress.get("last_attempt_ts", 0))
        delay = float(self.cfg["proactive_retry_delay_seconds"])
        if attempts and (time.time() - last_attempt) < delay:
            return  # still backing off between attempts

        scene = str(payload.get("scene") or "")
        target = str(payload.get("target") or "")
        markdown = bool(payload.get("markdown"))
        media = self._validated_media(payload)
        parts = self._build_parts(payload, media or [])
        wakeup = bool(payload.get("wakeup", False))
        if scene not in ("c2c", "group") or not target or media is None or not parts:
            logger.warning("proactive file %s is invalid; archiving as FAILED", path.name)
            self._archive_proactive(path, "FAILED", note="invalid payload")
            return

        # Interaction-recall sends claim their period before the first
        # attempt and release it only on a final failure, so a delivered
        # recall is never double-spent and a failed one is not lost.
        period: Optional[int] = progress.get("wakeup_period")
        if wakeup and scene == "c2c" and period is None and not attempts:
            period = self.wakeup.claim(target)
            if period is None:
                logger.warning(
                    "proactive file %s: wakeup period unavailable for target; archiving FAILED",
                    path.name,
                )
                self._archive_proactive(path, "FAILED", note="wakeup period unavailable")
                return
            progress["wakeup_period"] = period

        sent_parts = int(progress.get("sent_parts", 0))
        try:
            while sent_parts < len(parts):
                part = parts[sent_parts]
                if wakeup and scene == "c2c":
                    await self._send_wakeup_part(target, part, markdown=markdown)
                else:
                    await self._deliver_part(
                        scene, target, part, reply_to=None, markdown=markdown
                    )
                sent_parts += 1
        except Exception as exc:
            attempts += 1
            progress.update({
                "attempts": attempts,
                "sent_parts": sent_parts,
                "last_attempt_ts": time.time(),
                "last_error": str(exc)[:300],
            })
            self._set_progress(key, progress)
            if attempts >= int(self.cfg["proactive_retries"]) or is_fatal_send_error(str(exc)):
                # Log the platform error verbatim (HTTP status / biz code +
                # message) so quota problems are visible exactly as reported.
                logger.error(
                    "proactive send failed for %s after %d attempt(s): %s",
                    path.name, attempts, exc,
                )
                if period is not None:
                    self.wakeup.release(target, int(period))
                self._archive_proactive(path, "FAILED", note=str(exc)[:300])
            else:
                logger.warning(
                    "proactive send attempt %d failed for %s: %s",
                    attempts, path.name, exc,
                )
            return
        logger.info("proactive message sent from %s to %s/%s", path.name, scene, target)
        self._archive_proactive(path, "SENT")

    async def _send_wakeup_part(self, target: str, part: dict, *, markdown: bool) -> None:
        """Send one proactive part as an interaction recall (is_wakeup).

        Text only: the recall route is the plain message endpoint with
        the is_wakeup flag; media parts fall back to a normal proactive
        send for that part.
        """
        if part["kind"] != "text":
            await self._deliver_part(
                "c2c", target, part, reply_to=None, markdown=markdown
            )
            return
        route = Route("POST", "/v2/users/{openid}/messages", openid=target)
        body: dict = {
            "content": part["text"][:MAX_MESSAGE_LENGTH],
            "msg_type": 0,
            "is_wakeup": True,
        }
        res = await self.api.request(route, body)
        if not res:
            raise RuntimeError("wakeup send returned no result")

    def _archive_proactive(self, path: Path, marker: str, note: str = "") -> None:
        DONE.mkdir(parents=True, exist_ok=True)
        archived = DONE / f"{path.stem}.proactive.json"
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                payload = {}
            if note:
                payload["_error"] = note
            payload["_result"] = marker
            _write_json_atomic(archived, payload)
            path.unlink()
        marker_body = {
            "marker": marker,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        if note:
            marker_body["note"] = note
        (DONE / f"{path.stem}.{marker}").write_text(
            json.dumps(marker_body, ensure_ascii=False), encoding="utf-8"
        )
        self._set_progress(f"proactive:{path.name}", None)

    # -- heartbeat file ----------------------------------------------------

    def heartbeat_payload(self) -> dict:
        """One heartbeat.json record.

        ``gateway_ready`` / ``gateway_down_s`` let the external watchdog
        tell a dead gateway from a dead process: the heartbeat itself is
        written by a main-loop task and stays fresh even while the
        gateway is wedged, which used to hide the wedge for 10+ minutes.
        """
        down_s = 0
        if self.gateway_down_since is not None:
            down_s = round(time.monotonic() - self.gateway_down_since)
        return {
            "ts": time.time(),
            "pid": os.getpid(),
            "inbox_pending": sum(
                1 for p in INBOX.glob("*.json") if not p.name.startswith(".")
            ),
            "uptime_s": round(time.time() - self.started_at),
            "gateway_ready": bool(self.bot_openids),
            "gateway_down_s": down_s,
            "msg_inflight": getattr(self, "_msg_inflight", 0),
            "msg_timeouts": getattr(self, "_msg_timeouts", 0),
        }

    async def heartbeat_loop(self) -> None:
        interval = float(self.cfg["heartbeat_seconds"])
        while True:
            try:
                _write_json_atomic(STATE / "heartbeat.json",
                                   self.heartbeat_payload())
            except Exception:
                logger.exception("heartbeat write failed")
            await asyncio.sleep(interval)

    async def inbox_sweep_loop(self) -> None:
        """Archive inbox records nobody replied to within the window.

        Skipped group full-messages (and any message the agent chose not
        to answer) otherwise stay in inbox/ forever: _archive only ran
        when a reply file appeared, so inbox_pending grew without bound.
        """
        while True:
            try:
                window = float(self.cfg["reply_window_seconds"])
                now = time.time()
                for path in sorted(INBOX.glob("*.json")):
                    if path.name.startswith("."):
                        continue
                    if (OUTBOX / path.name).exists():
                        continue  # a reply is queued; outbox loop owns it
                    try:
                        record = json.loads(path.read_text(encoding="utf-8"))
                        received_ts = _parse_iso(str(record.get("received_at", "")))
                    except (json.JSONDecodeError, OSError):
                        received_ts = None
                    if received_ts is None:
                        try:
                            received_ts = path.stat().st_mtime
                        except OSError:
                            continue
                    if now - received_ts > window:
                        logger.info(
                            "inbox sweep: archiving unanswered %s (age %.0fs)",
                            path.stem, now - received_ts,
                        )
                        self._archive(path.stem, "SKIPPED",
                                      note="no reply within reply window")
            except Exception:
                logger.exception("inbox sweep failed")
            await asyncio.sleep(60)


def should_restart_gateway(
    *,
    healthy: bool,
    ever_ready: bool,
    down_since: Optional[float],
    now: float,
    threshold: float,
    last_restart: float,
    backoff: float,
) -> bool:
    """Pure decision rule for the in-process gateway recovery.

    True only when the gateway has been continuously down for at least
    ``threshold`` seconds, the daemon has been READY at least once
    (never fire during the initial connect), and the cooldown since
    the last restart attempt has passed.
    """
    if healthy or not ever_ready or down_since is None:
        return False
    if now - down_since < threshold:
        return False
    return now - last_restart >= backoff


async def restart_gateway_client(ws: Any, api: Any, loop: Any) -> bool:
    """Tear down the SDK WebSocket client and start a fresh one, in-process.

    Used by the gateway recovery loop and the admin restart action.
    The process, inbox/outbox queues and admin server all survive;
    only the gateway connection is rebuilt (the SDK resumes the stored
    session on the fresh client). Returns False when the restart could
    not even be attempted (e.g. the gateway URL cannot be fetched);
    the caller retries later with backoff.
    """
    try:
        await ws.async_stop()
    except Exception:
        logger.exception("gateway restart: async_stop failed; continuing")
    try:
        gateway_url = await api.get_gateway_url()
    except Exception:
        logger.exception("gateway restart: could not fetch gateway URL")
        return False
    try:
        ws.start(gateway_url, loop)
    except Exception:
        logger.exception("gateway restart: ws.start failed")
        return False
    logger.info("gateway restart: WS client restarted in-process")
    return True


async def main() -> int:
    for directory in (INBOX, OUTBOX, PROACTIVE, EVENTS, DONE, LOGS, STATE,
                      ACTIONS):
        directory.mkdir(parents=True, exist_ok=True)
    setup_logging()
    config = load_config()

    creds = load_credentials()
    if creds is None:
        logger.error(
            "credentials missing: QQBOT_APP_ID / QQBOT_APP_SECRET are not set. "
            "Put them in %s (KEY=VALUE lines) or export them in the environment. "
            "Exiting.",
            CREDENTIALS_FILE,
        )
        return 2
    app_id, secret = creds
    masked = "****" + app_id[-4:] if len(app_id) >= 4 else "****"
    logger.info("qq-bridge starting (app_id %s)", masked)

    http_client = httpx.AsyncClient(timeout=30.0)
    api = QQApiClient(app_id=app_id, client_secret=secret, log_tag="QQBridge")
    api.setup(http_client)
    bridge = Bridge(app_id, api, config, http_client=http_client)

    # Gateway liveness: heartbeat ACKs (and connect/ready events) refresh
    # this timestamp. See liveness_loop below.
    liveness = {"t": time.monotonic()}

    def _touch() -> None:
        liveness["t"] = time.monotonic()

    def _on_connected() -> None:
        _touch()
        logger.info("gateway connected")

    def _on_disconnected() -> None:
        logger.warning("gateway disconnected; immediate reconnect")
        _record_disconnect("gateway_disconnected")
        bridge.on_disconnected()
        bridge.immediate_reconnect = True

    def _on_ready(ready: Any) -> None:
        _touch()
        bridge.on_ready(ready)

    try:
        await api.ensure_token()
    except Exception:
        logger.exception("failed to obtain access token; check credentials/network")
        return 3
    try:
        gateway_url = await api.get_gateway_url()
    except Exception:
        logger.exception("failed to obtain gateway URL")
        return 3

    callbacks = WSCallbacks(
        on_message_event=bridge._guarded_message_event,
        on_interaction_event=bridge.on_interaction_event,
        on_connected=_on_connected,
        on_disconnected=_on_disconnected,
        on_fatal_error=lambda code, msg: (
            logger.error("gateway fatal error [%s]: %s", code, msg),
            _record_disconnect("gateway_fatal", f"[{code}] {msg}")),
        get_token=api.ensure_token_sync,
        get_gateway_url=api.get_gateway_url_sync,
        get_session=bridge.get_session,
        set_session=bridge.set_session,
        set_heartbeat_interval=lambda interval: logger.debug(
            "heartbeat interval %.0fs", interval
        ),
        clear_token=api.clear_token,
        fail_pending=lambda reason: (
            _record_disconnect("fail_pending", str(reason)),
            logger.warning(
                "pending requests failed: %s", reason)),
        on_ready=_on_ready,
        on_heartbeat_ack=_touch,
    )
    ws = BridgeWebSocket(callbacks=callbacks, log_tag="QQBridge")
    ws.lifecycle_handler = bridge.on_lifecycle_event

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    # Set by the admin restart-gateway action; the recovery loop below
    # performs the actual restart (it runs in the main loop, the admin
    # server runs in its own thread and must not touch the WS client).
    restart_event = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    ws.start(gateway_url, loop)

    async def liveness_loop() -> None:
        # The SDK's reconnect can wedge after a dropped gateway connection
        # (observed in production: overnight stalls of tens of minutes
        # after a single "Reconnecting" log line, bridge effectively
        # offline while the process looked alive). Heartbeat ACKs arrive
        # every heartbeat interval while the gateway is healthy; if none
        # (and no connect/ready) for the configured timeout, exit hard
        # and let the supervisor relaunch fresh.
        timeout = float(config["liveness_timeout_seconds"])
        while True:
            await asyncio.sleep(30)
            silent_for = time.monotonic() - liveness["t"]
            if silent_for > timeout:
                logger.error(
                    "gateway silent for %.0fs; exiting for supervisor restart",
                    silent_for,
                )
                os._exit(4)

    async def config_loop() -> None:
        while True:
            await asyncio.sleep(5)
            try:
                bridge.reload_config()
            except Exception:
                logger.exception("config reload check failed")

    async def gateway_recovery_loop() -> None:
        # The SDK's own reconnect sometimes wedges after a single
        # "Reconnecting" log line (observed in production: no further
        # attempts, no timeout, no thread exit; daemon alive but
        # gateway-dead for 10+ minutes while the heartbeat file stayed
        # fresh, so the external watchdog could not see the wedge).
        # If the gateway stays down past the threshold, restart the WS
        # client in-process instead of waiting for a process restart.
        threshold = float(config["gateway_recover_seconds"])
        if threshold <= 0:
            return
        last_restart = 0.0
        backoff = 60.0
        while True:
            await asyncio.sleep(0.05)
            if getattr(bridge, "immediate_reconnect", False):
                bridge.immediate_reconnect = False
                if bridge.ever_ready:
                    _down_since = bridge.gateway_down_since
                    logger.info("immediate gateway reconnect on disconnect")
                    try:
                        await asyncio.wait_for(
                            restart_gateway_client(ws, api, loop),
                            timeout=30)
                    except Exception:
                        logger.exception(
                            "immediate reconnect wedged; exiting for "
                            "supervisor relaunch")
                        os._exit(1)
                    asyncio.create_task(bridge._recover_inbox())
                    _last = _read_json(STATE / "last_group.json", {})
                    _down_s = (time.monotonic() - _down_since) if _down_since else 0
                    # Short blips (e.g. QQ session timeout, ~4s) stay silent;
                    # only announce real outages over 60s.
                    if _last.get("group_openid") and _down_s > 60:
                        _write_json_atomic(
                            PROACTIVE / f"reconnect-{int(time.time())}.json",
                            {"scene": "group",
                             "target": _last["group_openid"],
                             "replies": [_reconnect_notice()]})
                continue
            if restart_event.is_set():
                restart_event.clear()
                backoff = 60.0
                if bridge.ever_ready:
                    logger.info("gateway restart requested via admin API")
                    await restart_gateway_client(ws, api, loop)
                continue
            thread = getattr(ws, "_ws_thread", None)
            thread_alive = bool(thread is not None and thread.is_alive())
            healthy = bool(bridge.bot_openids) and thread_alive
            now = time.monotonic()
            if not should_restart_gateway(
                healthy=healthy,
                ever_ready=bridge.ever_ready,
                down_since=bridge.gateway_down_since,
                now=now,
                threshold=threshold,
                last_restart=last_restart,
                backoff=backoff,
            ):
                if healthy:
                    backoff = 60.0
                continue
            last_restart = now
            backoff = min(backoff * 2, 300.0)
            down_for = now - (bridge.gateway_down_since or now)
            logger.warning(
                "gateway down %.0fs; restarting WS client in-process",
                down_for,
            )
            ok = await restart_gateway_client(ws, api, loop)
            if ok:
                # Give the fresh client a full threshold to reach READY
                # before the next intervention is considered.
                bridge.gateway_down_since = now

    admin_server = None
    admin_port = int(config.get("admin_port", 0))
    if admin_port > 0:
        def _events_tail(n: int) -> list:
            events_file = EVENTS / "events.jsonl"
            if not events_file.is_file():
                return []
            lines = events_file.read_text(encoding="utf-8").splitlines()[-n:]
            out = []
            for line in lines:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
            return out

        def _put_config(patch: dict) -> tuple:
            merged, errors = sanitize_config(patch, bridge.cfg)
            if errors:
                return False, "; ".join(errors)
            persisted = {k: merged[k] for k in DEFAULT_CONFIG}
            _write_json_atomic(CONFIG_FILE, persisted)
            return True, "saved; hot reload applies it within seconds"

        def _queue_push(payload: dict) -> tuple:
            scene = str(payload.get("scene") or "")
            target = str(payload.get("target") or "")
            content = str(payload.get("content") or "")
            if scene not in ("c2c", "group") or not target or not content:
                return False, "need scene (c2c|group), target and content"
            name = f"admin-{int(time.time() * 1000)}.json"
            _write_json_atomic(
                PROACTIVE / name,
                {"scene": scene, "target": target, "content": content},
            )
            return True, f"queued as {name}"

        def _restart_gateway() -> tuple:
            # Only signals the recovery loop; the restart itself runs
            # in the main loop within seconds (the admin server must
            # not touch the WS client from its own thread).
            restart_event.set()
            return True, "gateway restart requested; WS client restarts in-process"

        facade = AdminFacade(
            status=lambda: {
                "pid": os.getpid(),
                "uptime_s": round(time.time() - bridge.started_at),
                "allow_count": len(bridge.cfg.get("allow_openids", [])),
                "inbox_pending": sum(1 for p in INBOX.glob("*.json")),
                "gateway_ready": bool(bridge.bot_openids),
            },
            get_config=lambda: dict(bridge.cfg),
            put_config=_put_config,
            events_tail=_events_tail,
            queue_push=_queue_push,
            restart_gateway=_restart_gateway,
        )
        token = ensure_token(STATE)
        admin_server = AdminServer(admin_port, token, facade)
        admin_server.start()
        logger.info("admin API listening on 127.0.0.1:%d", admin_port)

    watchers = [
        asyncio.create_task(bridge._warmup_judge()),
        asyncio.create_task(bridge.outbox_loop()),
        asyncio.create_task(bridge.proactive_loop()),
        asyncio.create_task(bridge.heartbeat_loop()),
        asyncio.create_task(bridge.inbox_sweep_loop()),
        asyncio.create_task(bridge.actions_loop()),
        asyncio.create_task(config_loop()),
        asyncio.create_task(liveness_loop()),
        asyncio.create_task(gateway_recovery_loop()),
    ]
    logger.info("qq-bridge running; watching %s and %s", OUTBOX, PROACTIVE)
    try:
        await stop_event.wait()
    finally:
        for watcher in watchers:
            watcher.cancel()
        # async_stop is the SDK's proper shutdown: it stops the WS
        # thread's loop and joins the thread. The old bare ws.stop()
        # is a coroutine that was never awaited (RuntimeWarning on
        # every shutdown) and never actually stopped anything.
        try:
            await ws.async_stop()
        except Exception:
            logger.exception("gateway async_stop failed during shutdown")
        logger.info("qq-bridge stopped")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
