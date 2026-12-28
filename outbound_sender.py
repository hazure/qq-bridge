"""QQ outbound transport. Bridge supplies SDK clients, ledger and tracking hooks."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path
from typing import Optional

from qqbot_agent_sdk import (
    MAX_MESSAGE_LENGTH, MEDIA_TYPE_FILE, MEDIA_TYPE_IMAGE, MEDIA_TYPE_VIDEO,
    MEDIA_TYPE_VOICE, QQApiClient, QQMessageType,
)
from qqbot_agent_sdk.api_client import Route
from qqbot_agent_sdk.dto import (
    GuildMessageToCreate,
    MarkdownContent,
    MediaInfo,
    MessageToCreate,
)
from features import (_id_digest, build_card_payload, build_stream_chunk,
                      card_fallback_markdown, markdown_to_plain,
                      safe_exception_summary, strip_platform_tags)
from plugin_core import offline_safe_mode

logger = logging.getLogger("qq-bridge")

MEDIA_KIND_TO_TYPE = {
    "image": MEDIA_TYPE_IMAGE,
    "video": MEDIA_TYPE_VIDEO,
    "voice": MEDIA_TYPE_VOICE,
    "file": MEDIA_TYPE_FILE,
}

def _sanitize_outbound(text: str, allow_at_user: bool = False) -> str:
    raw = str(text or "")
    cleaned = strip_platform_tags(raw, allow_at_user=allow_at_user)
    if cleaned != raw:
        logger.warning(
            "outbound text sanitized: removed %d platform/control char(s)",
            len(raw) - len(cleaned))
    return cleaned


class OutboundSender:
    """Message delivery mixin. Queue ownership and retry policy stay in Bridge."""

    def _require_online(self):
        if offline_safe_mode(getattr(self, 'cfg', {})):
            raise PermissionError('offline_safe: QQ outbound disabled')

    async def _ack_interaction(self, event_id):
        self._require_online()
        await self.api.acknowledge_interaction(event_id, code=0)

    async def _dispatch_action(self, name, args):
        self._require_online()
        allowed = self.cfg.get('action_allowlist')
        if (name not in self.ACTION_NAMES or self.cfg.get('actions_enabled') is not True
                or not isinstance(allowed, list) or name not in allowed
                or name.startswith('upload_')):
            raise PermissionError('action disabled')

        def clean(value):
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items()}
            if isinstance(value, list):
                return [clean(v) for v in value]
            return _sanitize_outbound(value) if isinstance(value, str) else value

        if name.startswith('recall_'):
            return await self._retractions.recall_action(name, args)
        args = clean(args)
        result = await getattr(self.qq, name)(**args)
        if name == 'stream_c2c_message':
            body = args.get('body') or {}
            if not body.get('stream_msg_id'):
                self._track_own_message('c2c', args.get('openid'), result,
                                        body.get('content_raw'), source_msg_id=body.get('msg_id'))
        key = {'send_group': 'group_openid', 'send_c2c': 'openid',
               'send_guild': 'channel_id', 'send_dm': 'guild_id'}.get(name)
        if key:
            self._track_own_message(name.removeprefix('send_'), args.get(key), result,
                                    args.get('content'), source_msg_id=args.get('msg_id'))
        return result

    async def _send_proactive_part(self, scene, target, part, *, wakeup, markdown):
        self._require_online()
        if not self.cfg.get('proactive_enabled', True):
            raise PermissionError('proactive disabled')
        if wakeup and scene == 'c2c':
            return await self._send_wakeup_part(target, part, markdown=markdown)
        return await self._deliver_part(scene, target, part, reply_to=None, markdown=markdown)

    async def _send_stream_chunk(self, user_openid: str,
                                 state: dict, content: str,
                                 done: bool = False) -> None:
        """One QQ stream_messages chunk (replace mode).  Raises
        on failure; caller downgrades to whole-segment send."""
        self._require_online()
        content = _sanitize_outbound(content)
        body = build_stream_chunk(
            content, state["index"], state["msg_id"],
            state["seq"], done=done,
            stream_msg_id=state.get("stream_msg_id") or "",
            markdown=bool(state.get("markdown")))
        route = Route("POST",
                      "/v2/users/{user_id}/stream_messages",
                      user_id=user_openid)
        try:
            result = await self.api.request(route, body)
        except Exception as exc:
            self._record_qq_error("stream_c2c", exc, content)
            raise
        state["index"] += 1
        state["sent_text"] = content
        if isinstance(result, dict) and result.get("id"):
            state["stream_msg_id"] = str(result["id"])
            self._track_own_message("c2c", user_openid, result, content,
                               source_msg_id=state["msg_id"])

    async def _send_typing(self, user_openid: str, msg_id: str) -> None:
        """Best-effort typing indicator for C2C conversations."""
        self._require_online()
        try:
            await self.api.send_typing(user_openid, msg_id)
        except Exception:
            logger.debug("send_typing failed for msg_fp=%s",
                         _id_digest(msg_id), exc_info=True)


    async def _post_raw_message(self, scene: str, chat_id: str,
                                body: dict):
        """Raw POST /v2/{users|groups}/{id}/messages — used when
        the body needs fields the SDK DTO lacks (message_reference
        quote bubble, card, stream)."""
        route = Route(
            "POST",
            "/v2/users/{user_id}/messages" if scene == "c2c"
            else "/v2/groups/{group_id}/messages",
            **({"user_id": chat_id} if scene == "c2c"
               else {"group_id": chat_id}))
        try:
            return await self.api.request(route, body)
        except Exception as exc:
            self._record_qq_error(
                f"post_{scene}_message_raw", exc,
                str(body.get("content") or
                    (body.get("markdown") or {}).get("content")
                    or ""))
            raise

    async def _send_text_part(
        self,
        scene: str,
        chat_id: str,
        text: str,
        *,
        reply_to: Optional[str],
        markdown: bool,
        quote_ref: str = "",
        track: bool = True,
        allow_at_user: bool = False,
    ) -> None:
        """Send one text part. C2C/group/guild go through MessageToCreate
        so the daemon controls msg_seq; channel DMs have no seq concept
        and use the SDK's generic request with the official /dms route.

        ``allow_at_user`` is only for messages whose @ tag was built by
        trusted daemon code (feedback fix notices); ordinary replies,
        proactive payloads and user/model text never opt in."""
        self._require_online()
        text = _sanitize_outbound(
            text, allow_at_user=allow_at_user)[:MAX_MESSAGE_LENGTH]
        if scene == "dm":
            body = GuildMessageToCreate(
                content=text,
                msg_id=reply_to or "",
            )
            route = Route(
                "POST", "/dms/{guild_id}/messages", guild_id=chat_id
            )
            try:
                result = await self.api.request(route, body.to_dict())
            except Exception as exc:
                self._record_qq_error("post_dm_message", exc, text)
                raise
            if track:
                self._track_own_message(scene, chat_id, result, text, source_msg_id=reply_to or "")
            return
        # One msg_seq for the attempt and its plain downgrade:
        # a markdown rejection must not burn a second seq or
        # lose the message (fb-487967f4).
        seq = self.ledger.next_seq(reply_to) if reply_to \
            else QQApiClient.next_msg_seq()

        async def _post(md: bool, body_text: str, quote: str = ""):
            body_text = _sanitize_outbound(
                body_text, allow_at_user=allow_at_user)
            if quote and scene in ("c2c", "group"):
                body: dict = {
                    "msg_type": 2 if md else 0,
                    "msg_seq": seq,
                    "message_reference": {"message_id": quote},
                }
                if reply_to:
                    body["msg_id"] = reply_to
                if md:
                    body["markdown"] = {"content": body_text}
                else:
                    body["content"] = body_text
                return await self._post_raw_message(
                    scene, chat_id, body)
            msg = MessageToCreate(
                content="" if md else body_text,
                msg_type=2 if md else int(QQMessageType.TEXT),
                msg_id=reply_to or "",
                msg_seq=seq,
                markdown=MarkdownContent(content=body_text)
                if md else None,
            )
            if scene == "c2c":
                return await self.api.post_c2c_message(chat_id, msg)
            if scene == "group":
                return await self.api.post_group_message(chat_id, msg)
            if scene == "guild":
                return await self.api.post_guild_message(chat_id, msg)
            raise RuntimeError(
                f"text send not supported for scene {scene!r}")

        # Downgrade ladder, same msg_id/msg_seq, message never
        # lost: markdown+quote -> plain+quote -> plain.
        attempts = [(markdown, text, quote_ref)]
        if markdown:
            attempts.append(
                (False, markdown_to_plain(text), quote_ref))
        if quote_ref:
            attempts.append((False, markdown_to_plain(text)
                             if markdown else text, ""))
        result = None
        for i, (_md, _txt, _q) in enumerate(attempts):
            try:
                result = await _post(_md, _txt, _q)
                break
            except Exception as exc:
                if i == len(attempts) - 1:
                    self._record_qq_error(
                        f"post_{scene}_message", exc, text)
                    raise
                error_type, error_summary = safe_exception_summary(exc)
                logger.warning(
                    "text send attempt %d failed (error_type=%s summary=%s); "
                    "downgrading, same msg_id/msg_seq",
                    i, error_type, error_summary)
        if track:
            self._track_own_message(scene, chat_id, result, text, source_msg_id=reply_to or "")

    async def _upload_media(self, scene: str, chat_id: str, item: dict) -> str:
        """Upload one local media file via the SDK; returns file_info."""
        kind = str(item.get("kind") or "")
        if kind not in MEDIA_KIND_TO_TYPE:
            raise ValueError(f"unknown media kind: {kind!r}")
        path = Path(str(item.get("path") or ""))
        if self.uploader is None:
            raise RuntimeError("media uploader unavailable (no http client)")
        self._require_online()
        def upload_name():
            if not path.is_file():
                raise ValueError('media file unavailable')
            with path.open('rb') as fh:
                digest = hashlib.file_digest(fh, 'sha256').hexdigest()
            suffix = path.suffix.lower()
            return digest + (suffix if re.fullmatch(r'\.[a-z0-9]{1,8}', suffix) else '')

        name = await asyncio.to_thread(upload_name)
        try:
            return await self.uploader.upload(
                scene, chat_id, str(path),
                MEDIA_KIND_TO_TYPE[kind], name)
        except Exception as exc:
            self._record_qq_error(
                f"upload_{scene}_{kind}", exc, name)
            raise

    async def _send_media_part(
        self,
        scene: str,
        chat_id: str,
        item: dict,
        *,
        text: str,
        reply_to: Optional[str],
        markdown: bool,
        quote_ref: str = "",
    ) -> None:
        """Send one rich-media (msg_type 7) message for C2C/group."""
        text = _sanitize_outbound(text)
        if scene not in ("c2c", "group"):
            raise RuntimeError(f"rich media not supported for scene {scene!r}")
        file_info = await self._upload_media(scene, chat_id, item)
        seq = self.ledger.next_seq(reply_to) if reply_to \
            else QQApiClient.next_msg_seq()

        async def _post(md: bool, body_text: str, quote: str = ""):
            body_text = _sanitize_outbound(body_text)
            if quote:
                body: dict = {
                    "msg_type": int(QQMessageType.RICH_MEDIA),
                    "msg_seq": seq,
                    "media": {"file_info": file_info},
                    "message_reference": {"message_id": quote},
                }
                if reply_to:
                    body["msg_id"] = reply_to
                if body_text and md:
                    body["markdown"] = {
                        "content": body_text[:MAX_MESSAGE_LENGTH]}
                elif body_text:
                    body["content"] = body_text[:MAX_MESSAGE_LENGTH]
                return await self._post_raw_message(
                    scene, chat_id, body)
            msg = MessageToCreate(
                content=body_text[:MAX_MESSAGE_LENGTH]
                if body_text and not md else "",
                msg_type=int(QQMessageType.RICH_MEDIA),
                msg_seq=seq,
                msg_id=reply_to or "",
                media=MediaInfo(file_info=file_info),
                markdown=MarkdownContent(
                    content=body_text[:MAX_MESSAGE_LENGTH])
                if (body_text and md) else None,
            )
            if scene == "c2c":
                return await self.api.post_c2c_message(chat_id, msg)
            return await self.api.post_group_message(chat_id, msg)

        attempts = [(markdown, text, quote_ref)]
        if markdown:
            attempts.append(
                (False, markdown_to_plain(text), quote_ref))
        if quote_ref:
            attempts.append((False, markdown_to_plain(text)
                             if markdown else text, ""))
        result = None
        for i, (_md, _txt, _q) in enumerate(attempts):
            try:
                result = await _post(_md, _txt, _q)
                break
            except Exception as exc:
                if i == len(attempts) - 1:
                    self._record_qq_error(
                        f"post_{scene}_media", exc, text)
                    raise
                error_type, error_summary = safe_exception_summary(exc)
                logger.warning(
                    "media send attempt %d failed (error_type=%s summary=%s); "
                    "downgrading, same msg_id/msg_seq/file_info",
                    i, error_type, error_summary)
        self._track_own_message(scene, chat_id, result, text, source_msg_id=reply_to or "")

    async def _send_card_part(
        self,
        scene: str,
        chat_id: str,
        card: dict,
        *,
        reply_to: Optional[str],
        quote_ref: str = "",
    ) -> None:
        """Send one msg_type=8 image-text card (raw body: the SDK
        MessageToCreate has no card field).  No pic_url -> official
        tuwen cards require one, so send the markdown fallback
        directly instead of a doomed request."""
        self._require_online()
        fallback = _sanitize_outbound(
            str(card.get("fallback_markdown") or "")) \
            or card_fallback_markdown(
                _sanitize_outbound(str(card.get("title") or "")),
                _sanitize_outbound(str(card.get("description") or "")),
                _sanitize_outbound(str(card.get("url") or "")),
                _sanitize_outbound(str(card.get("pic_url") or "")))
        if scene not in ("c2c", "group") or not card.get("pic_url"):
            await self._send_text_part(
                scene, chat_id, fallback,
                reply_to=reply_to, markdown=True,
                quote_ref=quote_ref)
            return
        seq = self.ledger.next_seq(reply_to) if reply_to \
            else QQApiClient.next_msg_seq()
        body = build_card_payload(
            _sanitize_outbound(str(card.get("title") or "")),
            _sanitize_outbound(str(card.get("description") or "")),
            _sanitize_outbound(str(card.get("url") or "")),
            _sanitize_outbound(str(card.get("pic_url") or "")))
        body["msg_seq"] = seq
        if reply_to:
            body["msg_id"] = reply_to
        if quote_ref:
            body["message_reference"] = {"message_id": quote_ref}
        try:
            result = await self._post_raw_message(
                scene, chat_id, body)
        except Exception as exc:
            error_type, error_summary = safe_exception_summary(exc)
            logger.warning(
                "card send failed (error_type=%s summary=%s); downgrading "
                "to markdown link, same msg_id", error_type, error_summary)
            await self._send_text_part(
                scene, chat_id, fallback,
                reply_to=reply_to, markdown=True,
                quote_ref=quote_ref)
            return
        self._track_own_message(
            scene, chat_id, result,
            f"[图文卡片:{card.get('title')}]", source_msg_id=reply_to or "")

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
                texts.append(_sanitize_outbound(single.strip()))
                break
        multi = payload.get("replies")
        if isinstance(multi, list):
            for item in multi:
                if isinstance(item, str) and item.strip():
                    texts.append(_sanitize_outbound(item.strip()))
        parts: list = []
        card = payload.get("card")
        if isinstance(card, dict) and card.get("url"):
            parts.append({"kind": "card", "card": card, "text": ""})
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
        quote_ref: str = "",
        allow_at_user: bool = False,
    ) -> None:
        if part["kind"] == "card":
            await self._send_card_part(
                scene, chat_id, part["card"], reply_to=reply_to,
                quote_ref=quote_ref)
        elif part["kind"] == "media":
            try:
                await self._send_media_part(
                    scene,
                    chat_id,
                    part["media"],
                    text=part.get("text", ""),
                    reply_to=reply_to,
                    markdown=markdown,
                    quote_ref=quote_ref,
                )
            except Exception as exc:
                # Media upload/send rejection must not lose the
                # message: voice downgrades to the spoken text,
                # video/file to the link text.  Media without a
                # fallback keeps the retry path.
                fallback = str(
                    part["media"].get("fallback_text") or "")
                if not fallback:
                    raise
                error_type, error_summary = safe_exception_summary(exc)
                logger.warning(
                    "%s send failed (error_type=%s summary=%s); "
                    "downgrading to text",
                    part["media"].get("kind"), error_type, error_summary)
                await self._send_text_part(
                    scene, chat_id, fallback,
                    reply_to=reply_to, markdown=False,
                    quote_ref=quote_ref)
        else:
            await self._send_text_part(
                scene,
                chat_id,
                part["text"],
                reply_to=reply_to,
                markdown=markdown,
                quote_ref=quote_ref,
                allow_at_user=allow_at_user,
            )

    async def _send_wakeup_part(self, target: str, part: dict, *, markdown: bool) -> None:
        """Send one proactive part as an interaction recall (is_wakeup).

        Text only: the recall route is the plain message endpoint with
        the is_wakeup flag; media parts fall back to a normal proactive
        send for that part.
        """
        self._require_online()
        if part["kind"] != "text":
            await self._deliver_part(
                "c2c", target, part, reply_to=None, markdown=markdown
            )
            return
        route = Route("POST", "/v2/users/{openid}/messages", openid=target)
        body: dict = {
            "content": _sanitize_outbound(part["text"])[:MAX_MESSAGE_LENGTH],
            "msg_type": 0,
            "is_wakeup": True,
        }
        try:
            result = await self.api.request(route, body)
        except Exception as exc:
            self._record_qq_error(
                "post_c2c_wakeup", exc, part["text"])
            raise
        if not result:
            raise RuntimeError("wakeup send returned no result")
        self._track_own_message('c2c', target, result, body['content'])
