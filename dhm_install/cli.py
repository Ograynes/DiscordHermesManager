"""Operator-only Hermes CLI; no credential arguments, logging or automatic login."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

from .discord import DiscordAPI, SetupError, snowflake
from .provision import setup

PLUGIN_NAME = "discord-hermes-manager"
TOKEN_ENV = "DHM_DISCORD_BOT_TOKEN"


def _guild_id(value: str) -> str:
    try:
        return snowflake(value)
    except SetupError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def configure_parser(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="dhm_action", required=True)
    for verb, help_text in (
        ("check", "Validate bot, ownership, guild, permissions and existing resources without writing to Discord"),
        ("provision", "Create missing bootstrap resources and verify them; never edit or delete existing objects"),
    ):
        command = commands.add_parser(verb, help=help_text)
        command.add_argument("--guild-id", required=True, type=_guild_id, help="Exact Discord server ID")


def run(args: argparse.Namespace) -> None:
    try:
        if sys.version_info < (3, 11):
            raise SetupError("DiscordHermesManager requires Python 3.11 or newer.")
        api = DiscordAPI(os.environ.get(TOKEN_ENV, ""))
        from plugins.plugin_storage import plugin_data_dir

        result = setup(api, plugin_data_dir(PLUGIN_NAME), args.guild_id, check=args.dhm_action == "check")
    except SetupError as exc:
        print(f"DiscordHermesManager: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except (ImportError, OSError, sqlite3.Error):
        print("DiscordHermesManager: cannot access the profile's plugin storage; check Hermes compatibility and local permissions.",
              file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print("DiscordHermesManager: interrupted; rerun with the same profile, bot and guild to reconcile.", file=sys.stderr)
        raise SystemExit(130) from None
    print(json.dumps(result, indent=2, sort_keys=True))
    if args.dhm_action == "provision":
        print("Assign the returned admin_role_id manually only to authorized humans. No Discord roles were assigned.",
              file=sys.stderr)
