"""QQ retraction, durable command bindings and source-linked storage."""
import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from weakref import WeakValueDictionary

from features import (AsyncJsonlWriter, _state_lock, _write_json_atomic,
                      log_exception_summary, retract_turn)
from plugin_core import offline_safe_mode

logger = logging.getLogger('qq-bridge')
_CHAT_KEYS = {'group': 'group_openid', 'c2c': 'openid',
              'guild': 'channel_id', 'dm': 'guild_id'}
_META = '__retractions__'
_locks = WeakValueDictionary()
_RETENTION = 30 * 86400


def _definitely_rejected(exc):
    # SDK 1.2.2 wraps timeouts in RuntimeError too. Only retry a refused
    # connection or an explicit client rejection, never an ambiguous result.
    if isinstance(exc, ConnectionRefusedError):
        return True
    match = re.match(r'^QQ Bot API error \[(4\d\d)\] ', str(exc))
    return isinstance(exc, RuntimeError) and match is not None and match[1] != '408'


def _entries(data, chat_id):
    return [e for e in data.get(chat_id, []) if isinstance(e, dict) and e.get('id')]


def _matches(entry, scene, target):
    return entry.get('scene') == scene and str(entry['id']) == target


def _journal(data, scene, chat_id):
    # Old readers only look up the list under the actual chat ID.
    chats = data.setdefault(_META, {}).setdefault(scene, {})
    journal = chats.setdefault(chat_id, {'commands': {}, 'targets': {}})
    cutoff = time.time() - _RETENTION
    targets = journal['targets']
    expired = {key for key, job in targets.items() if job['status'] == 'done'
               and job.setdefault('completed_at', time.time()) < cutoff}
    for target in expired:
        del targets[target]
    for command, target in list(journal['commands'].items()):
        if target in expired:
            del journal['commands'][command]
    empty = journal.setdefault('empty', {})
    for command in list(empty):
        if empty[command] < cutoff:
            del empty[command]
    return journal


class RetractHandler:
    def __init__(self, state_dir, cfg, qq):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / 'own_messages.json'
        self.cfg = cfg
        self.qq = qq
        self._writer = None

    def _load(self):
        # Never overwrite bindings after a transient read error or corrupt JSON.
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError('invalid tracking state')
        return data

    def track_own_message(self, scene, chat_id, result, text='', source_msg_id=''):
        """Best effort: tracking failure must never fail a completed send."""
        if (scene not in _CHAT_KEYS or not chat_id or chat_id == _META
                or not isinstance(result, dict)):
            return
        try:
            message_id = str(result.get('id') or result.get('message_id') or '')
            if not message_id:
                return
            ext = result.get('ext_info') or {}
            ref_idx = str(ext.get('ref_idx') or '') if isinstance(ext, dict) else ''
            with _state_lock(self.path):
                data = self._load()
                targets = data.get(_META, {}).get(scene, {}).get(chat_id, {}).get('targets', {})
                if targets.get(message_id, {}).get('status') in ('pending_cleanup', 'done'):
                    return
                entries = [e for e in _entries(data, chat_id)
                           if not _matches(e, scene, message_id)]
                entries.append({
                    'id': message_id, 'scene': scene,
                    'at': datetime.now(timezone.utc).isoformat(),
                    'preview': str(text or '')[:60],
                    'source_msg_id': str(source_msg_id or ''), 'ref_idx': ref_idx,
                })
                data[chat_id] = entries[-20:]
                _write_json_atomic(self.path, data)
        except Exception as exc:
            logger.warning('own-message tracking failed: %s', type(exc).__name__)

    def own_messages(self, scene, chat_id):
        with _state_lock(self.path):
            return [e for e in _entries(self._load(), chat_id) if e.get('scene') == scene]

    def pop_last_own_message(self, chat_id):
        """Compatibility only; production recalls remove by ID after confirmation."""
        with _state_lock(self.path):
            data = self._load()
            entries = _entries(data, chat_id)
            if not entries:
                return None
            last = entries.pop()
            data[chat_id] = entries
            _write_json_atomic(self.path, data)
            return last

    def write_decision(self, record, row):
        if self._writer is None:
            cfg = self.cfg or {}
            self._writer = AsyncJsonlWriter(
                self.state_dir / 'decisions.jsonl', batch=1,
                max_bytes=int(cfg.get('decisions_log_max_bytes', 5000000)),
                backups=int(cfg.get('decisions_log_backups', 2)))
        row['chat_id'] = (record.get('group_openid') or record.get('chat_id')
                          or record.get('user_openid') or row.get('chat_id'))
        row['msg_id'] = record.get('msg_id') or row.get('msg_id')
        self._writer.write(row)

    def latency_stats(self):
        return self._writer.latency_stats() if self._writer else {}

    async def recall_action(self, name, args):
        scene = name.removeprefix('recall_')
        key = _CHAT_KEYS[scene]
        allowed = {key, 'message_id'}
        if scene in ('guild', 'dm'):
            allowed.add('hidetip')
        if (not isinstance(args, dict) or not {key, 'message_id'} <= args.keys()
                or args.keys() - allowed
                or not isinstance(args.get('hidetip', False), bool)):
            raise ValueError('invalid recall arguments')
        return await self.recall(scene, args[key], args['message_id'],
                                 hidetip=args.get('hidetip', False))

    def _validate(self, scene, chat_id, msg_id):
        if offline_safe_mode(self.cfg):
            raise PermissionError('offline_safe: QQ recall disabled')
        if scene not in _CHAT_KEYS or chat_id == _META:
            raise ValueError('invalid recall scene or chat')
        for value in (chat_id, msg_id):
            if (not isinstance(value, str) or not value.strip() or value in ('.', '..')
                    or any(c in value for c in '/\\?#\r\n')):
                raise ValueError('invalid recall identifier')

    def _lock(self, scene, chat_id, phase):
        # Shared across Bridge instances on the daemon loop. Only async locks
        # span QQ I/O; a send can still append to the file while QQ is busy.
        key = (asyncio.get_running_loop(), self.path, scene, chat_id, phase)
        return _locks.setdefault(key, asyncio.Lock())

    async def recall_last_own(self, record, *, on_bound=None):
        scene, chat_id, command = (record.get(k) for k in ('scene', 'chat_id', 'msg_id'))
        self._validate(scene, chat_id, command)
        # Coalesce even when the in-flight request fails. A later, independent
        # retry can still use the durable binding.
        command_lock = self._lock(scene, chat_id, ('command', command))
        if command_lock.locked():
            return 'in_progress'
        async with command_lock, self._lock(scene, chat_id, 'selection'):
            try:
                with _state_lock(self.path):
                    data = self._load()
                    journal = _journal(data, scene, chat_id)
                    commands, targets = journal['commands'], journal['targets']
                    if command in journal['empty']:
                        return 'duplicate'
                    target = commands.get(command)
                    if record.get('bound_target') and target != record['bound_target']:
                        # Missing/expired journal must never rebind a persisted task.
                        return 'uncertain'
                    if target is None:
                        last = next((e for e in reversed(_entries(data, chat_id))
                                     if e.get('scene') == scene), None)
                        if not last:
                            journal['empty'][command] = time.time()
                            _write_json_atomic(self.path, data)
                            return 'empty'
                        target = commands[command] = str(last['id'])
                        targets.setdefault(target, {'status': 'bound',
                                                    'source_msg_id': last.get('source_msg_id')})
                        _write_json_atomic(self.path, data)
                    if targets[target]['status'] == 'done':
                        return 'duplicate'
                if on_bound:
                    on_bound(target)
                await self.recall(scene, chat_id, target)
                return 'recalled'
            except PendingCleanup:
                return 'pending_cleanup'
            except UncertainRecall:
                return 'uncertain'
            except Exception as exc:
                logger.warning('own recall failed: %s', type(exc).__name__)
                return 'failed'

    async def recall(self, scene, chat_id, msg_id, *, hidetip=False):
        self._validate(scene, chat_id, msg_id)
        async with self._lock(scene, chat_id, 'execution'):
            with _state_lock(self.path):
                data = self._load()
                targets = _journal(data, scene, chat_id)['targets']
                if msg_id not in targets:
                    own = next((e for e in _entries(data, chat_id)
                                if _matches(e, scene, msg_id)), None)
                    source = own.get('source_msg_id') if own else msg_id
                    targets[msg_id] = {'status': 'bound', 'source_msg_id': source}
                    _write_json_atomic(self.path, data)
                job = targets[msg_id]
            if job['status'] == 'done':
                return None
            result = None
            if job['status'] in ('requesting', 'uncertain'):
                logger.error('recall outcome unknown; operator reconciliation required')
                raise UncertainRecall()
            if job['status'] not in ('bound', 'pending_cleanup'):
                raise ValueError('unknown recall state')
            if job['status'] == 'bound':
                method = getattr(self.qq, 'recall_' + scene)
                kwargs = {'hidetip': hidetip} if scene in ('guild', 'dm') else {}
                self._confirm(scene, chat_id, msg_id, 'uncertain')
                try:
                    result = await method(chat_id, msg_id, **kwargs)
                except Exception as exc:
                    if not _definitely_rejected(exc):
                        raise UncertainRecall() from exc
                    self._confirm(scene, chat_id, msg_id, 'bound')
                    raise
            try:
                if job['status'] == 'bound':
                    try:
                        self._confirm(scene, chat_id, msg_id, 'pending_cleanup')
                    except Exception:
                        # Independent receipt if replacing the tracking file failed.
                        _write_json_atomic(self._receipt(scene, chat_id, msg_id), {'ok': True})
                        raise
                self._cleanup(scene, chat_id, msg_id, job)
            except Exception as exc:
                logger.error('recall cleanup pending: %s', type(exc).__name__)
                raise PendingCleanup('local recall cleanup pending') from None
            return result

    def _receipt(self, scene, chat_id, target):
        import hashlib
        key = json.dumps([scene, chat_id, target]).encode()
        return self.state_dir / ('recall-' + hashlib.sha256(key).hexdigest() + '.receipt')

    async def recover_pending(self):
        """Never issue a platform request from background recovery."""
        with _state_lock(self.path):
            meta = self._load().get(_META, {})
        for scene, chats in meta.items():
            for chat, journal in chats.items():
                for target, job in journal['targets'].items():
                    if job['status'] not in ('pending_cleanup', 'requesting', 'uncertain'):
                        continue
                    lock = self._lock(scene, chat, 'execution')
                    if lock.locked():
                        continue
                    receipt = self._receipt(scene, chat, target)
                    try:
                        async with lock:
                            if job['status'] != 'pending_cleanup':
                                if (not receipt.is_file() or receipt.is_symlink() or
                                        json.loads(receipt.read_text(encoding='utf-8')) != {'ok': True}):
                                    logger.error('unconfirmed QQ recall; operator review required')
                                    continue
                                self._confirm(scene, chat, target, 'pending_cleanup')
                            self._cleanup(scene, chat, target, job)
                            receipt.unlink(missing_ok=True)
                    except (OSError, ValueError, PendingCleanup) as exc:
                        log_exception_summary(
                            logger, 'local recall recovery deferred', exc)

    def _cleanup(self, scene, chat, target, job):
        source_msg_id = job.get('source_msg_id')
        if isinstance(source_msg_id, str) and source_msg_id.strip():
            retract_turn(self.state_dir, None, chat_id=chat, msg_id=source_msg_id, reason='user_recall')
        self._confirm(scene, chat, target, 'done')

    def _confirm(self, scene, chat_id, target, status):
        with _state_lock(self.path):
            data = self._load()
            job = _journal(data, scene, chat_id)['targets'][target]
            job['status'] = status
            if status == 'pending_cleanup' and chat_id in data:
                data[chat_id] = [e for e in _entries(data, chat_id)
                                 if not _matches(e, scene, target)]
            if status == 'done':
                job['completed_at'] = time.time()
                job.pop('source_msg_id', None)
            _write_json_atomic(self.path, data)


class UncertainRecall(Exception):
    """Remote outcome cannot be inferred from local state."""


class PendingCleanup(Exception):
    """QQ confirmed the withdrawal; only local work remains."""
