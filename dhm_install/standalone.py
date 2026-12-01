"""Dedicated Discord gateway for the DHM deployment command."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

import discord
from discord import app_commands

from .discord import DiscordAPI, SetupError, snowflake
from .exec_engine import ExecutionEngine, load as load_exec_engine
from .native_reply import ReplyEngine, load as load_reply_engine, require_private_home
from .panel_host import load_panels
from .provision import setup
from .review_gateway import ReviewGateway
from .state import read, write

POLICY = "gateway-policy.json"

TEXT = {
    "denied": ("Only the current server owner can use this control.", "Seul le propriétaire actuel du serveur peut utiliser ce contrôle."),
    "scope": ("Conversation scope", "Périmètre des conversations"),
    "managed": ("Managed channels", "Salons gérés"),
    "guild": ("Entire server", "Serveur complet"),
    "role": ("Select the trusted OP role", "Choisir le rôle OP de confiance"),
    "listen": ("Request ordinary-message access", "Demander l’écoute des messages ordinaires"),
    "consent": ("Confirm ordinary-message access", "Confirmer l’écoute des messages ordinaires"),
    "deploy": ("Confirm deployment", "Confirmer le déploiement"),
    "cancel": ("Cancel", "Annuler"),
    "cancelled": ("Deployment cancelled.", "Déploiement annulé."),
    "role_needed": ("Select a manually managed role other than @everyone.", "Choisis un rôle géré manuellement, autre que @everyone."),
    "draft": ("Scope: **{scope}**\nOP role: {role}\nOrdinary-message access requested: **{listen}**\nOP is a trusted role. No roles are assigned by this command.", "Périmètre : **{scope}**\nRôle OP : {role}\nÉcoute des messages ordinaires demandée : **{listen}**\nOP est un rôle de confiance. Cette commande n’attribue aucun rôle."),
    "disabled": ("Deployment creates the private Discord layout and saves these choices. Message dispatch is not connected in this build.", "Le déploiement crée les ressources privées et enregistre ces choix. L’envoi des messages à Hermes n’est pas branché dans cette version."),
    "saved": ("Discord resources verified and policy saved. Hermes dispatch remains disabled.", "Ressources Discord vérifiées et politique enregistrée. L’envoi à Hermes reste désactivé."),
    "local_reply": ("On approval, Reply only sends the exact text to the local model and replies in the source channel. Tool execution is disabled.", "Après accord, Réponse seule envoie le texte exact au modèle local et répond dans le salon source. L’exécution avec outils est désactivée."),
    "saved_reply": ("Discord resources verified and policy saved. Only approved local text replies are enabled.", "Ressources Discord vérifiées et politique enregistrée. Seules les réponses locales approuvées sont activées."),
    "failed": ("Deployment failed or the policy changed. Run `/deploy` again to review. Do not delete the provisioning journal.", "Le déploiement a échoué ou la politique a changé. Relance `/deploy` pour vérifier. Ne supprime pas le journal de provisionnement."),
    "revoke": ("Stop ordinary-message review", "Arrêter la revue des messages"),
    "revoked": ("Ordinary-message review stopped. Existing approvals are no longer valid.", "Revue des messages arrêtée. Les accords existants ne sont plus valides."),
    "yes": ("yes", "oui"),
    "no": ("no", "non"),
}


def text(locale, key: str, **values) -> str:
    return TEXT[key][str(locale) == "fr"].format(**values)


@dataclass(frozen=True)
class Draft:
    role_id: str
    entire_guild: bool
    ordinary_messages_requested: bool

    def __post_init__(self):
        snowflake(self.role_id)
        if type(self.entire_guild) is not bool or type(self.ordinary_messages_requested) is not bool:
            raise ValueError("Invalid deployment policy")


class Deployment:
    def __init__(self, api, directory: Path, guild_id: str):
        self.api = api
        self.directory = directory
        self.guild_id = snowflake(guild_id)
        self.policy_lock = asyncio.Lock()

    def current(self):
        return read(self.directory / POLICY)

    async def commit(self, actor_id: str, draft: Draft, snapshot):
        async with self.policy_lock:
            return await asyncio.to_thread(self._apply, actor_id, draft, snapshot)

    def _apply(self, actor_id: str, draft: Draft, snapshot):
        if snapshot != self.current():
            raise SetupError("Deployment policy changed")
        scope = setup(self.api, self.directory, self.guild_id, expected_owner=snowflake(actor_id), required_role=draft.role_id)
        policy = {"schema_version": 1, "scope": scope, "op_role_id": draft.role_id,
                  "entire_guild": draft.entire_guild, "ordinary_messages_requested": draft.ordinary_messages_requested}
        current = self.current() or {}
        revision = current.get("revision")
        if revision and {key: value for key, value in current.items() if key != "revision"} == policy:
            policy["revision"] = revision
        else:
            policy["revision"] = uuid4().hex
            write(self.directory / POLICY, policy)
        if self.current() != policy:
            raise SetupError("Deployment readback failed")
        return policy

    async def revoke_listening(self, actor_id: str, bot_id: str):
        async with self.policy_lock:
            return await asyncio.to_thread(self._revoke_listening, actor_id, bot_id)

    def _revoke_listening(self, actor_id, bot_id):
        guild = self.api.request("GET", f"/guilds/{self.guild_id}")
        if (guild.get("id"), guild.get("owner_id")) != (self.guild_id, actor_id):
            raise SetupError("Only the current server owner can revoke listening")
        policy = self.current()
        if policy is None or policy.get("ordinary_messages_requested") is not True:
            return
        scope = policy.get("scope") or {}
        if (scope.get("guild_id"), scope.get("bot_id")) != (self.guild_id, bot_id):
            raise SetupError("Listening policy belongs to another bot or server")
        revoked = {**policy, "ordinary_messages_requested": False, "revision": uuid4().hex}
        write(self.directory / POLICY, revoked)
        if self.current() != revoked:
            raise SetupError("Listening revocation readback failed")


class DeployView(discord.ui.View):
    def __init__(self, service: Deployment, owner_id: int, locale, snapshot, *, bot_id: int | None = None,
                 local_reply: bool = False):
        super().__init__(timeout=300)
        self.service, self.owner_id, self.locale, self.snapshot = service, owner_id, locale, snapshot
        self.local_reply = local_reply
        self.role_id = None
        self.entire_guild = False
        self.listen_requested = False
        self.finished = False
        self.scope = discord.ui.Select(placeholder=self.t("scope"), options=[
            discord.SelectOption(label=self.t("managed"), value="managed", default=True),
            discord.SelectOption(label=self.t("guild"), value="guild"),
        ])
        self.role = discord.ui.RoleSelect(placeholder=self.t("role"))
        self.scope.callback = self.select_scope
        self.role.callback = self.select_role
        self.add_item(self.scope)
        self.add_item(self.role)
        self.listen = self.button("listen", self.request_listen)
        self.confirm_listen = self.button("consent", self.accept_listen, style=discord.ButtonStyle.danger)
        self.confirm_listen.disabled = True
        self.confirm = self.button("deploy", self.apply, style=discord.ButtonStyle.success)
        self.confirm.disabled = True
        self.button("cancel", self.cancel)
        self.bot_id = bot_id
        if bot_id is not None and snapshot and snapshot.get("ordinary_messages_requested") is True:
            self.button("revoke", self.revoke, style=discord.ButtonStyle.danger)

    def t(self, key, **values):
        return text(self.locale, key, **values)

    def button(self, key, callback, *, style=discord.ButtonStyle.secondary):
        item = discord.ui.Button(label=self.t(key), style=style)
        item.callback = callback
        self.add_item(item)
        return item

    async def interaction_check(self, interaction):
        if (not self.finished and interaction.guild_id == int(self.service.guild_id)
                and interaction.user.id == self.owner_id):
            return True
        await interaction.response.send_message(self.t("denied"), ephemeral=True)
        return False

    def summary(self):
        role = f"<@&{self.role_id}>" if self.role_id else self.t("role_needed")
        return self.t("draft", scope=self.t("guild" if self.entire_guild else "managed"),
                      role=role, listen=self.t("yes" if self.listen_requested else "no")) + "\n\n" + self.t(
                          "local_reply" if self.local_reply else "disabled")

    async def refresh(self, interaction):
        await interaction.response.edit_message(content=self.summary(), view=self, allowed_mentions=discord.AllowedMentions.none())

    async def select_scope(self, interaction):
        self.entire_guild = self.scope.values[0] == "guild"
        for option in self.scope.options:
            option.default = option.value == self.scope.values[0]
        self.listen_requested = False
        self.confirm_listen.disabled = True
        self.listen.disabled = False
        await self.refresh(interaction)

    async def select_role(self, interaction):
        role = self.role.values[0]
        self.role_id = str(role.id) if not role.is_default() and not role.managed else None
        self.confirm.disabled = self.role_id is None
        await self.refresh(interaction)

    async def request_listen(self, interaction):
        self.confirm_listen.disabled = False
        await self.refresh(interaction)

    async def accept_listen(self, interaction):
        if not self.confirm_listen.disabled:
            self.listen_requested = True
            self.confirm_listen.disabled = True
            self.listen.disabled = True
        await self.refresh(interaction)

    async def apply(self, interaction):
        if self.finished or self.role_id is None:
            await interaction.response.send_message(self.t("denied"), ephemeral=True)
            return
        self.finished = True
        self.stop()
        draft = Draft(self.role_id, self.entire_guild, self.listen_requested)
        await interaction.response.defer()
        try:
            await self.service.commit(str(interaction.user.id), draft, self.snapshot)
        except (SetupError, OSError, sqlite3.Error):
            message = self.t("failed")
        else:
            message = self.t("saved_reply" if self.local_reply and self.listen_requested else "saved")
        await interaction.edit_original_response(content=message, view=None)

    async def cancel(self, interaction):
        self.finished = True
        self.stop()
        await interaction.response.edit_message(content=self.t("cancelled"), view=None)

    async def revoke(self, interaction):
        if self.finished or self.bot_id is None:
            await interaction.response.send_message(self.t("denied"), ephemeral=True)
            return
        self.finished = True
        self.stop()
        await interaction.response.defer()
        try:
            await self.service.revoke_listening(str(interaction.user.id), str(self.bot_id))
        except (SetupError, OSError):
            result = "failed"
        else:
            result = "revoked"
        await interaction.edit_original_response(content=self.t(result), view=None)


class Gateway(discord.Client):
    def __init__(self, service: Deployment, *, review_channel_id: str | None = None,
                 reply_engine: ReplyEngine | None = None, exec_engine: ExecutionEngine | None = None,
                 panels_home: Path | None = None):
        intents = discord.Intents.none()
        intents.guilds = review_channel_id is not None or panels_home is not None
        if review_channel_id is not None:
            intents.guild_messages = intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.service = service
        self.review = (ReviewGateway(self, service, review_channel_id, reply_engine=reply_engine,
                                      exec_engine=exec_engine) if review_channel_id else None)
        self.panels = load_panels(self, service, panels_home) if panels_home is not None else None
        self._panel_poll: asyncio.Task | None = None
        self.target = discord.Object(id=int(service.guild_id))
        self.tree = app_commands.CommandTree(self)

        async def deploy(interaction: discord.Interaction):
            await self.deploy(interaction)

        self.tree.add_command(app_commands.Command(name="deploy", description=app_commands.locale_str(
            "Configure DiscordHermesManager"), callback=deploy), guild=self.target)

        @app_commands.rename(member_id=app_commands.locale_str("member-id"))
        @app_commands.describe(member_id=app_commands.locale_str("Discord user ID, or omit to revoke requests for the entire server"))
        async def purge_reviews(interaction: discord.Interaction, member_id: str | None = None):
            if self.review is None:
                message = ("La file d’approbation n’est pas active." if interaction.locale == discord.Locale.french
                           else "The review queue is not active.")
                await interaction.response.send_message(message, ephemeral=True)
                return
            await self.review.open_purge(interaction, member_id)

        self.tree.add_command(app_commands.Command(name=app_commands.locale_str("purge-reviews"),
            description=app_commands.locale_str("Revoke outstanding review requests"), callback=purge_reviews),
            guild=self.target)

    async def setup_hook(self):
        await self.tree.set_translator(DeployTranslations())
        # Do not bulk overwrite unrelated commands if the application is reused.
        existing = await self.tree.fetch_commands(guild=self.target)
        expected = {command.name for command in self.tree.get_commands(guild=self.target)}
        if any(command.name not in expected or command.type != discord.AppCommandType.chat_input for command in existing):
            raise SetupError("Use a dedicated bot application; unrelated guild commands exist.")
        await self.tree.sync(guild=self.target)
        commands = await self.tree.fetch_commands(guild=self.target)
        verified = {command.name: command for command in commands}
        if (len(commands) != len(expected) or verified.keys() != expected
                or any(command.type != discord.AppCommandType.chat_input for command in commands)
                or verified["deploy"].options
                or [(option.name, option.type, getattr(option, "required", None))
                    for option in verified["purge-reviews"].options]
                != [("member-id", discord.AppCommandOptionType.string, False)]):
            raise SetupError("Discord command readback failed")

    async def deploy(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        msg = "denied"
        if interaction.guild_id == self.target.id:
            try:
                guild = await self.fetch_guild(self.target.id)
                if guild.owner_id == interaction.user.id:
                    snapshot = await asyncio.to_thread(self.service.current)
                    view = DeployView(self.service, interaction.user.id, interaction.locale, snapshot,
                                      bot_id=self.user.id if self.user else None,
                                      local_reply=self.review is not None and self.review.reply_engine is not None)
                    await interaction.edit_original_response(content=view.summary(), view=view)
                    return
            except (discord.HTTPException, SetupError, OSError):
                msg = "failed"
        await interaction.edit_original_response(content=text(interaction.locale, msg))

    async def on_message(self, message: discord.Message):
        if self.review:
            await self.review.offer(message)

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        if self.review and (payload.data.get("edited_timestamp") is not None or "content" in payload.data):
            await self.review.invalidate(payload.guild_id, payload.channel_id, (payload.message_id,))

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if self.review:
            await self.review.invalidate(payload.guild_id, payload.channel_id, (payload.message_id,))

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        if self.review:
            await self.review.invalidate(payload.guild_id, payload.channel_id, payload.message_ids)

    async def on_interaction(self, interaction: discord.Interaction):
        if self.review:
            await self.review.decide(interaction)
        if self.panels:
            await self.panels.on_interaction(interaction)

    async def on_ready(self):
        if self.panels:
            await self.panels.mount()
            await self.panels.sync_on_ready()
            if self._panel_poll is None or self._panel_poll.done():
                self._panel_poll = asyncio.create_task(self.panels.poll_kanban(), name="dhm-standalone-kanban")

    async def on_resumed(self):
        if self.panels:
            await self.panels.sync_on_ready()

    async def on_disconnect(self):
        if self.panels:
            await self.panels.sync_offline()

    async def close(self):
        await self.on_disconnect()
        if self._panel_poll is not None:
            self._panel_poll.cancel()
            await asyncio.gather(self._panel_poll, return_exceptions=True)
            self._panel_poll = None
        await super().close()


class DeployTranslations(app_commands.Translator):
    async def translate(self, string, locale, context):
        if locale == discord.Locale.french:
            return {
                "Configure DiscordHermesManager": "Configurer DiscordHermesManager",
                "purge-reviews": "purger-demandes",
                "Revoke outstanding review requests": "Révoquer les demandes en attente",
                "member-id": "id-membre",
                "Discord user ID, or omit to revoke requests for the entire server": "Identifiant Discord ; laisser vide pour révoquer les demandes du serveur",
            }.get(string.message)
        return None


def main():
    parser = argparse.ArgumentParser(description="Run the standalone DiscordHermesManager deployment bot")
    parser.add_argument("--guild-id", required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--review-channel-id", help="Opt in to the private review queue")
    parser.add_argument("--reply-profile", type=Path, help="Opt in to native local text replies; path must equal HERMES_HOME")
    parser.add_argument("--exec-profile", type=Path,
                        help="Opt in to isolated tool execution on the pinned engine; path must equal HERMES_HOME")
    parser.add_argument("--exec-workspace", type=Path,
                        help="Dedicated private workspace for the execution worker; required with --exec-profile")
    parser.add_argument("--panels-profile", type=Path, help="Opt in to native panels on this bot; path must equal HERMES_HOME")
    args = parser.parse_args()
    if args.reply_profile is not None and args.review_channel_id is None:
        parser.error("--reply-profile requires --review-channel-id")
    if (args.exec_profile is None) != (args.exec_workspace is None):
        parser.error("--exec-profile and --exec-workspace are required together")
    if args.exec_profile is not None and args.review_channel_id is None:
        parser.error("--exec-profile requires --review-channel-id")
    token = os.environ.get("DHM_DISCORD_BOT_TOKEN", "")
    try:
        api = DiscordAPI(token)
        service = Deployment(api, args.state_dir, args.guild_id)
        args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.state_dir.is_symlink() or (os.name == "posix" and
                (args.state_dir.stat().st_uid != os.getuid() or args.state_dir.stat().st_mode & 0o077)):
            raise SetupError("Use a private state directory owned by the service account")
        engine = load_reply_engine(args.reply_profile) if args.reply_profile is not None else None
        exec_engine = None
        if args.exec_profile is not None:
            args.exec_workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
            workspace = args.exec_workspace.resolve()
            state_dir = args.state_dir.resolve()
            if workspace == state_dir or workspace in state_dir.parents or state_dir in workspace.parents:
                raise SetupError("The execution workspace must be separate from the state directory")
            exec_engine = load_exec_engine(args.exec_profile, workspace)
        if args.panels_profile is not None:
            require_private_home(args.panels_profile)
        Gateway(service, review_channel_id=args.review_channel_id, reply_engine=engine, exec_engine=exec_engine,
                panels_home=args.panels_profile).run(token)
    except (SetupError, OSError, discord.DiscordException):
        parser.exit(1, "Discord gateway startup failed. Check bot credentials, guild and state directory.\n")


if __name__ == "__main__":
    main()
