"""Panel runtime host for the single stand-alone Discord client."""
from __future__ import annotations

import asyncio
import sqlite3

import discord

from ..dhm_install.discord import SetupError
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

    # The base class enforces the fresh server-side OP check in on_interaction;
    # this host only adds the deployment-policy binding of the OP role above.

    async def extension_write_access(self, interaction) -> bool:
        try:
            async with asyncio.timeout(5):
                return await self.current_access(interaction)
        except (discord.HTTPException, OSError, SetupError, sqlite3.Error, TimeoutError):
            return False

    async def extra_write_gate(self, interaction) -> bool:
        return await self.extension_write_access(interaction)


def build(bot, service, home):
    from hermes_cli import kanban_db  # Fail startup without a native Hermes runtime.
    if not callable(getattr(kanban_db, "get_task", None)):
        raise ImportError("Native Hermes Kanban is unavailable")
    return StandalonePanels(bot, service, home)
