"""One-way reconciliation of native Kanban statuses into private forum cards."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hmac
from hashlib import sha256
import logging
from pathlib import Path
import re
import secrets

from ..dhm_install.discord import API, CallError, SetupError, obj, snowflake
from ..dhm_install.provision import KANBAN_TAGS
from ..dhm_install.state import read, write
from .components import PREFIX, V2, Button, Row, message
from .kanban_source import approved_board, board_path, task_statuses
from .modes import Scope

log = logging.getLogger(__name__)
TASK_STATE = "kanban-tasks.json"
TASK_PREFIX = f"{PREFIX}task:"
MANAGE_TASK = TASK_PREFIX + "manage"
ARCHIVED = "archived"
_PUBLIC_THREAD = 11


def status_tags(forum) -> dict[str, str]:
    tags = forum.available_tags
    by_name = {tag.name: snowflake(str(tag.id)) for tag in tags if not tag.moderated}
    if (len(tags) != len(KANBAN_TAGS) or set(by_name) != set(KANBAN_TAGS)
            or len(set(by_name.values())) != len(KANBAN_TAGS)):
        raise SetupError("Managed Kanban forum tags have drifted")
    return by_name


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def _journal(path, identity):
    data = read(path)
    if data is None:
        return {"schema_version": 1, "identity": identity, "salt": secrets.token_hex(32), "tasks": {}}
    if (type(data.get("schema_version")) is not int or data["schema_version"] != 1
            or data.get("identity") != identity or not _hex(data.get("salt"), 64)
            or not isinstance(data.get("tasks"), dict)):
        raise SetupError("Task map differs from approved Kanban scope")
    seen = set()
    for key, receipt in data["tasks"].items():
        if not _hex(key, 32):
            raise SetupError("Invalid Kanban task key")
        if receipt is None:
            continue
        receipt = obj(receipt)
        thread = snowflake(receipt.get("thread_id"))
        status = receipt.get("status")
        tag = receipt.get("tag_id")
        if (thread in seen or status not in (*KANBAN_TAGS, ARCHIVED) or "tag_id" not in receipt
                or (status == ARCHIVED and tag is not None)
                or type(receipt.get("needs_readback", False)) is not bool
                or type(receipt.get("controls", False)) is not bool):
            raise SetupError("Invalid Kanban task receipt")
        if status != ARCHIVED:
            snowflake(tag)
        seen.add(thread)
    return data


def _key(salt, task_id):
    return hmac.digest(bytes.fromhex(salt), task_id.encode(), "sha256").hex()[:32]


def _title(key):
    return f"Hermes task · {key}"


def _body(key):
    return f"## Hermes Kanban task\nReference: `{key}`\nThe forum tag shows the last synced status. Manage this task in Hermes."


def _starter(key, controls):
    if not controls:
        return message(_body(key))
    text = f"## Hermes Kanban task\nReference: `{key}`\nThe forum tag shows the last synced status."
    row: Row = {"type": 1, "components": [task_button("Manage status", MANAGE_TASK)]}
    return message(text, row)


def task_button(label: str, custom: str) -> Button:
    return {"type": 2, "style": 2, "label": label, "custom_id": custom, "disabled": False}


def _starter_controls(children: object, key: str) -> bool:
    if not isinstance(children, list) or not children or obj(children[0]).get("type") != 10:
        raise SetupError("Invalid Kanban starter layout")
    text = obj(children[0]).get("content")
    if len(children) == 1 and text == _body(key):
        return False
    expected = _starter(key, True)["components"][0]["components"]
    head, row = obj(expected[0]), obj(expected[1])
    wanted = row.get("components")
    if len(children) == 2 and text == head.get("content") and obj(children[1]).get("type") == 1:
        buttons = obj(children[1]).get("components")
        if (isinstance(buttons, list) and len(buttons) == 1
                and isinstance(wanted, list) and len(wanted) == 1):
            button, target = obj(buttons[0]), obj(wanted[0])
            if all(button.get(field, False if field == "disabled" else None) == value
                   for field, value in target.items()):
                return True
    raise SetupError("Kanban starter marker does not match its bound task")


def task_identity(provision, nonce, slug, source):
    return {"scope": provision, "installation": nonce, "board": slug,
            "source": sha256(source.as_uri().encode()).hexdigest()}


def task_binding(directory, identity, thread_id):
    data = _journal(directory / TASK_STATE, identity)
    for key, row in data["tasks"].items():
        if row is not None and row["thread_id"] == thread_id and not row.get("needs_readback"):
            return key, row["status"], row["tag_id"], data["salt"]
    return None


def task_id_for_key(source, key, salt):
    matches = [task for task, _ in task_statuses(source) if _key(salt, task) == key]
    if len(matches) != 1:
        raise SetupError("Kanban post has no unique native task")
    return matches[0]


@dataclass(frozen=True)
class Post:
    archived: bool
    locked: bool
    tags: list[str]
    controls: bool


class TaskForum:
    """Discord wire boundary. The gateway supplies the fresh, scoped forum gate."""

    def __init__(self, api: API, provision: dict, authorize):
        self.api = api
        self.bot_id = provision["bot_id"]
        self.guild_id = provision["guild_id"]
        self.forum_id = provision["kanban_forum_id"]
        self.authorize = authorize
        self.channel = f"/channels/{self.forum_id}"

    async def request(self, method, path, payload=None):
        return obj(await asyncio.to_thread(self.api.request, method, path, payload))

    async def create(self, key, tag, *, controls=False):
        post = await self.request("POST", self.channel + "/threads", {
            "name": _title(key), "applied_tags": [tag], "message": _starter(key, controls),
        })
        thread_id = snowflake(post.get("id"))
        if obj(post.get("message")).get("id") != thread_id:
            raise SetupError("Invalid Kanban forum creation receipt")
        return thread_id

    async def inspect(self, thread_id, key):
        channel = f"/channels/{thread_id}"
        thread = await self.request("GET", channel)
        if (thread.get("id"), thread.get("guild_id"), thread.get("parent_id"), thread.get("owner_id"),
                thread.get("type"), thread.get("name")) != (
                thread_id, self.guild_id, self.forum_id, self.bot_id, _PUBLIC_THREAD, _title(key)):
            raise SetupError("Kanban post no longer matches its bound task")
        starter = await self.request("GET", f"{channel}/messages/{thread_id}")
        components = starter.get("components")
        if (starter.get("id") != thread_id or starter.get("channel_id") != thread_id
                or obj(starter.get("author")).get("id") != self.bot_id
                or not isinstance(starter.get("flags"), int) or not starter["flags"] & V2
                or not isinstance(components, list) or len(components) != 1
                or obj(components[0]).get("type") != 17):
            raise SetupError("Invalid Kanban starter message")
        controls = _starter_controls(components[0].get("components"), key)
        metadata = obj(thread.get("thread_metadata"))
        archived, locked = metadata.get("archived"), metadata.get("locked")
        tags = thread.get("applied_tags", [])
        if type(archived) is not bool or type(locked) is not bool or not isinstance(tags, list):
            raise SetupError("Missing Kanban forum thread metadata")
        return Post(archived, locked, [snowflake(tag) for tag in tags], controls)

    async def pending_candidates(self, pending):
        guild, forum, _ = await self.authorize()
        keys = {_title(key): key for key in pending}
        result = {key: set() for key in pending}

        def collect(thread):
            key = keys.get(thread.name)
            if (key is not None and thread.parent_id == forum.id and str(thread.owner_id) == self.bot_id):
                result[key].add(snowflake(str(thread.id)))

        for thread in await guild.active_threads():
            collect(thread)
        async for thread in forum.archived_threads(limit=None):
            collect(thread)
        return result

    async def reconcile_status(self, thread_id, key, status, tag, *, before_patch, created=False):
        post = await self.inspect(thread_id, key)

        def matches(post):
            # An unchanged active status may be auto-archived by Discord. Only a
            # real status transition that needs retagging reopens an unlocked post.
            return post.archived if status == ARCHIVED else post.tags == [tag]

        if matches(post):
            return post
        if post.locked or created:
            return None
        _, _, fresh = await self.authorize()
        if status != ARCHIVED and fresh[status] != tag:
            raise SetupError("Kanban status tags changed during reconciliation")
        payload = {"archived": True} if status == ARCHIVED else {"applied_tags": [tag], "archived": False}
        before_patch()
        await self.request("PATCH", f"/channels/{thread_id}", payload)
        post = await self.inspect(thread_id, key)
        return post if matches(post) else None

    async def install_controls(self, thread_id, key):
        payload = _starter(key, True)
        await self.request("PATCH", f"/channels/{thread_id}/messages/{thread_id}", payload)
        return (await self.inspect(thread_id, key)).controls


async def reconcile(directory: Path, home: Path, provision, nonce, api: API, fetch_forum, *, guarded=False):
    """Run under the profile provisioning lock; never confirm from a POST/PATCH receipt."""
    scope = Scope(provision["guild_id"], provision["kanban_forum_id"])
    slug = approved_board(directory, scope, for_tasks=True)
    if slug is None or (source := await asyncio.to_thread(board_path, home, slug)) is None:
        return
    path = directory / TASK_STATE
    identity = task_identity(provision, nonce, slug, source)
    data = _journal(path, identity)
    tasks = data["tasks"]
    bound_threads = {row["thread_id"] for row in tasks.values() if row is not None}
    rows = await asyncio.to_thread(task_statuses, source)

    async def authorize():
        if (approved_board(directory, scope, for_tasks=True) != slug
                or await asyncio.to_thread(board_path, home, slug) != source):
            raise SetupError("Kanban board approval changed during reconciliation")
        guild, forum = await fetch_forum()
        return guild, forum, status_tags(forum)

    remote = TaskForum(api, provision, authorize)
    _, _, tags = await authorize()
    def write_enabled():
        return guarded and approved_board(directory, scope, for_write=True) == slug

    candidates = None
    for task_id, status in rows:
        key = _key(data["salt"], task_id)
        if status not in tags and status != ARCHIVED:
            continue  # Never project unknown or arbitrary values.
        tag = tags.get(status)
        current = tasks.get(key)
        if (current is not None and not current.get("needs_readback")
                and current["status"] == status and current["tag_id"] == tag
                and (not write_enabled() or current.get("controls") or status == ARCHIVED)):
            continue
        created = False
        if current is not None:
            thread_id = current["thread_id"]
        elif key in tasks:
            if candidates is None:
                candidates = await remote.pending_candidates({k for k, value in tasks.items() if value is None})
            ids = candidates[key]
            if len(ids) != 1:
                continue  # Absence and multiple matches do not authorize recreating.
            thread_id = next(iter(ids))
        elif status == ARCHIVED:
            continue
        else:
            _, _, fresh = await authorize()
            if fresh[status] != tag:
                raise SetupError("Kanban status tags changed during reconciliation")
            tasks[key] = None
            write(path, data)  # Durable before any network attempt; never a blind retry.
            try:
                thread_id = await remote.create(key, tag, controls=write_enabled())
            except CallError as exc:
                if exc.rejected:
                    del tasks[key]  # An explicit Discord rejection proves no post was created.
                    write(path, data)
                raise
            created = True
        if current is None and thread_id in bound_threads:
            raise SetupError("Kanban forum receipt belongs to a different task")

        def before_patch():
            # Preserve the last confirmation but invalidate the cached equality
            # check: a lost PATCH may apply even if the native task reverts.
            if current is not None and not current.get("needs_readback"):
                current["needs_readback"] = True
                write(path, data)

        try:
            post = await remote.reconcile_status(thread_id, key, status, tag, before_patch=before_patch, created=created)
            if post is not None:
                receipt = {"thread_id": thread_id, "status": status, "tag_id": tag}
                if post.controls:
                    receipt["controls"] = True
                tasks[key] = receipt
                write(path, data)
                bound_threads.add(thread_id)
                if not (post.controls or post.archived or post.locked or status == ARCHIVED) and write_enabled():
                    await authorize()
                    if write_enabled() and await remote.install_controls(thread_id, key):
                        receipt["controls"] = True
                        write(path, data)
            else:
                log.warning("DiscordHermesManager could not confirm the requested Kanban post status")
        except SetupError as exc:
            if isinstance(exc, CallError) and exc.status not in {404}:
                raise  # Stop on transport/access/rate-limit failures instead of spraying requests.
            log.warning("DiscordHermesManager could not verify a Kanban task post; will not replace it")
