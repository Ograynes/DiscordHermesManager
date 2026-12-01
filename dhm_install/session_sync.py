"""Canonical passive transcript. No dependency on an admission or execution API."""
from __future__ import annotations

from contextlib import contextmanager, closing
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import stat
from typing import Literal, Protocol
from uuid import uuid4

from .discord import snowflake

Surface = Literal['discord', 'desktop']
MAX_FILE = 1024 * 1024
MAX_TURN = 4 * MAX_FILE
MAX_STORE = 64 * MAX_FILE
MAX_IMPORT = 100


class SyncRefused(ValueError):
    """The exact identity, audience, content or receipt could not be proven."""


def _key(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,160}', value):
        raise SyncRefused('Invalid stable identifier')


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'))


def _digest(value) -> str:
    return sha256(_json(value).encode()).hexdigest()


@dataclass(frozen=True)
class Scope:
    profile: str
    project: str
    desktop_id: str
    guild_id: str
    parent_id: str
    thread_id: str
    bot_id: str
    application_id: str
    policy_revision: str

    def __post_init__(self):
        for value in (self.profile, self.project, self.desktop_id, self.policy_revision):
            _key(value)
        for value in (self.guild_id, self.parent_id, self.thread_id, self.bot_id, self.application_id):
            snowflake(value)
        if self.parent_id == self.thread_id:
            raise SyncRefused('Expected an exact thread and its distinct parent')

    def values(self):
        return (self.profile, self.project, self.desktop_id, self.guild_id, self.parent_id,
                self.thread_id, self.bot_id, self.application_id, self.policy_revision)


@dataclass(frozen=True)
class Audience:
    """Readers must be from the same verified identity namespace on both surfaces."""
    discord_readers: tuple[str, ...]
    desktop_readers: tuple[str, ...]
    revision: str  # opaque fingerprint of bot/application, policy, scope and both ACLs

    def __post_init__(self):
        _key(self.revision)
        for group in (self.discord_readers, self.desktop_readers):
            if type(group) is not tuple or not group or len(group) > 1000:
                raise SyncRefused('Incomplete audience proof')
            for member in group:
                _key(member)
            if tuple(sorted(set(group))) != group:
                raise SyncRefused('Audience must be sorted and unique')

    @property
    def fingerprint(self):
        return _digest([self.discord_readers, self.desktop_readers, self.revision])

    def readers(self, surface: Surface):
        return self.discord_readers if surface == 'discord' else self.desktop_readers


@dataclass(frozen=True)
class Attachment:
    id: str
    filename: str
    body: bytes

    def __post_init__(self):
        _key(self.id)
        if (not isinstance(self.filename, str) or not 1 <= len(self.filename) <= 128
                or self.filename in {'.', '..'} or any(not c.isprintable() or c in '/\\' for c in self.filename)
                or type(self.body) is not bytes or len(self.body) > MAX_FILE):
            raise SyncRefused('Invalid attachment')


@dataclass(frozen=True)
class Turn:
    surface: Surface
    native_id: str
    author_id: str
    version: int
    text: str | None  # None is a final tombstone, not an empty attachment-only turn.
    files: tuple[Attachment, ...] = ()
    reply_to: str | None = None  # native ID on the origin surface

    def __post_init__(self):
        if self.surface not in ('discord', 'desktop'):
            raise SyncRefused('Unknown origin')
        validate = snowflake if self.surface == 'discord' else _key
        validate(self.native_id)
        _key(self.author_id)
        if self.reply_to is not None:
            validate(self.reply_to)
        if (type(self.version) is not int or not 0 <= self.version < 2**63
                or type(self.files) is not tuple or len(self.files) > 10
                or not all(isinstance(item, Attachment) for item in self.files)
                or len({item.id for item in self.files}) != len(self.files)
                or sum(len(item.body) for item in self.files) > MAX_TURN
                or (self.text is None and (self.files or self.reply_to is not None))
                or (self.text is not None and (not isinstance(self.text, str) or len(self.text) > 32_000))):
            raise SyncRefused('Invalid transcript turn')

    @property
    def fingerprint(self):
        return _digest([self.surface, self.native_id, self.author_id, self.version, self.text, self.reply_to,
                        [(f.id, f.filename, sha256(f.body).hexdigest()) for f in self.files]])


@dataclass(frozen=True)
class Binding:
    session_id: str
    scope: Scope
    audience: str


@dataclass(frozen=True)
class Preview:
    session_id: str
    scope: Scope
    audience: Audience
    origin: Surface
    destination: Surface
    turns: tuple[Turn, ...]
    fingerprint: str


@dataclass(frozen=True)
class Intent:
    operation_id: str
    binding: Binding
    destination: Surface
    origin: Surface
    native_id: str
    version: int
    fingerprint: str
    previous_ref: str | None
    deleted: bool


class AudienceReader(Protocol):
    def __call__(self, scope: Scope) -> Audience: ...


class Projection(Protocol):
    """Trusted passive sink, scoped to one destination. Never submit a prompt.

    Apply at most once. Readback proves the exact operation, not just the
    existence of a target. None means unknown, even when the target is absent.
    Delete readback returns the prior exact reference if absence is proven.
    """
    surface: Surface

    def apply(self, intent: Intent, turn: Turn) -> None: ...
    def readback(self, intent: Intent) -> str | None: ...


_SCHEMA = '''
CREATE TABLE IF NOT EXISTS bindings (
    id TEXT PRIMARY KEY, profile TEXT NOT NULL, project TEXT NOT NULL, desktop TEXT NOT NULL,
    guild TEXT NOT NULL, parent TEXT NOT NULL, thread TEXT NOT NULL, bot TEXT NOT NULL,
    application TEXT NOT NULL, policy TEXT NOT NULL, audience TEXT NOT NULL,
    UNIQUE(profile, desktop), UNIQUE(guild, thread)
);
CREATE TABLE IF NOT EXISTS turns (
    ordinal INTEGER PRIMARY KEY, session TEXT NOT NULL, origin TEXT NOT NULL, native TEXT NOT NULL,
    author TEXT NOT NULL, version INTEGER NOT NULL, text TEXT, reply TEXT, digest TEXT NOT NULL,
    UNIQUE(session, origin, native)
);
CREATE TABLE IF NOT EXISTS files (
    turn INTEGER NOT NULL REFERENCES turns(ordinal), position INTEGER NOT NULL, id TEXT NOT NULL,
    name TEXT NOT NULL, data BLOB NOT NULL, PRIMARY KEY(turn, position)
);
CREATE TABLE IF NOT EXISTS delivery (
    turn INTEGER PRIMARY KEY REFERENCES turns(ordinal), ref TEXT, delivered TEXT,
    operation TEXT, version INTEGER, digest TEXT, deleted INTEGER
);

CREATE TABLE IF NOT EXISTS imports (
    id TEXT PRIMARY KEY, session TEXT NOT NULL, origin TEXT NOT NULL, total INTEGER NOT NULL,
    cursor INTEGER NOT NULL CHECK(cursor <= total)
);
'''


def _other(surface: Surface) -> Surface:
    return 'desktop' if surface == 'discord' else 'discord'


class SessionSync:
    def __init__(self, directory: Path, observe: AudienceReader):
        directory.mkdir(mode=0o700, exist_ok=True)
        mode = directory.lstat().st_mode
        if not stat.S_ISDIR(mode) or mode & 0o077:
            raise SyncRefused('Use a private session state directory')
        self.path = directory / 'sessions.db'
        try:
            self.path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_nlink != 1:
            raise SyncRefused('Use a private regular session database')
        self.observe = observe
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA secure_delete=ON')
            db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _binding(row) -> Binding | None:
        return Binding(row[0], Scope(*tuple(row)[1:10]), row[10]) if row else None

    def _get(self, session_id: str) -> Binding:
        with self._transaction() as db:
            binding = self._binding(db.execute('SELECT * FROM bindings WHERE id=?', (session_id,)).fetchone())
        if binding is None:
            raise SyncRefused('Unknown session')
        return binding

    def bind(self, scope: Scope, *, confirmed: Audience) -> Binding:
        if self.observe(scope) != confirmed:
            raise SyncRefused('Binding audience changed')
        with self._transaction() as db:
            created = Binding(uuid4().hex, scope, confirmed.fingerprint)
            try:
                db.execute('INSERT INTO bindings VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                           (created.session_id, *scope.values(), confirmed.fingerprint))
            except sqlite3.IntegrityError:
                row = db.execute('SELECT * FROM bindings WHERE profile=? AND desktop=?',
                                 (scope.profile, scope.desktop_id)).fetchone()
                bound = self._binding(row)
                if bound and bound.scope == scope and bound.audience == confirmed.fingerprint:
                    return bound
                raise SyncRefused('Conflicting session binding') from None
            return created

    def resolve_discord(self, guild_id: str, parent_id: str, thread_id: str) -> Binding | None:
        for value in (guild_id, parent_id, thread_id):
            snowflake(value)
        with self._transaction() as db:
            return self._binding(db.execute('SELECT * FROM bindings WHERE guild=? AND parent=? AND thread=?',
                                            (guild_id, parent_id, thread_id)).fetchone())

    def resolve_desktop(self, profile: str, desktop_id: str) -> Binding | None:
        with self._transaction() as db:
            return self._binding(db.execute('SELECT * FROM bindings WHERE profile=? AND desktop=?',
                                            (profile, desktop_id)).fetchone())

    def resolve_discord_event(self, guild_id: str, thread_id: str) -> Binding | None:
        """Lookup a raw delete by its immutable SDK scope (no parent in the event)."""
        for value in (guild_id, thread_id):
            snowflake(value)
        with self._transaction() as db:
            return self._binding(db.execute('SELECT * FROM bindings WHERE guild=? AND thread=?',
                                            (guild_id, thread_id)).fetchone())

    def _fresh(self, binding: Binding) -> Audience:
        audience = self.observe(binding.scope)
        if audience.fingerprint != binding.audience:
            raise SyncRefused('Session audience changed')
        return audience

    def check_audience(self, binding: Binding) -> Audience:
        """Fresh audience proof for an already resolved binding."""
        if self._get(binding.session_id) != binding:
            raise SyncRefused('Wrong session binding')
        return self._fresh(binding)

    def ingest(self, binding: Binding, turn: Turn) -> bool:
        """Accept only authenticated native facts; never call with a projection echo."""
        if self._get(binding.session_id) != binding:
            raise SyncRefused('Wrong session binding')
        # Revocation must still evict local content even if the readers changed.
        if turn.text is not None:
            self._fresh(binding)
        with self._transaction() as db:
            return self._upsert(db, binding, turn)

    @staticmethod
    def _upsert(db, binding: Binding, turn: Turn) -> bool:
        key = binding.session_id, turn.surface, turn.native_id
        # A sink receipt is never an origin, including after deletion.
        if db.execute('''SELECT 1 FROM delivery JOIN turns ON turns.ordinal=delivery.turn
                         WHERE session=? AND origin<>? AND ref=?''', key).fetchone():
            return False
        prior = db.execute('SELECT * FROM turns WHERE session=? AND origin=? AND native=?', key).fetchone()
        digest = turn.fingerprint
        if prior:
            if prior['text'] is None:
                return False
            # A deletion is final independent of event ordering. Its producer must
            # have proven the exact original native ID (or the raw delete scope).
            if turn.text is not None:
                if turn.version < prior['version']:
                    return False
                if turn.version == prior['version'] and digest == prior['digest']:
                    return False
                if turn.version == prior['version'] or turn.author_id != prior['author']:
                    raise SyncRefused('Conflicting native revision')
            ordinal = prior['ordinal']
            db.execute('DELETE FROM files WHERE turn=?', (ordinal,))
            db.execute('UPDATE turns SET version=?, text=?, reply=?, digest=?, author=? WHERE ordinal=?',
                       (turn.version, turn.text, turn.reply_to, digest,
                        '-' if turn.text is None else turn.author_id, ordinal))
        else:
            ordinal = db.execute('''INSERT INTO turns(session,origin,native,author,version,text,reply,digest)
                                    VALUES(?,?,?,?,?,?,?,?)''',
                                 (*key, '-' if turn.text is None else turn.author_id, turn.version,
                                  turn.text, turn.reply_to, digest)).lastrowid
        if turn.files:
            used = db.execute('SELECT coalesce(sum(length(data)),0) FROM files').fetchone()[0]
            if used + sum(len(item.body) for item in turn.files) > MAX_STORE:
                raise SyncRefused('Session attachment quota reached')
            db.executemany('INSERT INTO files VALUES (?,?,?,?,?)',
                           [(ordinal, n, f.id, f.filename, f.body) for n, f in enumerate(turn.files)])
        return True

    @staticmethod
    def _turn(db, row) -> Turn:
        files = db.execute('SELECT id,name,data FROM files WHERE turn=? ORDER BY position', (row['ordinal'],))
        return Turn(row['origin'], row['native'], row['author'], row['version'], row['text'],
                    tuple(Attachment(*file) for file in files), row['reply'])

    def transcript(self, binding: Binding, surface: Surface, *, reader: str,
                   origin: Surface | None = None, limit: int = 50) -> tuple[Turn, ...]:
        if self._get(binding.session_id) != binding or surface not in ('discord', 'desktop'):
            raise SyncRefused('Wrong transcript scope')
        if origin not in ('discord', 'desktop', None) or type(limit) is not int or not 1 <= limit <= 100:
            raise SyncRefused('Invalid transcript window')
        audience = self._fresh(binding)
        if reader not in audience.readers(surface):
            raise SyncRefused('Reader is not authorized')
        with self._transaction() as db:
            # Cross-surface rows are visible only after a confirmed projection.
            rows = db.execute('''SELECT turns.* FROM turns LEFT JOIN delivery ON ordinal=turn
                                 WHERE session=? AND (origin=? OR delivered=turns.digest)
                                 AND (? IS NULL OR origin=?) ORDER BY ordinal DESC LIMIT ?''',
                              (binding.session_id, surface, origin, origin, limit)).fetchall()
            return tuple(self._turn(db, row) for row in reversed(rows))

    def confirm_desktop(self, binding: Binding) -> int:
        """The local display projection lives in the same DB; no external write to replay."""
        if self._get(binding.session_id) != binding:
            raise SyncRefused('Wrong session binding')
        audience = self._fresh(binding)
        may_share = set(audience.desktop_readers) <= set(audience.discord_readers)
        with self._transaction() as db:
            return db.execute('''INSERT INTO delivery(turn, delivered)
                                 SELECT ordinal, digest FROM turns WHERE session=? AND origin='discord'
                                 AND (text IS NULL OR ?) ON CONFLICT(turn) DO UPDATE SET delivered=excluded.delivered
                                 WHERE delivery.delivered IS NOT excluded.delivered AND delivery.operation IS NULL''',
                              (binding.session_id, may_share)).rowcount

    def preview(self, binding: Binding, origin: Surface, turns: tuple[Turn, ...]) -> Preview:
        if (self._get(binding.session_id) != binding or origin not in ('discord', 'desktop')
                or type(turns) is not tuple or not 0 < len(turns) <= MAX_IMPORT
                or any(turn.surface != origin or turn.text is None for turn in turns)
                or len({turn.native_id for turn in turns}) != len(turns)
                or sum(len(file.body) for turn in turns for file in turn.files) > MAX_STORE):
            raise SyncRefused('Invalid history scope')
        audience = self._fresh(binding)
        fingerprint = _digest([binding.session_id, binding.scope.values(), audience.fingerprint,
                               origin, _other(origin), [turn.fingerprint for turn in turns]])
        return Preview(binding.session_id, binding.scope, audience, origin, _other(origin), turns, fingerprint)

    def import_next(self, binding: Binding, origin: Surface, read_history, *, confirmed: str) -> tuple[int, int]:
        """Re-read and match the original preview; commit one row and cursor together."""
        current = self.preview(binding, origin, read_history(binding.scope, origin))
        if current.fingerprint != confirmed:
            raise SyncRefused('History preview changed; obtain new confirmation')
        total = len(current.turns)
        with self._transaction() as db:
            db.execute('INSERT OR IGNORE INTO imports VALUES(?,?,?,?,0)',
                       (confirmed, binding.session_id, origin, total))
            cursor = db.execute('SELECT cursor FROM imports WHERE id=?', (confirmed,)).fetchone()[0]
            if cursor < total:
                self._upsert(db, binding, current.turns[cursor])
                cursor += 1
                db.execute('UPDATE imports SET cursor=? WHERE id=?', (cursor, confirmed))
            return cursor, total

    def project_next(self, binding: Binding, sink: Projection) -> str:
        """Process a pending item or reconcile a persisted attempt; never resend it."""
        if self._get(binding.session_id) != binding or sink.surface not in ('discord', 'desktop'):
            raise SyncRefused('Wrong projection scope')
        audience = self._fresh(binding)
        origin = _other(sink.surface)
        turn = None
        with self._transaction() as db:
            row = db.execute('''SELECT turns.*, ref, delivered, operation, delivery.version AS attempted_version,
                                        delivery.digest AS attempted_digest, deleted FROM turns
                                LEFT JOIN delivery ON ordinal=turn
                                WHERE session=? AND origin=? AND (delivered IS NULL OR delivered<>turns.digest)
                                ORDER BY operation IS NULL, ordinal LIMIT 1''', (binding.session_id, origin)).fetchone()
            if row is None:
                return 'idle'
            ordinal = row['ordinal']
            attempt = row['operation'] is None
            if attempt and row['text'] is None and row['ref'] is None:
                db.execute('''INSERT INTO delivery(turn, delivered) VALUES (?,?)
                              ON CONFLICT(turn) DO UPDATE SET delivered=excluded.delivered''',
                           (ordinal, row['digest']))
                return 'confirmed'
            if attempt:
                if row['text'] is not None and not set(audience.readers(sink.surface)) <= set(audience.readers(origin)):
                    raise SyncRefused('Destination would widen the audience')
                turn = self._turn(db, row)
                intent = Intent(uuid4().hex, binding, sink.surface, origin, row['native'], row['version'],
                                row['digest'], row['ref'], turn.text is None)
                db.execute('''INSERT INTO delivery(turn,operation,version,digest,deleted) VALUES(?,?,?,?,?)
                              ON CONFLICT(turn) DO UPDATE SET operation=excluded.operation,version=excluded.version,
                              digest=excluded.digest,deleted=excluded.deleted''',
                           (ordinal, intent.operation_id, intent.version, intent.fingerprint, intent.deleted))
            else:
                intent = Intent(row['operation'], binding, sink.surface, origin, row['native'],
                                row['attempted_version'], row['attempted_digest'], row['ref'], bool(row['deleted']))
        self._fresh(binding)
        if turn is not None:
            # Detect drift since reservation. Keep an unresolved reservation if a
            # transport may have seen it; readback is the only recovery lane.
            with self._transaction() as db:
                latest = db.execute('SELECT digest FROM turns WHERE ordinal=?', (ordinal,)).fetchone()[0]
                if latest != intent.fingerprint:
                    db.execute('UPDATE delivery SET operation=NULL WHERE turn=? AND operation=?',
                               (ordinal, intent.operation_id))
                    return 'superseded'
            sink.apply(intent, turn)
        self._fresh(binding)
        ref = sink.readback(intent)
        if ref is None:
            return 'uncertain'
        (snowflake if sink.surface == 'discord' else _key)(ref)
        if intent.previous_ref is not None and ref != intent.previous_ref:
            raise SyncRefused('Projection receipt changed target')
        self._fresh(binding)
        with self._transaction() as db:
            if db.execute('''SELECT 1 FROM turns LEFT JOIN delivery ON ordinal=turn
                             WHERE session=? AND ordinal<>? AND
                             ((origin=? AND native=?) OR (origin<>? AND ref=?))''',
                          (binding.session_id, ordinal, sink.surface, ref, sink.surface, ref)).fetchone():
                raise SyncRefused('Projection receipt collides with another message')
            result = db.execute('''UPDATE delivery SET ref=?, delivered=?, operation=NULL,
                                   version=NULL, digest=NULL, deleted=NULL WHERE turn=? AND operation=?''',
                                (ref, intent.fingerprint, ordinal, intent.operation_id))
        return 'confirmed' if result.rowcount else 'superseded'
