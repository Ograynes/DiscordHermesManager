"""Bounded human status transitions for a verified native Kanban post."""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import secrets
import sqlite3
from time import monotonic

from ..dhm_install.discord import SetupError, snowflake
from ..dhm_install.state import locked
from .components import Row, message, notice
from .kanban_source import approved_board, board_path, board_reader
from .kanban_tasks import (MANAGE_TASK, TASK_PREFIX, TaskForum, status_tags, task_binding, task_button,
                           task_id_for_key, task_identity)
from .modes import Scope

CONFIRM = TASK_PREFIX + "confirm:"
LEDGER = "kanban-interactions.db"
_CONFIRM_SECONDS = 120
_MAX_CONFIRMATIONS = 256
_LABEL = {"ready": "Block task", "blocked": "Unblock task"}
_DENIED = "Task controls are unavailable here or you do not have the configured role."
_STALE = "The task or its post changed. Wait for the tag to sync, then open Manage status again."
_UNKNOWN = "The status change could not be confirmed. Check Hermes before submitting a new change."
# Canonical kernel outcomes for the two offered actions (see kanban_db._route_block
# and unblock_task): ready -> blocked/triage, blocked -> ready/todo/review.
_BLOCK_EVENTS = {("blocked", "blocked"), ("triage", "block_loop_detected")}
_UNBLOCK_EVENTS = {("ready", "unblocked"), ("todo", "unblocked"), ("review", "unblocked")}


def native_available() -> bool:
    try:
        from hermes_cli import kanban_db as kb
    except ImportError:
        return False
    return callable(getattr(kb, "block_task", None)) and callable(getattr(kb, "unblock_task", None))


class Refused(SetupError):
    pass


@dataclass(frozen=True)
class Target:
    slug: str
    source: Path
    file_id: tuple[int, int]
    binding: tuple[str, str, str | None, str]
    thread_id: str


def file_id(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_dev, st.st_ino


@dataclass(frozen=True)
class Confirmation:
    target: Target
    task_id: str
    revision: tuple[str, int]
    actor_id: int
    message_id: int
    expires: float


def reserve(path: Path, interaction_id: str) -> bool:
    # Durable intent before the native mutation: a crash between the two can
    # lose a request but can never authorize a second attempt for the same
    # interaction.
    with closing(sqlite3.connect(path, isolation_level=None, timeout=0.5)) as conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("CREATE TABLE IF NOT EXISTS attempts (interaction_id TEXT NOT NULL PRIMARY KEY)")
        return conn.execute("INSERT OR IGNORE INTO attempts VALUES (?)", (interaction_id,)).rowcount == 1


def snapshot(target: Target) -> tuple[str, tuple[str, int]]:
    """Fresh stale-state check on the native row: unclaimed, and still at the
    status the read-back-confirmed post claims."""
    key, status, _, salt = target.binding
    task_id = task_id_for_key(target.source, key, salt)
    with board_reader(target.source) as reader:
        row = reader.execute(
            "SELECT status, (SELECT COALESCE(MAX(id), 0) FROM task_events WHERE task_id = tasks.id) "
            "FROM tasks WHERE id = ? AND claim_lock IS NULL AND claim_expires IS NULL "
            "AND worker_pid IS NULL AND current_run_id IS NULL",
            (task_id,),
        ).fetchone()
    if row is None or row["status"] != status or file_id(target.source) != target.file_id:
        raise Refused(_STALE)
    return task_id, (row["status"], int(row[1]))


def transition(home: Path, target: Target, task_id: str, revision: tuple[str, int]) -> str:
    from hermes_cli import kanban_db as kb
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    # Open only the existing DB (mode=rw never creates, migrates or repairs);
    # the kernel's own transitions and write transaction enforce the canonical
    # valid status moves and refuse any stale or claimed card.
    home_token = set_hermes_home_override(home)
    try:
        with kb.scoped_current_board(target.slug), closing(sqlite3.connect(
            target.source.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=0.2,
        )) as conn:
            conn.row_factory = sqlite3.Row
            if board_path(home, target.slug) != target.source or file_id(target.source) != target.file_id:
                raise Refused(_STALE)
            if revision[0] == "ready":
                changed = kb.block_task(conn, task_id, kind="needs_input")
            else:
                changed = kb.unblock_task(conn, task_id)
    finally:
        reset_hermes_home_override(home_token)
    if not changed:
        raise Refused(_STALE)

    # Read committed state through a new read-only connection; only a fresh
    # canonical transition event confirms the change.
    if board_path(home, target.slug) != target.source or file_id(target.source) != target.file_id:
        raise Refused(_UNKNOWN)
    with board_reader(target.source) as reader:
        row = reader.execute(
            "SELECT tasks.status, event.kind FROM tasks JOIN task_events AS event "
            "ON event.task_id = tasks.id WHERE tasks.id = ? AND event.id > ? ORDER BY event.id DESC LIMIT 1",
            (task_id, revision[1]),
        ).fetchone()
    expected = _BLOCK_EVENTS if revision[0] == "ready" else _UNBLOCK_EVENTS
    if row is not None and (row["status"], row["kind"]) in expected:
        return row["status"]
    raise Refused(_UNKNOWN)


class KanbanControls:
    def __init__(self, runtime, installation):
        self.rt, self.installation = runtime, installation
        self.confirmations: dict[str, Confirmation] = {}
        self.inflight: set[str] = set()

    def target(self, install, thread_id):
        provision, journal = install
        scope = Scope(provision["guild_id"], provision["kanban_forum_id"])
        slug = approved_board(self.rt.directory, scope, for_write=True)
        if slug is None or (source := board_path(self.rt.home, slug)) is None:
            raise Refused(_DENIED)
        binding = task_binding(self.rt.directory, task_identity(provision, journal["nonce"], slug, source), thread_id)
        if binding is None:
            raise Refused(_DENIED)
        return Target(slug, source, file_id(source), binding, thread_id)

    def live(self, install) -> bool:
        from gateway.platforms.base import resolve_proxy_url

        return (self.rt.online and not self.rt.bot.is_closed() and self.rt.task_api is not None
                and not resolve_proxy_url(platform_env_var="DISCORD_PROXY")
                and self.installation(self.rt.directory) == install)

    def scope(self, interaction, install, *, confirming: bool):
        rt = self.rt
        provision, journal = install
        guild = rt._guild(provision, journal)
        user, channel, msg = interaction.user, interaction.channel, interaction.message
        if (not self.live(install) or guild is None or guild.me is None or guild.me.guild_permissions.administrator
                or str(interaction.application_id) != provision["application_id"] or interaction.guild_id != guild.id
                or not isinstance(user, rt.discord.Member) or user.guild.id != guild.id or user.bot or user.pending
                or user.is_timed_out() or not interaction.permissions.view_channel
                or provision["admin_role_id"] not in {str(role.id) for role in user.roles}
                or not isinstance(channel, rt.discord.Thread) or channel.guild.id != guild.id
                or channel.type != rt.discord.ChannelType.public_thread
                or str(channel.parent_id) != provision["kanban_forum_id"] or interaction.channel_id != channel.id
                or msg is None or msg.channel.id != channel.id or str(msg.author.id) != provision["bot_id"]
                or not msg.flags.components_v2 or bool(msg.flags.ephemeral) != confirming
                or (not confirming and msg.id != channel.id)):
            raise Refused(_DENIED)
        return guild

    async def remote_access(self, interaction, install, guild, target):
        rt = self.rt
        provision, journal = install
        key, _, _, _ = target.binding
        post = await TaskForum(rt.task_api, provision, None).inspect(target.thread_id, key)
        # Read the member and exact role *after* reading the starter, rather than
        # accepting the interaction's role snapshot (or an Administrator bypass).
        fresh_guild, forum, roles, member = await asyncio.gather(
            rt.bot.fetch_guild(guild.id, with_counts=False), guild.fetch_channel(int(provision["kanban_forum_id"])),
            guild.fetch_roles(), guild.fetch_member(interaction.user.id),
        )
        role = next((role for role in roles if str(role.id) == provision["admin_role_id"]), None)
        if (not self.live(install) or fresh_guild is None or fresh_guild.id != guild.id
                or str(fresh_guild.owner_id) != provision["guild_owner_id"] or not rt._managed_role(role, journal)
                or not rt._managed_channel(forum, guild, provision, journal, "kanban_forum")
                or not isinstance(member, rt.discord.Member) or member.guild.id != guild.id
                or member.id != interaction.user.id or member.bot or member.pending or member.is_timed_out()
                or provision["admin_role_id"] not in {str(role.id) for role in member.roles}
                or not forum.permissions_for(member).view_channel or post.archived or post.locked or not post.controls):
            raise Refused(_DENIED)
        _, status, tag, _ = target.binding
        if tag is None or status_tags(forum).get(status) != tag or post.tags != [tag]:
            raise Refused(_STALE)

    def commit(self, install, confirmation: Confirmation, interaction_id: str) -> str:
        with locked(self.rt.directory):
            target = confirmation.target
            if not self.live(install) or monotonic() >= confirmation.expires \
                    or self.target(install, target.thread_id) != target:
                raise Refused(_STALE)
            if not reserve(self.rt.directory / LEDGER, interaction_id):
                raise Refused("This confirmation was already received. Check Hermes for its status.")
            return transition(self.rt.home, target, confirmation.task_id, confirmation.revision)

    async def handle(self, interaction, custom: str) -> None:
        rt = self.rt
        interaction_id = snowflake(str(interaction.id))
        if not interaction_id or interaction_id in self.inflight:
            return
        self.inflight.add(interaction_id)
        try:
            try:
                await interaction.response.defer(ephemeral=True, thinking=True)
            except (rt.discord.HTTPException, rt.discord.InteractionResponded):
                return
            try:
                await self.dispatch(interaction, interaction_id, custom)
            except Refused as exc:
                await rt.reply_to_deferred(interaction, notice(str(exc)))
            except (SetupError, OSError, ValueError, RuntimeError, TimeoutError, ImportError, AttributeError,
                    sqlite3.Error, rt.discord.DiscordException):
                await rt.reply_to_deferred(interaction, notice(_UNKNOWN if custom.startswith(CONFIRM) else _DENIED))
        finally:
            self.inflight.remove(interaction_id)

    async def dispatch(self, interaction, interaction_id: str, custom: str) -> None:
        rt = self.rt
        if type(interaction.data.get("component_type")) is not int or interaction.data["component_type"] != 2:
            raise Refused(_DENIED)
        install = self.installation(self.rt.directory)
        confirming = custom.startswith(CONFIRM)
        if install is None or not native_available() or (custom != MANAGE_TASK and not confirming):
            raise Refused(_DENIED)
        guild = self.scope(interaction, install, confirming=confirming)
        target = await asyncio.to_thread(self.target, install, str(interaction.channel_id))
        entry: Confirmation | None = None
        if confirming:
            token = custom[len(CONFIRM):]
            entry = self.confirmations.get(token)
            if (entry is None or monotonic() >= entry.expires or entry.actor_id != interaction.user.id
                    or entry.message_id != interaction.message.id):
                raise Refused("This confirmation expired or does not belong to you. Open Manage status again.")
            if entry.target != target:
                raise Refused(_STALE)
            del self.confirmations[token]  # Single-use, even while the access reads are in flight.
        if confirming:
            if entry is None:
                raise Refused(_STALE)
            # The local reconciler also holds the provisioning file lock while
            # doing Discord I/O. Wait on its async gate before taking that file
            # lock; never reattempt a native transition with an uncertain result.
            async with asyncio.timeout(6):
                await rt.mount_lock.acquire()
            try:
                await asyncio.wait_for(self.remote_access(interaction, install, guild, target), timeout=6)
                status = await asyncio.to_thread(self.commit, install, entry, interaction_id)
            finally:
                rt.mount_lock.release()
            await rt.reply_to_deferred(interaction, notice(f"Confirmed in Hermes: **{status}**. The forum tag syncs separately."))
            return
        await asyncio.wait_for(self.remote_access(interaction, install, guild, target), timeout=6)
        status = target.binding[1]
        if status not in _LABEL:
            raise Refused("No Discord status action is supported for this task. Manage it in Hermes.")
        task_id, revision = await asyncio.to_thread(snapshot, target)
        token = secrets.token_hex(16)
        expires = monotonic() + _CONFIRM_SECONDS
        row: Row = {"type": 1, "components": [task_button(_LABEL[status], CONFIRM + token)]}
        confirmation = {"type": 4, "data": message(
            f"Current status: **{status}**. Confirm **{_LABEL[status]}**? Hermes applies its normal status rules.",
            row, private=True,
        )}
        reply = await rt.reply_to_deferred(interaction, confirmation)
        if reply is not None:
            self.confirmations = {key: value for key, value in self.confirmations.items() if value.expires > monotonic()}
            if len(self.confirmations) >= _MAX_CONFIRMATIONS:
                del self.confirmations[next(iter(self.confirmations))]
            self.confirmations[token] = Confirmation(target, task_id, revision, interaction.user.id,
                                                     int(reply.id), expires)
