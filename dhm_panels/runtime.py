"""Native discord.py bridge for the scoped landing panels."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING

from ..dhm_install.cli import PLUGIN_NAME
from ..dhm_install.discord import API, DiscordAPI, SetupError
from ..dhm_install.provision import (CHANNELS, CHANNEL_ACCESS, VIEW_CHANNEL, role_payload, topic)
from ..dhm_install.state import SCOPE, SLOTS, locked, open_journal, read, write
from .components import PREFIX, config_panel, execution_panel, kanban_panel, notice
from .config_controls import EDITOR_PREFIX, OPEN_CONFIG, ConfigControls
from .extension_controls import EXTENSION_PREFIX, ExtensionControls, extensions_panel
from .extension_inventory import ExtensionInventory
from .hermes_views import HermesViews
from .i18n import EN as EN_DEFAULT, normalize_locale, t
from .kanban_controls import KanbanControls
from .kanban_source import approved_board
from .kanban_tasks import TASK_PREFIX, reconcile
from .model_settings import ModelSettings
from .modes import Scope, snowflake
from .profile_config import EditRefused
from .project_controls import PROJECT_PREFIX, ProjectControls, projects_panel
from .project_store import ProjectRefused
from .routes import Binding, PanelRouter, Surface

if TYPE_CHECKING:
    from .thread_controls import ThreadControls

log = logging.getLogger(__name__)
PANEL_STATE = "panels.json"
_PANEL_SLOTS = {Surface.CONFIG: "config_channel", Surface.KANBAN: "kanban_forum",
                Surface.PROJECTS: "config_channel", Surface.EXTENSIONS: "config_channel",
                Surface.EXECUTION: "config_channel"}
_PANEL_LAYOUTS = {Surface.CONFIG: config_panel, Surface.KANBAN: kanban_panel,
                  Surface.PROJECTS: projects_panel, Surface.EXTENSIONS: extensions_panel,
                  Surface.EXECUTION: execution_panel}
_NONCE_SUFFIX = {Surface.PROJECTS: "p", Surface.EXTENSIONS: "e", Surface.EXECUTION: "x"}
_DENIED = "These controls are unavailable here or you do not have the configured role."
KANBAN_SYNC_SECONDS = 60


def wire_discord(bot, adapter, *, spawn_task):
    # Hermes calls this after first READY and again for a rebuilt native client.
    # Neither registering the plugin nor running its bootstrap requires the SDK.
    import discord
    from gateway.platforms.base import resolve_proxy_url
    from hermes_constants import get_hermes_home
    from plugins.plugin_storage import plugin_data_dir

    if not hasattr(discord.ui, "LayoutView"):
        log.warning("DiscordHermesManager panels require discord.py Components V2 support")
        return
    runtime = DiscordPanels(bot, discord, get_hermes_home(), plugin_data_dir(PLUGIN_NAME),
                            project_rollout=(adapter.config.extra or {}).get("project_forums"))
    runtime.kanban_controls = KanbanControls(runtime, _installation)
    bot.add_listener(runtime.on_interaction, "on_interaction")
    bot.add_listener(runtime.mount, "on_ready")
    # Project-thread controls need a patched-adapter seam; stock gateways stay fail-closed.
    try:
        from .thread_controls import ThreadControls
        runtime.thread_controls = ThreadControls.attach(runtime, adapter, installation=_installation, layout=_layout)
        if runtime.thread_controls is None:
            log.debug("DiscordHermesManager: project thread controls are not wired by this adapter")
    except (SetupError, OSError) as exc:
        log.warning("DiscordHermesManager: project thread controls unavailable (%s)", type(exc).__name__)
    # The SDK retries non-idempotent forum POSTs after ambiguous 5xx. Use the
    # existing single-attempt transport, never bypassing a gateway proxy.
    if not resolve_proxy_url(platform_env_var="DISCORD_PROXY"):
        try:
            runtime.task_api = DiscordAPI(adapter.config.token or "")
        except SetupError:
            log.warning("DiscordHermesManager: Kanban task transport unavailable")
    if runtime.task_api is not None:
        bot.add_listener(runtime.sync_on_ready, "on_ready")
        bot.add_listener(runtime.sync_on_ready, "on_resumed")
        bot.add_listener(runtime.sync_offline, "on_disconnect")
        spawn_task(runtime.poll_kanban(), name="dhm-kanban-tasks")
    if bot.is_ready():
        asyncio.get_running_loop().create_task(runtime.mount())
        if runtime.task_api is not None:
            spawn_task(runtime.sync_on_ready(), name="dhm-kanban-initial")


def _installation(directory):
    provision = read(directory / SCOPE)
    if provision is None:
        return None
    fields = ("guild_id", "bot_id", "application_id", "guild_owner_id", *(f"{s}_id" for s in SLOTS))
    if (type(provision.get("schema_version")) is not int or provision["schema_version"] != 1
            or any(not snowflake(provision.get(key)) for key in fields)):
        raise SetupError("Invalid published panel scope")
    journal = open_journal(directory, *(provision[key] for key in fields[:4]))
    return provision, journal


def _bindings(directory, provision):
    state = read(directory / PANEL_STATE)
    if state is None:
        return {}, {}
    entries = state.get("panels")
    if state.get("scope") != provision or not isinstance(entries, dict):
        raise SetupError("Panel bindings differ from provisioned scope")
    bindings = {}
    for name, receipt in entries.items():
        if name not in _PANEL_SLOTS:
            raise SetupError("Unknown panel binding")
        if receipt is None:  # A POST may have succeeded without a durable receipt.
            continue
        surface = Surface(name)
        if not isinstance(receipt, dict) or not snowflake(message_id := receipt.get("message_id")):
            raise SetupError("Invalid panel message binding")
        thread_id = receipt.get("thread_id")
        # Discord uses the same ID for a forum post and its starter message.
        if ((surface == Surface.KANBAN and thread_id != message_id)
                or (surface != Surface.KANBAN and thread_id is not None) or message_id in bindings):
            raise SetupError("Invalid panel channel binding")
        bindings[message_id] = Binding(Scope(provision["guild_id"], provision[f"{_PANEL_SLOTS[surface]}_id"],
                                             thread_id), surface)
    return entries, bindings


def _layout(discord, payload):
    # The Bot-level listener, not discord.py's view callbacks, dispatches controls.
    view = discord.ui.LayoutView(timeout=None)
    for container in payload["components"]:
        children = []
        for item in container["components"]:
            if item["type"] == 10:
                children.append(discord.ui.TextDisplay(item["content"]))
            elif item["type"] == 1 and all(child["type"] == 2 for child in item["components"]):
                children.append(discord.ui.ActionRow(*(discord.ui.Button(
                    label=child["label"], custom_id=child["custom_id"], disabled=child["disabled"],
                    style=discord.ButtonStyle(child["style"]),
                ) for child in item["components"])))
            elif item["type"] == 1 and len(item["components"]) == 1 and item["components"][0]["type"] == 3:
                select = item["components"][0]
                children.append(discord.ui.ActionRow(discord.ui.Select(
                    custom_id=select["custom_id"], placeholder=select.get("placeholder"),
                    min_values=select["min_values"], max_values=select["max_values"],
                    options=[discord.SelectOption(**option) for option in select["options"]],
                )))
            else:
                raise ValueError("Unsupported native panel component")
        view.add_item(discord.ui.Container(*children))
    return view


class DiscordPanels:
    def __init__(self, bot, discord, home: Path, directory: Path, *, project_rollout=None):
        self.bot, self.discord, self.home, self.directory = bot, discord, home, directory
        self.views = HermesViews(home, directory)
        self.config_controls = ConfigControls()
        self.model_settings = ModelSettings(home, directory)
        self.project_controls = ProjectControls(self, project_rollout)
        self.extension_controls = ExtensionControls(self, ExtensionInventory(home, directory))
        self.thread_controls: ThreadControls | None = None
        self.kanban_controls: KanbanControls | None = None
        self.mentions = discord.AllowedMentions.none()
        self.mount_lock = asyncio.Lock()
        self.task_api: API | None = None
        self.online = False

    def _managed_role(self, role, journal):
        # The installer-owned gate role: unmanaged, untagged, zero permissions, exact name.
        return not (role is None or role.managed or role.tags is not None or role.permissions.value
                    or role.name != role_payload(journal)["name"])

    def _overwrites(self, channel):
        overwrites = {}
        for target, permissions in channel.overwrites.items():
            is_role = isinstance(target, self.discord.Role) or (
                isinstance(target, self.discord.Object) and target.type is self.discord.Role)
            allow, deny = permissions.pair()
            overwrites[str(target.id), is_role] = allow.value, deny.value
        return overwrites

    def _guild(self, provision, journal):
        if (str(getattr(self.bot.user, "id", None)) != provision["bot_id"]
                or str(self.bot.application_id) != provision["application_id"]):
            return None
        guild = self.bot.get_guild(int(provision["guild_id"]))
        if guild is None or guild.unavailable or str(guild.owner_id) != provision["guild_owner_id"]:
            return None
        if not self._managed_role(guild.get_role(int(provision["admin_role_id"])), journal):
            return None
        return guild

    def _managed_channel(self, channel, guild, provision, journal, slot):
        kind, name = CHANNELS[slot]
        if (channel is None or str(channel.id) != provision[f"{slot}_id"] or channel.guild.id != guild.id
                or channel.type.value != kind or channel.name != name
                or (slot != "category" and (str(channel.category_id) != provision["category_id"]
                                            or channel.topic != topic(journal, slot)))):
            return False
        expected = {
            (provision["guild_id"], True): (0, VIEW_CHANNEL),
            (provision["admin_role_id"], True): (CHANNEL_ACCESS, 0),
            (provision["bot_id"], False): (CHANNEL_ACCESS, 0),
        }
        return self._overwrites(channel) == expected

    async def current_access(self, interaction):
        """Fresh server-side OP gate for reserved interactions.

        Guild, bot/application, the exact managed OP role, the member and the channel are
        re-fetched from Discord on every interaction: an interaction payload snapshot, a
        cache or a visible button is never authorization. On absent or divergent proof the
        interaction is refused without any effect.
        """
        install = _installation(self.directory)
        if install is None:
            return False
        provision, journal = install
        if (str(interaction.guild_id) != provision["guild_id"]
                or str(interaction.application_id) != provision["application_id"]
                or self._guild(provision, journal) is None):
            return False
        channel = interaction.channel
        if isinstance(channel, self.discord.Thread) and str(channel.parent_id) == provision["kanban_forum_id"]:
            slot = "kanban_forum"
        elif str(interaction.channel_id) == provision["config_channel_id"]:
            slot = "config_channel"
        else:
            return False
        fresh = await self.bot.fetch_guild(int(provision["guild_id"]), with_counts=False)
        if (str(fresh.id) != provision["guild_id"] or str(fresh.owner_id) != provision["guild_owner_id"]
                or not self._managed_role(fresh.get_role(int(provision["admin_role_id"])), journal)):
            return False
        member, parent = await asyncio.gather(fresh.fetch_member(interaction.user.id),
                                              fresh.fetch_channel(int(provision[f"{slot}_id"])))
        return (member.id == interaction.user.id and member.guild.id == fresh.id
                and not (member.bot or member.pending or member.is_timed_out())
                and provision["admin_role_id"] in {str(role.id) for role in member.roles}
                and self._managed_channel(parent, fresh, provision, journal, slot)
                and parent.permissions_for(member).view_channel and _installation(self.directory) == install
                and self._guild(provision, journal) is not None)

    async def mount(self):
        async with self.mount_lock:
            try:
                install = _installation(self.directory)
                if install is None:
                    return
                provision, journal = install
                guild = self._guild(provision, journal)
                if guild is None or guild.me is None or guild.me.guild_permissions.administrator:
                    return
                # Prevent concurrent provisioning or publishing on this local profile.
                with locked(self.directory):
                    if _installation(self.directory) != install:
                        return
                    lang = normalize_locale(getattr(guild, "locale", None))
                    await self._mount(guild, provision, journal, lang)
            except (SetupError, OSError, self.discord.HTTPException):
                log.warning("DiscordHermesManager could not mount panels; check local state and Discord access")

    async def sync_offline(self):
        self.online = False

    async def sync_on_ready(self):
        self.online = True
        await self.sync_kanban()

    async def poll_kanban(self):
        while not self.bot.is_closed():
            await asyncio.sleep(KANBAN_SYNC_SECONDS)
            if not self.bot.is_closed():
                await self.sync_kanban()

    async def sync_kanban(self):
        from gateway.platforms.base import resolve_proxy_url

        async with self.mount_lock:
            try:
                if self.task_api is None or not self.online or resolve_proxy_url(platform_env_var="DISCORD_PROXY"):
                    return
                install = _installation(self.directory)
                if install is None:
                    return
                provision, journal = install
                scope = Scope(provision["guild_id"], provision["kanban_forum_id"])
                if approved_board(self.directory, scope, for_tasks=True) is None:
                    return

                async def fetch_forum():
                    guild = self._guild(provision, journal)
                    if (not self.online or self.bot.is_closed() or guild is None or guild.me is None
                            or guild.me.guild_permissions.administrator
                            or resolve_proxy_url(platform_env_var="DISCORD_PROXY")
                            or _installation(self.directory) != install):
                        raise SetupError("Kanban installation is not available")
                    forum = await guild.fetch_channel(int(scope.parent_id))
                    if not self.online or not self._managed_channel(forum, guild, provision, journal, "kanban_forum"):
                        raise SetupError("Managed Kanban forum privacy has drifted")
                    perms = forum.permissions_for(guild.me)
                    if not (perms.view_channel and perms.send_messages and perms.read_message_history
                            and perms.send_messages_in_threads and perms.manage_threads):
                        raise SetupError("Missing Kanban forum permissions")
                    return guild, forum

                with locked(self.directory):
                    await reconcile(self.directory, self.home, provision, journal["nonce"], self.task_api, fetch_forum,
                                    guarded=True)
            except (SetupError, OSError, ImportError, AttributeError, sqlite3.Error, self.discord.DiscordException):
                log.warning("DiscordHermesManager could not sync Kanban task cards; check board, private forum and state")

    async def _binding_alive(self, guild, provision, journal, surface, slot, receipt) -> bool:
        """Reconcile one recorded panel binding with its real Discord message.

        After a restart the stored receipt is only kept if the message still exists,
        is still authored by the provisioned bot, is still a Components V2 message in
        the same managed channel/thread. Anything else is drift, not a rebind target.
        """
        try:
            channel = await guild.fetch_channel(int(provision[f"{slot}_id"]))
            if not self._managed_channel(channel, guild, provision, journal, slot):
                return False
            if surface == Surface.KANBAN:
                thread = guild.get_channel(int(receipt["thread_id"]))
                if thread is None:
                    thread = await guild.fetch_channel(int(receipt["thread_id"]))
                if thread is None:
                    return False
                message = await thread.fetch_message(int(receipt["message_id"]))
                owner = thread
            else:
                message = await channel.fetch_message(int(receipt["message_id"]))
                owner = channel
            return (message is not None and str(message.id) == str(receipt["message_id"])
                    and str(message.author.id) == provision["bot_id"] and message.flags.components_v2
                    and message.channel.id == owner.id
                    and (surface == Surface.KANBAN) == (str(receipt.get("thread_id")) == str(receipt["message_id"])))
        except (SetupError, self.discord.HTTPException, AttributeError, KeyError, TypeError, ValueError):
            return False

    async def _mount(self, guild, provision, journal, lang=EN_DEFAULT):
        entries, _ = _bindings(self.directory, provision)
        state_path = self.directory / PANEL_STATE
        # After a restart, reconcile recorded bindings with their real sources before
        # publishing anything: a missing or diverged panel is dropped and republished
        # below; an uncertain publication (None) is never retried.
        drifted = [surface for surface, slot in _PANEL_SLOTS.items()
                   if (receipt := entries.get(surface.value)) is not None
                   and not await self._binding_alive(guild, provision, journal, surface, slot, receipt)]
        if drifted:
            for surface in drifted:
                log.warning("DiscordHermesManager: recorded %s panel no longer matches Discord; republishing",
                            surface.value)
                del entries[surface.value]
            write(state_path, {"scope": provision, "panels": entries})
        for surface, slot in _PANEL_SLOTS.items():
            if surface.value in entries:
                if entries[surface.value] is None:
                    log.warning("DiscordHermesManager: unresolved %s panel publication; will not retry", surface.value)
                continue
            try:
                channel = await guild.fetch_channel(int(provision[f"{slot}_id"]))
                if not self._managed_channel(channel, guild, provision, journal, slot):
                    continue
                perms = channel.permissions_for(guild.me)
                if not (perms.view_channel and perms.send_messages and perms.read_message_history
                        and (surface != Surface.KANBAN or perms.send_messages_in_threads)):
                    continue
                view = _layout(self.discord, _PANEL_LAYOUTS[surface](lang=lang))
                entries[surface.value] = None
                write(state_path, {"scope": provision, "panels": entries})
                thread = None
                try:
                    if surface != Surface.KANBAN:
                        nonce = journal["nonce"] + _NONCE_SUFFIX.get(surface, "")
                        posted = await channel.send(view=view, allowed_mentions=self.mentions, nonce=nonce)
                        destination = channel
                    else:
                        post = await channel.create_thread(name="Hermes Kanban", view=view,
                                                           allowed_mentions=self.mentions)
                        thread, posted = post.thread, post.message
                        if thread.parent_id != channel.id or thread.id != posted.id:
                            raise SetupError("Unexpected Kanban panel receipt")
                        destination = thread
                    verified = await destination.fetch_message(posted.id)
                    if (verified.id != posted.id or verified.channel.id != destination.id
                            or str(verified.author.id) != provision["bot_id"] or not verified.flags.components_v2):
                        raise SetupError("Unexpected panel publication identity")
                    entries[surface.value] = {"message_id": str(verified.id),
                                              "thread_id": str(thread.id) if thread else None}
                    write(state_path, {"scope": provision, "panels": entries})
                finally:
                    # The Bot-level on_interaction listener is the sole dispatcher.
                    view.stop()
            except (SetupError, self.discord.HTTPException):
                log.warning("DiscordHermesManager could not verify the %s panel", surface.value)

    def _prepare(self, interaction, landing_id=None, *, surface=None):
        install = _installation(self.directory)
        if install is None:
            return None
        provision, journal = install
        if (str(interaction.application_id) != provision["application_id"]
                or str(interaction.guild_id) != provision["guild_id"]):
            return None
        guild = self._guild(provision, journal)
        user, channel, msg = interaction.user, interaction.channel, interaction.message
        if (guild is None or not isinstance(user, self.discord.Member) or user.guild.id != guild.id
                or user.bot or user.pending or user.is_timed_out() or not interaction.permissions.view_channel
                or msg is None or str(msg.author.id) != provision["bot_id"] or not msg.flags.components_v2
                or channel is None or msg.channel.id != channel.id or interaction.channel_id != channel.id):
            return None
        roles = [str(item.id) for item in user.roles]
        if provision["admin_role_id"] not in roles:
            return None
        _, bindings = _bindings(self.directory, provision)
        binding = bindings.get(str(landing_id if landing_id is not None else msg.id))
        if binding is None or binding.scope.channel_id != str(channel.id):
            return None
        if landing_id is not None and surface is None:
            surface = Surface.CONFIG
        if surface is not None and binding.surface != surface:
            return None
        if binding.surface == Surface.KANBAN:
            if (not isinstance(channel, self.discord.Thread) or channel.guild.id != guild.id
                    or channel.type != self.discord.ChannelType.public_thread
                    or str(channel.parent_id) != provision["kanban_forum_id"]):
                return None
            parent = guild.get_channel(channel.parent_id)
            observed = Scope(str(guild.id), str(channel.parent_id), str(channel.id))
        else:
            parent = guild.get_channel(channel.id)
            observed = Scope(str(guild.id), str(channel.id))
        if not self._managed_channel(parent, guild, provision, journal, _PANEL_SLOTS[binding.surface]):
            return None
        raw = {"id": str(interaction.id), "type": interaction.type.value, "data": interaction.data,
               "guild_id": str(interaction.guild_id), "channel_id": str(interaction.channel_id),
               "message": {"id": str(msg.id)}, "member": {"user": {"id": str(user.id)}, "roles": roles}}
        router = PanelRouter(None, bindings, guild_id=provision["guild_id"], role_id=provision["admin_role_id"],
                             views=self.views)
        return router, raw, observed

    async def extension_write_access(self, interaction):
        # Read current membership and overwrites after acknowledging the editor click.
        install = _installation(self.directory)
        if install is None:
            return False
        provision, journal = install
        guild = self._guild(provision, journal)
        if guild is None or guild.me is None or guild.me.guild_permissions.administrator:
            return False
        try:
            member, channel = await asyncio.wait_for(asyncio.gather(
                guild.fetch_member(interaction.user.id), guild.fetch_channel(interaction.channel_id)), timeout=5)
        except (TimeoutError, self.discord.HTTPException):
            return False
        return (_installation(self.directory) == install
                and isinstance(member, self.discord.Member) and member.id == interaction.user.id
                and member.guild.id == guild.id and not member.bot and not member.pending and not member.is_timed_out()
                and provision["admin_role_id"] in {str(role.id) for role in member.roles}
                and self._managed_channel(channel, guild, provision, journal, "config_channel")
                and channel.permissions_for(member).view_channel)

    async def extra_write_gate(self, interaction) -> bool:
        """Optional transport-specific freshness check before a landing edit."""
        return True

    async def check_project_rollout(self, raw, interaction):
        """Data-vs-rollout status for a saved project. Never raises and never blocks
        the data-layer save: rollout is only claimed when the native provisioner's
        configured destination is verified against the provisioned private scope."""
        if not isinstance(raw, dict) or raw.get("enabled") is not True:
            return "Data only: no Discord forum rollout is enabled on this gateway."
        install = _installation(self.directory)
        if install is None:
            return "Data only: this profile has no provisioned panel scope."
        provision, journal = install
        guild = self._guild(provision, journal)
        if (guild is None or guild.me is None or guild.me.guild_permissions.administrator
                or raw.get("guild_id") != guild.id or raw.get("category_id") != int(provision["category_id"])):
            return "Data only: the enabled native forum provisioner is outside the approved Discord scope."
        try:
            category = await asyncio.wait_for(guild.fetch_channel(int(provision["category_id"])), timeout=5)
        except (TimeoutError, self.discord.HTTPException):
            return "Data only: the native forum destination could not be verified."
        if not self._managed_channel(category, guild, provision, journal, "category"):
            return "Data only: the native forum destination is not the approved private category."
        if _installation(self.directory) != install or str(interaction.guild_id) != provision["guild_id"]:
            return "Data only: the panel scope changed during this request."
        return "If activated, the native provisioner can pick up eligible projects. No Discord forum was confirmed."

    async def reply_to_deferred(self, interaction, reply):
        view = _layout(self.discord, reply["data"])
        try:
            return await interaction.edit_original_response(view=view, allowed_mentions=self.mentions)
        except self.discord.HTTPException:
            log.warning("DiscordHermesManager could not deliver a private panel result")
        finally:
            view.stop()

    async def _edit_config(self, interaction, lang=EN_DEFAULT):
        lang = normalize_locale(lang)
        selection = self.config_controls.check(interaction)
        if selection is None:
            return False
        token, editor, operation, option = selection
        if self._prepare(interaction, editor.landing_id) is None or not self.config_controls.claim(token):
            return False
        # ACK privately before any mutation. A timed-out to_thread write would
        # keep running after an error reply, so don't time out acknowledged writes.
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except (self.discord.HTTPException, self.discord.InteractionResponded):
            log.warning("DiscordHermesManager could not acknowledge a configuration edit")
            return True
        try:
            if self._prepare(interaction, editor.landing_id) is None or not await self.extra_write_gate(interaction):
                raise EditRefused(_DENIED)
            await asyncio.to_thread(self.model_settings.apply, editor.revision, operation, option)
            result = t(lang, "editor.saved")
        except EditRefused as exc:
            result = str(exc)
        except (Exception, SystemExit):
            result = t(lang, "editor.failed")
        await self.reply_to_deferred(interaction, notice(result))
        return True

    async def on_interaction(self, interaction):
        data = interaction.data
        custom = data.get("custom_id") if isinstance(data, dict) else None
        if (not isinstance(custom, str) or not custom.startswith(PREFIX) or interaction.response.is_done()
                or (interaction.type != self.discord.InteractionType.component
                    and not (interaction.type == self.discord.InteractionType.modal_submit
                             and custom.startswith(PROJECT_PREFIX)))):
            return
        # Landing panels and the adapter's thread listener share some custom IDs (e.g. Details).
        # Never acknowledge a project-thread click from the landing listener, even as a denial.
        controls = self.thread_controls
        if controls is not None and isinstance(channel := interaction.channel, self.discord.Thread):
            scope = controls.pilot.scope
            if interaction.guild_id == scope.guild_id and channel.parent_id == scope.forum_id:
                return
        # Private interactions answer in the Discord locale of the interaction.
        lang = normalize_locale(getattr(interaction, "locale", None))
        # Reserved interactions require a fresh server-side OP check; the payload's
        # role snapshot is re-verified against Discord before any dispatch.
        try:
            async with asyncio.timeout(1):
                admitted = await self.current_access(interaction)
        except (self.discord.HTTPException, OSError, SetupError, sqlite3.Error, TimeoutError):
            admitted = False
        reply = notice(t(lang, "notice.panel_unavailable" if not admitted else "notice.denied"))
        if admitted:
            try:
                if custom.startswith(PROJECT_PREFIX):
                    reply = await self.project_controls.handle(interaction, custom, lang=lang)
                elif custom.startswith(EXTENSION_PREFIX):
                    reply = await self.extension_controls.handle(interaction, custom, lang=lang)
                elif custom.startswith(EDITOR_PREFIX):
                    if await self._edit_config(interaction, lang):
                        return
                elif custom.startswith(TASK_PREFIX) and self.kanban_controls is not None:
                    # Task-post controls defer and answer privately themselves.
                    await self.kanban_controls.handle(interaction, custom)
                    return
                else:
                    prepared = self._prepare(interaction)
                    if prepared is not None:
                        router, raw, observed = prepared
                        if custom.startswith(f"{PREFIX}config:"):
                            if (custom == OPEN_CONFIG and router.bindings.get(str(interaction.message.id)).surface == Surface.CONFIG
                                    and data.get("component_type") == 2):
                                try:
                                    settings = await asyncio.wait_for(asyncio.to_thread(self.model_settings.read), timeout=1.5)
                                    reply = self.config_controls.open(interaction, settings, lang=lang)
                                except (Exception, SystemExit):
                                    reply = notice(t(lang, "notice.config_unreadable"))
                        else:
                            # Keep disk/SQLite reads off the gateway loop and leave time for the 3s ACK.
                            reply = await asyncio.wait_for(asyncio.to_thread(router.route, raw, observed, lang=lang),
                                                     timeout=1.5)
            except ProjectRefused as exc:
                reply = notice(str(exc))
            except (SetupError, OSError, TimeoutError, ImportError, sqlite3.Error):
                reply = notice(t(lang, "notice.unavailable"))
        if reply is not None and reply["type"] == 4:
            view = _layout(self.discord, reply["data"])
            try:
                await interaction.response.send_message(ephemeral=True, view=view, allowed_mentions=self.mentions)
            except (self.discord.HTTPException, self.discord.InteractionResponded):
                log.warning("DiscordHermesManager could not deliver a private panel reply")
            finally:
                view.stop()
