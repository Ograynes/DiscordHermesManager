"""Durable, single-use approvals for messages; no Discord or Hermes calls."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import Enum
import hashlib
from pathlib import Path
import re
import sqlite3

from .discord import snowflake


@dataclass(frozen=True)
class SourceMessage:
    guild_id: str
    channel_id: str
    message_id: str
    author_id: str

    def __post_init__(self):
        for value in self.key:
            snowflake(value)

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.guild_id, self.channel_id, self.message_id, self.author_id


@dataclass(frozen=True)
class ReviewMessage:
    guild_id: str
    channel_id: str
    message_id: str

    def __post_init__(self):
        for value in self.key:
            snowflake(value)

    @property
    def key(self) -> tuple[str, str, str]:
        return self.guild_id, self.channel_id, self.message_id


class Decision(str, Enum):
    APPROVE_REPLY = "reply_only"
    APPROVE_EXECUTION = "execution"
    REJECT = "rejected"


class Grant(str, Enum):
    REPLY_ONLY = Decision.APPROVE_REPLY.value
    EXECUTION = Decision.APPROVE_EXECUTION.value


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


def _audience(value: str) -> bool:
    return re.fullmatch(r"[a-f0-9]{64}", value) is not None


class PromptApprovals:
    """Store only identity, exact text digest, expiry and workflow state.

    Times are epoch seconds. The Discord adapter must fetch current owner and
    ACL evidence, and re-read the exact source before any downstream dispatch.
    A claimed turn is never retried automatically: it may already have run.
    """

    def __init__(self, path: Path):
        self.path = path
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS prompt_approvals (
                guild TEXT NOT NULL, channel TEXT NOT NULL, message TEXT NOT NULL,
                author TEXT NOT NULL, digest BLOB, expires INTEGER NOT NULL,
                review_channel TEXT NOT NULL, review_message TEXT,
                revision TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN
                    ('pending','reply_only','execution','rejected','claimed_reply','claimed_execution','purged')),
                PRIMARY KEY(guild, channel, message),
                UNIQUE(guild, review_channel, review_message)
            )""")
            db.execute("BEGIN IMMEDIATE")
            if not any(row[1] == "audience" for row in db.execute("PRAGMA table_info(prompt_approvals)")):
                db.execute("ALTER TABLE prompt_approvals ADD COLUMN audience TEXT NOT NULL DEFAULT ''")
                db.execute("""UPDATE prompt_approvals SET state = 'purged', digest = NULL
                    WHERE state IN ('pending', 'reply_only', 'execution')""")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    def offer(self, source: SourceMessage, text: str, *, review_channel: str,
              now: int, expires: int, audience: str, revision: str = "") -> bool:
        """Reserve one notification. A replay must not post another card."""
        snowflake(review_channel)
        if review_channel == source.channel_id or not text.strip() or expires <= now or not _audience(audience):
            return False
        with self._transaction() as db:
            db.execute("UPDATE prompt_approvals SET digest = NULL WHERE expires <= ? AND digest IS NOT NULL", (now,))
            return db.execute("""INSERT INTO prompt_approvals
                (guild, channel, message, author, digest, expires, review_channel, revision, audience, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                ON CONFLICT(guild, channel, message) DO NOTHING""",
                (*source.key, _digest(text), expires, review_channel, revision, audience)).rowcount == 1

    def bind(self, source: SourceMessage, review: ReviewMessage, *, now: int) -> bool:
        """Bind the exact bot-authored card after the adapter reads it back."""
        if review.guild_id != source.guild_id:
            return False
        with self._transaction() as db:
            return db.execute("""UPDATE prompt_approvals SET review_message = ?
                WHERE guild = ? AND channel = ? AND message = ? AND author = ?
                AND review_channel = ? AND review_message IS NULL AND expires > ?
                AND state = 'pending'""",
                (review.message_id, *source.key, review.channel_id, now)).rowcount == 1

    def source_for(self, review: ReviewMessage, *, now: int, revision: str) -> SourceMessage | None:
        with self._transaction() as db:
            row = db.execute("""SELECT guild, channel, message, author FROM prompt_approvals
                WHERE guild = ? AND review_channel = ? AND review_message = ?
                AND expires > ? AND state = 'pending' AND revision = ?""",
                (*review.key, now, revision)).fetchone()
        return SourceMessage(*row) if row else None

    def decide(self, review: ReviewMessage, decision: Decision, *, actor_id: str,
               current_owner_id: str, now: int, revision: str = "", fetched_text: str | None = None,
               audience: str = "") -> SourceMessage | None:
        """Only the current guild owner can decide one exact card once."""
        if snowflake(actor_id) != snowflake(current_owner_id):
            return None
        if decision is not Decision.REJECT and (fetched_text is None or not _audience(audience)):
            return None
        digest = _digest(fetched_text) if fetched_text is not None else None
        with self._transaction() as db:
            if decision is not Decision.REJECT:
                db.execute("""UPDATE prompt_approvals SET state = 'purged', digest = NULL
                    WHERE guild = ? AND review_channel = ? AND review_message = ?
                    AND state = 'pending' AND revision = ? AND audience <> ?""", (*review.key, revision, audience))
            row = db.execute("""UPDATE prompt_approvals SET state = ?,
                    digest = CASE WHEN ? = 'rejected' THEN NULL ELSE digest END
                WHERE guild = ? AND review_channel = ? AND review_message = ?
                AND expires > ? AND state = 'pending' AND revision = ?
                AND (? IS NULL OR digest = ?)
                AND (? = 'rejected' OR audience = ?)
                RETURNING guild, channel, message, author""",
                (decision.value, decision.value, *review.key, now, revision, digest, digest,
                 decision.value, audience)).fetchone()
        return SourceMessage(*row) if row else None

    def purge(self, guild_id: str, *, actor_id: str, current_owner_id: str,
              author_id: str | None = None) -> tuple[ReviewMessage, ...]:
        """Revoke outstanding grants, retaining only enough to block message replays."""
        if snowflake(actor_id) != snowflake(current_owner_id):
            return ()
        guild_id = snowflake(guild_id)
        if author_id is not None:
            snowflake(author_id)
        with self._transaction() as db:
            rows = db.execute("""UPDATE prompt_approvals SET state = 'purged', digest = NULL
                WHERE guild = ? AND (? IS NULL OR author = ?)
                AND (state IN ('pending','reply_only','execution')
                     OR ((state = 'claimed_reply' OR state = 'claimed_execution') AND digest IS NOT NULL))
                RETURNING guild, review_channel, review_message""",
                (guild_id, author_id, author_id)).fetchall()
        return tuple(ReviewMessage(*row) for row in rows if row[2] is not None)

    def invalidate_source(self, guild_id: str, channel_id: str, message_ids: tuple[str, ...]) -> None:
        """Clear grants for known edited/deleted sources without enabling replay."""
        guild_id, channel_id = snowflake(guild_id), snowflake(channel_id)
        with self._transaction() as db:
            db.executemany("""UPDATE prompt_approvals SET state = 'purged', digest = NULL
                WHERE guild = ? AND channel = ? AND message = ?
                AND (state IN ('pending','reply_only','execution')
                     OR ((state = 'claimed_reply' OR state = 'claimed_execution') AND digest IS NOT NULL))""",
                ((guild_id, channel_id, snowflake(message_id)) for message_id in message_ids))

    def claim(self, source: SourceMessage, fetched_text: str, *, now: int, audience: str,
              revision: str = "", expected: Grant | None = None) -> Grant | None:
        """Consume one approval and return its exact grant for dispatch."""
        if not _audience(audience):
            return None
        with self._transaction() as db:
            row = db.execute("""UPDATE prompt_approvals SET state =
                    CASE state WHEN 'reply_only' THEN 'claimed_reply' ELSE 'claimed_execution' END
                WHERE guild = ? AND channel = ? AND message = ? AND author = ?
                AND digest = ? AND expires > ? AND revision = ? AND audience = ?
                AND state IN ('reply_only','execution')
                AND (? IS NULL OR state = ?)
                RETURNING state""",
                (*source.key, _digest(fetched_text), now, revision, audience,
                 expected.value if expected else None, expected.value if expected else None)).fetchone()
        if row is None:
            return None
        return Grant.REPLY_ONLY if row[0] == "claimed_reply" else Grant.EXECUTION
    def active_reply(self, source: SourceMessage, text: str, *, now: int, revision: str, audience: str) -> bool:
        with self._transaction() as db:
            return db.execute("""SELECT 1 FROM prompt_approvals WHERE guild = ? AND channel = ? AND message = ?
                AND author = ? AND digest = ? AND expires > ? AND revision = ? AND audience = ?
                AND state = 'claimed_reply'""", (*source.key, _digest(text), now, revision, audience)).fetchone() is not None

    def active_execution(self, source: SourceMessage, text: str, *, now: int, revision: str, audience: str) -> bool:
        """An in-flight execution keeps its grant only while nothing drifted."""
        with self._transaction() as db:
            return db.execute("""SELECT 1 FROM prompt_approvals WHERE guild = ? AND channel = ? AND message = ?
                AND author = ? AND digest = ? AND expires > ? AND revision = ? AND audience = ?
                AND state = 'claimed_execution'""", (*source.key, _digest(text), now, revision, audience)).fetchone() is not None

    def finish_reply(self, source: SourceMessage) -> None:
        # A terminal tombstone is enough for replay prevention. Do not retain the text hash.
        with self._transaction() as db:
            db.execute("""UPDATE prompt_approvals SET digest = NULL WHERE guild = ? AND channel = ? AND message = ?
                AND author = ? AND state = 'claimed_reply'""", source.key)

    def finish_execution(self, source: SourceMessage) -> None:
        # Same tombstone for the tool-enabled lane: no text hash is retained after close.
        with self._transaction() as db:
            db.execute("""UPDATE prompt_approvals SET digest = NULL WHERE guild = ? AND channel = ? AND message = ?
                AND author = ? AND state = 'claimed_execution'""", source.key)
