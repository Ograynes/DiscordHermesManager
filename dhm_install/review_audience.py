"""Bounded, fresh Discord visibility evidence; no prompt or credential handling."""
from __future__ import annotations

from hashlib import sha256
import json
from typing import Any

from .discord import API, SetupError, bitfield, indexed, obj, objects, snowflake

ADMIN = 1 << 3
VIEW = 1 << 10
HISTORY = 1 << 16
TEXT = 0
ANNOUNCEMENT = 5
PUBLIC_THREAD = 11
ANNOUNCEMENT_THREAD = 10
FORUM = 15
MEDIA = 16
LIST_LIMIT = 1000  # Discord's REST maximum; a full page is not proof of completeness.


def _channel(api: API, guild_id: str, channel_id: str) -> dict:
    raw = obj(api.request("GET", f"/channels/{snowflake(channel_id)}"))
    if raw.get("id") != channel_id or raw.get("guild_id") != guild_id:
        raise SetupError("Channel identity changed")
    return raw


def _overwrites(raw: dict) -> dict[tuple[int, str], tuple[int, int]]:
    result = {}
    for entry in objects(raw.get("permission_overwrites")):
        kind = entry.get("type")
        identity = kind, snowflake(entry.get("id"))
        if type(kind) is not int or kind not in (0, 1) or identity in result:
            raise SetupError("Invalid channel permission evidence")
        allow, deny = bitfield(entry.get("allow")), bitfield(entry.get("deny"))
        if allow & deny:
            raise SetupError("Contradictory channel permission evidence")
        result[identity] = allow, deny
    return result


def _visible(*, guild: str, owner: str, roles: dict[str, int], members: dict[str, tuple[str, ...]],
             acl: dict[tuple[int, str], tuple[int, int]]) -> dict[str, bool]:
    readers = {}
    everyone_allow, everyone_deny = acl.get((0, guild), (0, 0))
    for member, assigned in members.items():
        base = roles[guild]
        allow = deny = 0
        for rid in assigned:
            base |= roles[rid]
            role_allow, role_deny = acl.get((0, rid), (0, 0))
            allow |= role_allow
            deny |= role_deny
        if member == owner or base & ADMIN:
            readers[member] = True
            continue
        effective = (((base & ~everyone_deny) | everyone_allow) & ~deny) | allow
        member_allow, member_deny = acl.get((1, member), (0, 0))
        effective = (effective & ~member_deny) | member_allow
        if effective & VIEW:
            readers[member] = bool(effective & HISTORY)
    return readers


def observe(api: API, *, guild: str, owner: str, bot: str, source: str, review: str,
            author: str, op: str, category: str | None, excluded: frozenset[str]) -> str:
    """Return a conservative fingerprint, never fallback to cache or a partial roster.

    Bind live visibility and permission to read history. The complete
    role/overwrite evidence is bound even if a change
    does not alter the current reader set. Private threads are not supported.
    """
    remote = obj(api.request("GET", f"/guilds/{snowflake(guild)}"))
    if remote.get("id") != guild or remote.get("owner_id") != owner:
        raise SetupError("Server identity changed")
    raw_roles = indexed(remote.get("roles"))
    if guild not in raw_roles or op not in raw_roles or op == guild or raw_roles[op].get("managed") is not False:
        raise SetupError("Invalid operator role evidence")
    roles = {rid: bitfield(item.get("permissions")) for rid, item in raw_roles.items()}

    raw_members = objects(api.request("GET", f"/guilds/{guild}/members?limit={LIST_LIMIT}"))
    if len(raw_members) >= LIST_LIMIT:
        raise SetupError("Cannot verify the full membership of this server")
    members = {}
    for raw in raw_members:
        mid = snowflake(obj(raw.get("user")).get("id"))
        assigned = raw.get("roles")
        if mid in members or not isinstance(assigned, list):
            raise SetupError("Invalid server membership evidence")
        assigned = tuple(sorted(snowflake(rid) for rid in assigned))
        if len(set(assigned)) != len(assigned) or guild in assigned or not set(assigned) <= roles.keys():
            raise SetupError("Role evidence changed during membership read")
        members[mid] = assigned
    if not {owner, bot, author} <= members.keys() or author == owner or op in members[author]:
        raise SetupError("Required server membership changed")

    origin = _channel(api, guild, source)
    destination = origin
    kind = origin.get("type")
    if kind in (PUBLIC_THREAD, ANNOUNCEMENT_THREAD):
        destination = _channel(api, guild, snowflake(origin.get("parent_id")))
    elif kind not in (TEXT, ANNOUNCEMENT):
        raise SetupError("Source channel readership is unsupported")
    if destination.get("type") not in (TEXT, ANNOUNCEMENT, FORUM, MEDIA):
        raise SetupError("Invalid source channel ancestry")
    if category is not None and destination.get("parent_id") != category:
        raise SetupError("Source channel scope changed")
    review_channel = _channel(api, guild, review)
    if review_channel.get("type") != TEXT or {source, destination.get("id")} & (excluded | {review}):
        raise SetupError("Invalid review channel")

    source_acl = _overwrites(destination)
    review_acl = _overwrites(review_channel)
    public_allow, public_deny = review_acl.get((0, guild), (0, 0))
    bot_allow, bot_deny = review_acl.get((1, bot), (0, 0))
    if (len(review_acl) != 2 or public_allow & VIEW or not public_deny & VIEW
            or not bot_allow & VIEW or bot_deny & VIEW):
        raise SetupError("Review channel is no longer private")
    source_readers = _visible(guild=guild, owner=owner, roles=roles, members=members, acl=source_acl)
    review_readers = _visible(guild=guild, owner=owner, roles=roles, members=members, acl=review_acl)
    if not {owner, bot, author} <= source_readers.keys() or not {owner, bot} <= review_readers.keys():
        raise SetupError("Required source or review access changed")

    def entries(acl):
        return sorted((kind, rid, allow, deny) for (kind, rid), (allow, deny) in acl.items())

    evidence: list[Any] = [guild, owner, bot, author, op, source, kind, destination.get("id"),
                           destination.get("type"), destination.get("parent_id"), review,
                           sorted(roles.items()), entries(source_acl), entries(review_acl),
                           sorted(source_readers.items()), sorted(review_readers.items())]
    return sha256(json.dumps(evidence, separators=(",", ":")).encode()).hexdigest()