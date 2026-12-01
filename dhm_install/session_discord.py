"""Passive standalone Discord producer and one-attempt projection transport."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPSConnection
import json
import re
from urllib.parse import urlsplit
from uuid import uuid4

from .discord import API, CallError, DiscordAPI, SetupError, obj, objects, snowflake
from .session_sync import Attachment, Binding, Intent, MAX_FILE, MAX_TURN, SessionSync, SyncRefused, Turn

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# Never use proxy_url or forward a bot token to the CDN.
_CDN = frozenset({'cdn.discordapp.com', 'media.discordapp.net'})
_MARKER = re.compile(r'\n\[dhm:([a-f0-9]{32}):([a-f0-9]{64}):([a-f0-9]{64})\]\Z')
_UNKNOWN_MESSAGE = 10008


def _version(value):
    if value is None:
        return 0
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.utcoffset() is None:
            raise ValueError
        elapsed = timestamp - _EPOCH
        return (elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds
    except (TypeError, ValueError):
        raise SyncRefused('Invalid Discord edit timestamp') from None


def _multipart(payload, files):
    encoded = json.dumps(payload, ensure_ascii=True).encode()
    if not files:
        return encoded, 'application/json'
    # Filenames supplied here are generated ASCII names, never user headers.
    boundary = f'dhm-{uuid4().hex}'
    parts = [b'Content-Disposition: form-data; name="payload_json"\r\n'
             b'Content-Type: application/json\r\n\r\n' + encoded]
    for i, file in enumerate(files):
        name = payload['attachments'][i]['filename']
        parts.append((f'Content-Disposition: form-data; name="files[{i}]"; filename="{name}"\r\n'
                      'Content-Type: application/octet-stream\r\n\r\n').encode() + file.body)
    delim = f'--{boundary}'.encode()
    data = b''.join(delim + b'\r\n' + part + b'\r\n' for part in parts) + delim + b'--\r\n'
    return data, f'multipart/form-data; boundary={boundary}'


def download(raw: dict, thread: str, *, connect=HTTPSConnection) -> bytes:
    attachment = snowflake(raw.get('id'))
    size = raw.get('size')
    if type(size) is not int or not 0 <= size <= MAX_FILE:
        raise SyncRefused('Discord attachment exceeds local limits')
    url = raw.get('url')
    if not isinstance(url, str) or not re.fullmatch(r'[!-~]{1,2048}', url):
        raise SyncRefused('Invalid Discord attachment URL')
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc not in _CDN or parsed.fragment
            or not re.fullmatch(rf'/attachments/{thread}/{attachment}/[A-Za-z0-9._%~-]+', parsed.path)):
        raise SyncRefused('Discord attachment URL does not match the stored thread and ID')
    connection = connect(parsed.netloc, 443, timeout=5)
    try:
        connection.request('GET', parsed.path + (f'?{parsed.query}' if parsed.query else ''),
                           headers={'Accept-Encoding': 'identity'})
        response = connection.getresponse()
        if response.status != 200 or response.getheader('Content-Encoding', 'identity') != 'identity':
            raise SyncRefused('Discord attachment unavailable')
        body = response.read(size + 1)
        if len(body) != size:
            raise SyncRefused('Discord attachment length changed')
        return body
    finally:
        connection.close()


def _message(raw, binding: Binding, mid: str | None = None):
    message = obj(raw)
    identity = snowflake(message.get('id'))
    if (message.get('channel_id') != binding.scope.thread_id or (mid is not None and mid != identity)
            or message.get('guild_id', binding.scope.guild_id) != binding.scope.guild_id):
        raise SyncRefused('Discord message location changed')
    return message


class DiscordEvents:
    def __init__(self, sync: SessionSync, api: API, *, fetch_file=download):
        self.sync = sync
        self.api = api
        self.fetch_file = fetch_file

    def _turn(self, binding, message):
        mid = message['id']
        author = obj(message.get('author'))
        content = message.get('content')
        if (author.get('bot') is True or snowflake(author.get('id')) == binding.scope.bot_id
                or message.get('webhook_id') is not None or message.get('type') not in (0, 19)
                or message.get('message_snapshots') or not isinstance(content, str)):
            return None
        raw_files = objects(message.get('attachments'))
        if (len(raw_files) > 10 or any(type(f.get('size')) is not int or not 0 <= f['size'] <= MAX_FILE
                                      for f in raw_files)
                or sum(f['size'] for f in raw_files) > MAX_TURN):
            raise SyncRefused('Discord attachment inventory exceeds local limits')
        if not content and not raw_files:
            return None
        staged = []
        for f in raw_files:
            filename = f.get('filename')
            if not isinstance(filename, str):
                raise SyncRefused('Discord attachment filename is invalid')
            staged.append(Attachment(snowflake(f.get('id')), filename,
                                     self.fetch_file(f, binding.scope.thread_id)))
        files = tuple(staged)
        ref = message.get('message_reference')
        reply = (snowflake(ref.get('message_id')) if message.get('type') == 19 and isinstance(ref, dict)
                 and ref.get('channel_id') == binding.scope.thread_id
                 and ref.get('guild_id', binding.scope.guild_id) == binding.scope.guild_id else None)
        return Turn('discord', mid, author['id'], _version(message.get('edited_timestamp')), content, files, reply)

    def _capture(self, guild, channel, mid, parent=None, *, edited=False):
        if not guild or not channel:
            return False
        guild, channel, mid = (snowflake(str(value)) for value in (guild, channel, mid))
        binding = (self.sync.resolve_discord(guild, str(parent), channel) if parent
                   else self.sync.resolve_discord_event(guild, channel))
        if binding is None:
            return False
        self.sync.check_audience(binding)
        route = f'/channels/{channel}/messages/{mid}'
        raw = _message(self.api.request('GET', route), binding, mid)
        if edited and raw.get('edited_timestamp') is None:
            return False  # Embed refresh and other non-edit message updates are inert.
        turn = self._turn(binding, raw)
        if turn is None and not edited:
            return False
        if turn is None:
            # A now-empty/unsupported replacement must not leave the old body visible.
            if obj(raw.get('author')).get('bot') is True or raw.get('webhook_id') is not None:
                return False
            # A content-clearing edit keeps the verified original author.
            turn = Turn('discord', mid, snowflake(obj(raw['author']).get('id')),
                        _version(raw.get('edited_timestamp')), '')
        # Re-read before commit; a CDN read may have raced an edit/delete.
        check = _message(self.api.request('GET', route), binding, mid)
        fields = ('author', 'content', 'edited_timestamp', 'attachments', 'message_reference', 'type',
                  'webhook_id', 'message_snapshots')
        if any(check.get(key) != raw.get(key) for key in fields):
            raise SyncRefused('Discord source changed during capture')
        changed = self.sync.ingest(binding, turn)
        self.sync.confirm_desktop(binding)
        return changed

    async def created(self, message):
        guild = message.guild
        channel = message.channel
        parent = getattr(channel, 'parent_id', None)
        if guild is None or parent is None or message.author.bot or message.webhook_id is not None:
            return False
        return await asyncio.to_thread(self._capture, guild.id, channel.id, message.id, parent)

    async def edited(self, payload):
        if not payload.guild_id or 'edited_timestamp' not in payload.data:
            return False
        return await asyncio.to_thread(self._capture, payload.guild_id, payload.channel_id, payload.message_id,
                                       edited=True)

    async def deleted(self, guild_id, channel_id, ids):
        if not guild_id or not channel_id:
            return 0

        def remove():
            binding = self.sync.resolve_discord_event(str(guild_id), str(channel_id))
            if binding is None:
                return 0
            # Tombstones commit even when authorization has since been revoked.
            count = sum(self.sync.ingest(binding, Turn('discord', str(mid), '-', 0, None)) for mid in ids)
            return count

        return await asyncio.to_thread(remove)

    def history(self, binding: Binding, ids: tuple[str, ...]) -> tuple[Turn, ...]:
        """Explicit selection; not a replay of gateway events or a channel sweep."""
        if not 1 <= len(ids) <= 100 or len(set(ids)) != len(ids):
            raise SyncRefused('Invalid Discord history selection')
        self.sync.check_audience(binding)
        turns = []
        for mid in ids:
            route = f'/channels/{binding.scope.thread_id}/messages/{snowflake(mid)}'
            raw = _message(self.api.request('GET', route), binding, mid)
            turn = self._turn(binding, raw)
            if turn is None:
                raise SyncRefused('Selection contains an unsupported Discord message')
            turns.append(turn)
        self.sync.check_audience(binding)
        return tuple(turns)


def _wire_digest(text, attachments):
    return sha256(json.dumps([text, attachments], ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


class DiscordProjection:
    surface = 'discord'

    def __init__(self, api: DiscordAPI, *, fetch_file=download):
        self.api = api
        self.fetch_file = fetch_file

    def _get(self, intent, route):
        return self.api.session_request('GET', route, None, 'application/json')

    @staticmethod
    def _route(intent):
        return f'/channels/{intent.binding.scope.thread_id}/messages'

    @staticmethod
    def _owned(message, intent):
        return (obj(message.get('author')).get('id') == intent.binding.scope.bot_id
                and message.get('webhook_id') is None and message.get('type') == 0)

    def apply(self, intent: Intent, turn: Turn) -> None:
        route = self._route(intent)
        if intent.previous_ref:
            route += '/' + snowflake(intent.previous_ref)
            old = _message(self._get(intent, route), intent.binding, intent.previous_ref)
            if not self._owned(old, intent) or not _MARKER.search(str(old.get('content', ''))):
                raise SyncRefused('The exact previous projection is no longer owned')
        if intent.deleted:
            if not intent.previous_ref:
                raise SyncRefused('Missing exact deletion reference')
            self.api.session_request('DELETE', route, None, 'application/json')
            return
        names = [f'{n}-{re.sub(r"[^A-Za-z0-9._-]", "_", file.filename)}' for n, file in enumerate(turn.files)]
        attachments = [(name, sha256(file.body).hexdigest()) for name, file in zip(names, turn.files, strict=True)]
        content = turn.text or ''
        if turn.reply_to:
            content = f'[Réponse au tour Desktop {turn.reply_to}]\n{content}'
        marker = f'\n[dhm:{intent.operation_id}:{intent.fingerprint}:{_wire_digest(content, attachments)}]'
        if len((content + marker).encode('utf-16-le')) // 2 > 2000:
            raise SyncRefused('Discord projection text exceeds the single-message limit')
        payload = {'content': content + marker, 'flags': 4, 'allowed_mentions': {'parse': [], 'replied_user': False},
                   'attachments': [{'id': n, 'filename': name} for n, name in enumerate(names)]}
        body, mimetype = _multipart(payload, turn.files)
        self.api.session_request('PATCH' if intent.previous_ref else 'POST', route, body, mimetype)

    def readback(self, intent: Intent) -> str | None:
        base = self._route(intent)
        if intent.previous_ref:
            try:
                raw = self._get(intent, f'{base}/{snowflake(intent.previous_ref)}')
            except CallError as exc:
                if intent.deleted and exc.status == 404 and exc.code == _UNKNOWN_MESSAGE:
                    return intent.previous_ref
                raise
            candidates = [_message(raw, intent.binding, intent.previous_ref)]
        else:
            candidates = [_message(raw, intent.binding) for raw in objects(self._get(intent, f'{base}?limit=50'))]
        if intent.deleted:
            return None
        matches = []
        for raw in candidates:
            if not self._owned(raw, intent) or not isinstance(raw.get('content'), str):
                continue
            marker = _MARKER.search(raw['content'])
            if not marker or marker.group(1, 2) != (intent.operation_id, intent.fingerprint):
                continue
            files = objects(raw.get('attachments'))
            if len(files) > 10 or any(type(f.get('size')) is not int or not 0 <= f['size'] <= MAX_FILE
                                      for f in files) or sum(f['size'] for f in files) > MAX_TURN:
                raise SyncRefused('Projection receipt has invalid attachments')
            items = [(f.get('filename'), sha256(self.fetch_file(f, intent.binding.scope.thread_id)).hexdigest())
                     for f in files]
            if _wire_digest(raw['content'][:marker.start()], items) == marker.group(3):
                matches.append(raw['id'])
        return matches[0] if len(matches) == 1 else None
