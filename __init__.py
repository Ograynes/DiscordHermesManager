"""Hermes plugin entry point; importing it does not contact Discord."""

from .dhm_install.cli import configure_parser, run
from .dhm_panels.runtime import wire_discord


def register(ctx):
    ctx.register_cli_command(
        name="discord-hermes-manager",
        help="Check and provision DiscordHermesManager server resources",
        setup_fn=configure_parser,
        handler_fn=run,
    )
    def connect_discord(bot, adapter):
        wire_discord(bot, adapter, spawn_task=ctx.spawn_task)

    ctx.register_platform_handler("discord", connect_discord)
