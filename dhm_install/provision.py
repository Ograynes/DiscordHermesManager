"""Owner-scoped reconciliation of the four bootstrap resources (no PATCH or DELETE)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .discord import API, CallError, SetupError, bitfield, indexed, obj, objects, snowflake
from .state import JOURNAL, SCOPE, SLOTS, locked, open_journal, provisioned_scope, read, write

ADMINISTRATOR = 1 << 3
MANAGE_CHANNELS = 1 << 4
VIEW_CHANNEL = 1 << 10
SEND_MESSAGES = 1 << 11
READ_MESSAGE_HISTORY = 1 << 16
MANAGE_ROLES = 1 << 28
SEND_MESSAGES_IN_THREADS = 1 << 38
CHANNEL_ACCESS = VIEW_CHANNEL | SEND_MESSAGES | READ_MESSAGE_HISTORY | SEND_MESSAGES_IN_THREADS
REQUIRED = CHANNEL_ACCESS | MANAGE_CHANNELS | MANAGE_ROLES
REQUIRED_PERMISSIONS = {
    MANAGE_CHANNELS: "Manage Channels", MANAGE_ROLES: "Manage Roles",
    VIEW_CHANNEL: "View Channel", SEND_MESSAGES: "Send Messages",
    READ_MESSAGE_HISTORY: "Read Message History", SEND_MESSAGES_IN_THREADS: "Send Messages in Threads",
}
CATEGORY, TEXT, FORUM = 4, 0, 15
CHANNELS = {"category": (CATEGORY, "Hermes"), "config_channel": (TEXT, "hermes-config"),
            "kanban_forum": (FORUM, "kanban")}
KANBAN_TAGS = ("triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done")


@dataclass(frozen=True)
class Preflight:
    guild: str
    bot: str
    application: str
    owner: str
    roles: dict[str, dict]
    channels: dict[str, dict]

    @property
    def base(self) -> str:
        return f"/guilds/{self.guild}"


def preflight(api: API, guild_id: str) -> Preflight:
    bot = obj(api.request("GET", "/users/@me"))
    bot_id = snowflake(bot.get("id"))
    if bot.get("bot") is not True:
        raise SetupError("Discord did not authenticate a bot account.")
    app = obj(api.request("GET", "/applications/@me"))
    app_id = snowflake(app.get("id"))
    if app.get("bot") is not None and snowflake(obj(app["bot"]).get("id")) != bot_id:
        raise SetupError("Discord application and bot identities do not match.")
    install = app.get("integration_types_config")
    if install:
        guild_install = obj(install).get("0")
        if not isinstance(guild_install, dict):
            raise SetupError("Enable Guild Install for this Discord application; User Install is insufficient.")
        params = guild_install.get("oauth2_install_params")
    else:
        params = app.get("install_params")
    if params is not None:
        scopes = obj(params).get("scopes")
        if not isinstance(scopes, list) or "bot" not in scopes:
            raise SetupError("Add the bot scope to the application's Guild Install settings.")

    base = f"/guilds/{guild_id}"
    guild = obj(api.request("GET", base))
    owner_id = snowflake(guild.get("owner_id"))
    if snowflake(guild.get("id")) != guild_id:
        raise SetupError("Discord returned a different guild than requested.")
    if app.get("team") is not None:
        app_owner_id = snowflake(obj(app["team"]).get("owner_user_id"))
    else:
        app_owner_id = snowflake(obj(app.get("owner")).get("id"))
    if app_owner_id != owner_id or owner_id == bot_id:
        raise SetupError("The guild owner must also own the bot application (or its developer team).")
    if not isinstance(guild.get("features"), list) or "COMMUNITY" not in guild["features"]:
        raise SetupError("Enable Discord Community manually on the target guild before provisioning forums.")

    member = obj(api.request("GET", f"{base}/members/{bot_id}"))
    if (snowflake(obj(member.get("user")).get("id")) != bot_id or member.get("pending") is True
            or member.get("communication_disabled_until") is not None):
        raise SetupError("Could not verify an unrestricted bot membership in this guild.")
    roles = indexed(api.request("GET", f"{base}/roles"))
    if not isinstance(member.get("roles"), list):
        raise SetupError("Discord did not return the bot's guild roles.")
    role_ids = {snowflake(role_id) for role_id in member["roles"]}
    if guild_id not in roles or not role_ids <= roles.keys():
        raise SetupError("Discord returned an inconsistent guild role list.")
    if not any(roles[r].get("managed") is True and obj(roles[r].get("tags") or {}).get("bot_id") == bot_id
               for r in role_ids):
        raise SetupError("Install the bot into this guild with the bot scope, not User Install alone.")
    permissions = 0
    for role_id in role_ids | {guild_id}:
        permissions |= bitfield(roles[role_id].get("permissions"))
    # Administrator is accepted by owner decision; it implies every required
    # permission, so only genuinely missing bits are refused below.
    if permissions & ADMINISTRATOR:
        permissions |= REQUIRED
    missing = [label for permission, label in REQUIRED_PERMISSIONS.items() if not permissions & permission]
    if missing:
        raise SetupError("Bot is missing guild permissions: " + ", ".join(missing) + ".")

    channels = indexed(api.request("GET", f"{base}/channels"))
    # Some documented guild collection objects may omit guild_id. The targeted
    # GET /channels/{id} below must prove the guild identity before adoption.
    if any(channel.get("guild_id", guild_id) != guild_id for channel in channels.values()):
        raise SetupError("Discord returned channels from outside the requested guild.")
    return Preflight(guild_id, bot_id, app_id, owner_id, roles, channels)


def role_payload(data: dict) -> dict:
    # The unguessable suffix distinguishes recovery of our incomplete POST from
    # any ordinary admin role. This is a gate identity, not a Discord admin role.
    return {"name": "Hermes Manager " + data["nonce"], "permissions": "0", "hoist": False, "mentionable": False}


def acl(scope: Preflight, admin_id: str) -> list[dict]:
    return [
        {"id": scope.guild, "type": 0, "allow": "0", "deny": str(VIEW_CHANNEL)},
        {"id": admin_id, "type": 0, "allow": str(CHANNEL_ACCESS), "deny": "0"},
        {"id": scope.bot, "type": 1, "allow": str(CHANNEL_ACCESS), "deny": "0"},
    ]


def topic(data: dict, slot: str) -> str:
    return f"[discord-hermes-manager:v1:{data['nonce']}:{slot}]"


def channel_payload(scope: Preflight, data: dict, slot: str) -> dict:
    kind, name = CHANNELS[slot]
    payload = {"type": kind, "name": name, "permission_overwrites": acl(scope, data["ids"]["admin_role"])}
    if slot != "category":
        payload.update(parent_id=data["ids"]["category"], topic=topic(data, slot))
    if slot == "kanban_forum":
        payload["available_tags"] = [{"name": tag, "moderated": False} for tag in KANBAN_TAGS]
    return payload


def _permissions(value) -> dict[str, tuple[int, int, int]]:
    result = {}
    for key, item in indexed(value).items():
        kind = item.get("type")
        if type(kind) is not int or kind not in (0, 1):
            raise SetupError("Discord returned an invalid permission overwrite type.")
        result[key] = (kind, bitfield(item.get("allow")), bitfield(item.get("deny")))
    return result


def validate_role(role: dict, expected: dict, role_id: str) -> None:
    if (role.get("id") != role_id or role.get("managed") is not False or role.get("tags")
            or bitfield(role.get("permissions")) or any(role.get(k) != v for k, v in expected.items())):
        raise SetupError("The Hermes admin role differs from the zero-permission role the installer owns.")


def validate_channel(channel: dict, expected: dict, guild_id: str, channel_id: str, slot: str) -> None:
    if (channel.get("id") != channel_id or channel.get("guild_id") != guild_id
            or any(channel.get(field) != expected.get(field) for field in ("name", "type", "parent_id", "topic"))
            or _permissions(channel.get("permission_overwrites")) != _permissions(expected["permission_overwrites"])):
        raise SetupError(f"The managed {slot} identity, location, marker or private audience has drifted.")
    if slot == "kanban_forum":
        tags = objects(channel.get("available_tags"))
        names = [tag.get("name") for tag in tags]
        if (len(tags) != len(KANBAN_TAGS) or any(tag.get("moderated") is not False for tag in tags)
                or any(not isinstance(name, str) or name not in KANBAN_TAGS for name in names)
                or len(set(names)) != len(KANBAN_TAGS)):
            raise SetupError("Managed Kanban tags have drifted; review them in Discord before retrying.")


def candidates(scope: Preflight, data: dict, slot: str) -> list[str]:
    if slot == "admin_role":
        return [key for key, value in scope.roles.items() if value.get("name") == role_payload(data)["name"]]
    name = CHANNELS[slot][1]
    parent = data["ids"].get("category")
    if slot == "category":
        return [key for key, value in scope.channels.items()
                if isinstance(value.get("name"), str) and value["name"].casefold() == name.casefold()]
    return [key for key, value in scope.channels.items()
            if value.get("topic") == topic(data, slot)
            or (parent is not None and value.get("parent_id") == parent and value.get("name") == name)]


def validate(api: API, scope: Preflight, data: dict, slot: str, target: str, *, fresh_role=False) -> None:
    if target in {scope.guild, scope.bot, scope.owner, scope.application} or target in (
        value for key, value in data["ids"].items() if key != slot
    ):
        raise SetupError("Discord returned a resource ID belonging to a different identity.")
    if slot == "admin_role":
        roles = indexed(api.request("GET", f"{scope.base}/roles")) if fresh_role else scope.roles
        if target not in roles:
            raise SetupError("The recorded Hermes admin role is missing; refusing to replace its identity.")
        validate_role(roles[target], role_payload(data), target)
    else:
        channel = obj(api.request("GET", f"/channels/{target}"))
        validate_channel(channel, channel_payload(scope, data, slot), scope.guild, target, slot)


def reconcile_observed(api: API, scope: Preflight, data: dict, journal: Path, check: bool) -> None:
    # Verify ALL existing resources and collisions before issuing any POST.
    for slot in SLOTS:
        current = data["ids"].get(slot)
        matches = candidates(scope, data, slot)
        if current is None and data["pending"] == slot:
            if len(matches) != 1:
                raise SetupError(f"Unconfirmed {slot} create; found {len(matches)} possible matches. "
                                 "No write was retried. Review Discord and preserve the journal.")
            validate(api, scope, data, slot, matches[0])
            data["ids"][slot] = matches[0]
            data["pending"] = None
            if not check:
                write(journal, data)
        elif current is not None:
            if any(match != current for match in matches):
                raise SetupError(f"Conflicting {slot} resources found; nothing was adopted.")
            validate(api, scope, data, slot, current)
        elif matches:
            raise SetupError(f"A resource conflicts with the required {slot}; refusing to adopt or change it.")


def setup(api: API, directory: Path, guild_id: str, *, check: bool = False,
          expected_owner: str | None = None, required_role: str | None = None) -> dict:
    guild_id = snowflake(guild_id)
    with locked(directory):
        scope = preflight(api, guild_id)
        if expected_owner is not None and scope.owner != expected_owner:
            raise SetupError("Only the current server owner can confirm deployment.")
        if required_role is not None:
            role = scope.roles.get(required_role)
            if required_role == scope.guild or role is None or role.get("managed") is not False:
                raise SetupError("Choose a current, manually managed role other than @everyone.")
        journal = directory / JOURNAL
        data = open_journal(directory, scope.guild, scope.bot, scope.application, scope.owner)
        reconcile_observed(api, scope, data, journal, check)
        if check:
            return {"guild_id": guild_id, "verified": list(data["ids"]),
                    "would_create": [slot for slot in SLOTS if slot not in data["ids"]]}

        changed = False
        for slot in SLOTS:
            if slot in data["ids"]:
                continue
            changed = True
            is_role = slot == "admin_role"
            payload = role_payload(data) if is_role else channel_payload(scope, data, slot)
            data["pending"] = slot
            write(journal, data)
            try:
                receipt = obj(api.request("POST", f"{scope.base}/{'roles' if is_role else 'channels'}", payload))
            except CallError as exc:
                if exc.rejected:
                    data["pending"] = None
                    write(journal, data)
                raise
            resource_id = snowflake(receipt.get("id"))
            validate(api, scope, data, slot, resource_id, fresh_role=is_role)
            data["ids"][slot] = resource_id
            data["pending"] = None
            write(journal, data)

        if changed:
            observed = preflight(api, guild_id)
            if (observed.bot, observed.application, observed.owner) != (scope.bot, scope.application, scope.owner):
                raise SetupError("The guild owner or bot changed during provisioning; refusing to publish scope.")
            reconcile_observed(api, observed, data, journal, check=True)
        # The runtime gets no partial scope. Reruns do not rewrite unchanged files.
        result = provisioned_scope(data)
        destination = directory / SCOPE
        if read(destination) != result:
            write(destination, result)
        return result
