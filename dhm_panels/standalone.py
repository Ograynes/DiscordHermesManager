"""Panel runtime host for the single stand-alone Discord client."""
from __future__ import annotations

import asyncio
import sqlite3

import discord

from ..dhm_install.discord import SetupError
from .components import PREFIX
from .kanban_controls import KanbanControls
from .runtime import DiscordPanels, _installation


class StandalonePanels(DiscordPanels):
    def __init__(self, bot, service, home):
        super().__init__(bot, discord, home, service.directory)
        self.service = service
        self.task_api = service.api
        self.kanban_controls = KanbanControls(self, _installation)

    def _guild(self, provision, journal):
        # Do not silently substitute the bootstrap role for some other OP
        # role selected in /deploy. The owner must designate exactly the
        # role whose channel visibility was verified by provisioning.
        policy = self.service.current()
        if (not policy or not policy.get("revision") or policy.get("scope") != provision
                or policy.get("op_role_id") != provision["admin_role_id"]):
            return None
        return super()._guild(provision, journal)

    async def current_access(self, interaction):
        install = _installation(self.directory)
        if install is None:
            return False
        provision, journal = install
        if (str(interaction.guild_id) != provision["guild_id"]
                or str(interaction.application_id) != provision["application_id"]
                or self._guild(provision, journal) is None):
            return False
        channel = interaction.channel
        if isinstance(channel, discord.Thread) and str(channel.parent_id) == provision["kanban_forum_id"]:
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

    async def extension_write_access(self, interaction) -> bool:
        try:
            async with asyncio.timeout(5):
                return await self.current_access(interaction)
        except (discord.HTTPException, OSError, SetupError, sqlite3.Error, TimeoutError):
            return False

    async def extra_write_gate(self, interaction) -> bool:
        return await self.extension_write_access(interaction)

    async def on_interaction(self, interaction):
        data = interaction.data
        custom = data.get("custom_id") if isinstance(data, dict) else None
        if not isinstance(custom, str) or not custom.startswith(PREFIX) or interaction.response.is_done():
            return
        try:
            async with asyncio.timeout(1):
                admitted = await self.current_access(interaction)
        except (discord.HTTPException, OSError, SetupError, sqlite3.Error, TimeoutError):
            admitted = False
        if admitted:
            await super().on_interaction(interaction)
        else:
            text = ("Panneau indisponible ou rôle OP non vérifié." if interaction.locale == discord.Locale.french
                    else "Panel unavailable or the OP role could not be verified.")
            try:
                await interaction.response.send_message(text, ephemeral=True, allowed_mentions=self.mentions)
            except (discord.HTTPException, discord.InteractionResponded):
                pass


def build(bot, service, home):
    from hermes_cli import kanban_db  # Fail startup without a native Hermes runtime.
    if not callable(getattr(kanban_db, "get_task", None)):
        raise ImportError("Native Hermes Kanban is unavailable")
    return StandalonePanels(bot, service, home)
