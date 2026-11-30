"""Hermes plugin entry point; importing it does not contact Discord."""

from .dhm_install.cli import configure_parser, run


def register(ctx):
    ctx.register_cli_command(
        name="discord-hermes-manager",
        help="Check and provision DiscordHermesManager server resources",
        setup_fn=configure_parser,
        handler_fn=run,
    )
