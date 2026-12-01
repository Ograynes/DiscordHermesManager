import asyncio
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, TYPE_CHECKING
import unittest
from unittest.mock import AsyncMock, patch

from dhm_install.discord import DiscordAPI, SetupError
from test_provision_http import Fixture, GUILD, OWNER, TOKEN

HAS_DISCORD = find_spec("discord") is not None
if TYPE_CHECKING or HAS_DISCORD:
    import discord
    from dhm_install.standalone import Deployment, Draft, Gateway


@unittest.skipUnless(HAS_DISCORD, "requires the standalone Discord SDK")
class StandaloneDeploymentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = self.fixture = Fixture()
        fixture.roles["402"] = {"id": "402", "managed": False, "permissions": "0", "name": "OP"}
        self.enterContext(fixture.server())
        root = Path(self.enterContext(TemporaryDirectory()))
        self.service = Deployment(DiscordAPI(TOKEN, connection=fixture.connection), root, GUILD)
        self.gateway = Gateway(self.service)
        self.addAsyncCleanup(self.gateway.close)

    def interaction(self, actor=OWNER, guild=GUILD, locale="fr") -> Any:
        return SimpleNamespace(user=SimpleNamespace(id=int(actor)), guild_id=int(guild), locale=locale,
                               response=AsyncMock(), edit_original_response=AsyncMock())

    async def test_real_sdk_view_consent_and_confirmation(self):
        start = self.interaction()
        with patch.object(self.gateway, "fetch_guild", new=AsyncMock(return_value=SimpleNamespace(owner_id=int(OWNER)))):
            command = self.gateway.tree.get_command("deploy", guild=self.gateway.target)
            assert isinstance(command, discord.app_commands.Command)
            await command.callback(start)
        start.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        initial = start.edit_original_response.call_args.kwargs
        view = initial["view"]
        self.assertIn("Salons gérés", initial["content"])
        self.assertFalse(await view.interaction_check(self.interaction(actor="700")))
        click = self.interaction()
        await view.confirm_listen.callback(click)
        self.assertFalse(view.listen_requested)
        await view.listen.callback(click)
        await view.confirm_listen.callback(click)
        self.assertTrue(view.listen_requested)
        with patch.object(discord.ui.Select, "values", new=["guild"]):
            await view.scope.callback(click)
        self.assertFalse(view.listen_requested)
        role = SimpleNamespace(id=402, managed=False, is_default=lambda: False)
        with patch.object(discord.ui.RoleSelect, "values", new=[role]):
            await view.role.callback(click)
        self.assertFalse(self.fixture.posts)
        await view.confirm.callback(click)
        self.assertEqual(len(self.fixture.posts), 4)
        saved = self.service.current()
        assert saved is not None
        self.assertTrue(saved["entire_guild"])
        self.assertFalse(saved["ordinary_messages_requested"])
        self.assertIn("politique enregistrée", click.edit_original_response.call_args.kwargs["content"])
        self.assertFalse(await view.interaction_check(self.interaction()))
        self.assertEqual(len(view.to_components()), 3)

    async def test_rejects_non_owner_and_role_drift_without_writes(self):
        with self.assertRaises(SetupError):
            await self.service.commit("700", Draft("402", False, False), None)
        del self.fixture.roles["402"]
        with self.assertRaises(SetupError):
            await self.service.commit(OWNER, Draft("402", False, False), None)
        self.assertEqual(self.fixture.posts, [])

    async def test_owner_can_revoke_despite_provisioning_drift_and_old_wizard_cannot_restore(self):
        active = await self.service.commit(OWNER, Draft("402", False, True), None)
        bot_id = active["scope"]["bot_id"]
        del self.fixture.roles["402"]
        start = self.interaction()
        with (patch.object(self.gateway, "fetch_guild", new=AsyncMock(return_value=SimpleNamespace(owner_id=int(OWNER)))),
              patch.object(Gateway, "user", SimpleNamespace(id=int(bot_id)))):
            await self.gateway.deploy(start)
        view = start.edit_original_response.call_args.kwargs["view"]
        button = next(item for item in view.children if getattr(item, "label", "") == "Arrêter la revue des messages")
        self.assertEqual(len(view.to_components()), 3)
        with self.assertRaises(SetupError):
            await self.service.revoke_listening("700", bot_id)
        click = self.interaction()
        await button.callback(click)
        self.assertIn("Revue des messages arrêtée", click.edit_original_response.call_args.kwargs["content"])
        after = Deployment(self.service.api, self.service.directory, GUILD).current()
        assert after is not None
        self.assertFalse(after["ordinary_messages_requested"])
        self.assertNotEqual(after["revision"], active["revision"])
        self.assertEqual(len(self.fixture.posts), 4)
        with self.assertRaisesRegex(SetupError, "policy changed"):
            await self.service.commit(OWNER, Draft("402", False, True), active)

    async def test_concurrent_stale_wizard_and_no_duplicate_resources(self):
        results = await asyncio.gather(
            self.service.commit(OWNER, Draft("402", True, True), None),
            self.service.commit(OWNER, Draft("402", False, False), None), return_exceptions=True)
        self.assertIsInstance(results[1], SetupError)
        saved = self.service.current()
        assert saved is not None
        self.assertEqual(results[0], saved)
        self.assertTrue(saved["ordinary_messages_requested"])
        self.assertEqual(len(self.fixture.posts), 4)
        self.assertEqual(await self.service.commit(OWNER, Draft("402", True, True), saved), saved)
        self.assertEqual(len(self.fixture.posts), 4)

    async def test_registration_does_not_replace_unrelated_commands(self):
        with patch.object(self.gateway.tree, "fetch_commands", new=AsyncMock(return_value=[SimpleNamespace(name="other")])):
            with patch.object(self.gateway.tree, "sync", new=AsyncMock()) as sync:
                with self.assertRaises(SetupError):
                    await self.gateway.setup_hook()
                sync.assert_not_awaited()

    async def test_registration_writes_guild_command_and_reads_it_back(self):
        option = SimpleNamespace(name="member-id", type=discord.AppCommandOptionType.string, required=False)
        remote = [SimpleNamespace(name="deploy", type=discord.AppCommandType.chat_input, options=[]),
                  SimpleNamespace(name="purge-reviews", type=discord.AppCommandType.chat_input, options=[option])]
        with patch.object(self.gateway.tree, "fetch_commands", new=AsyncMock(side_effect=[[], remote])) as fetch:
            with patch.object(self.gateway.tree, "sync", new=AsyncMock()) as sync:
                await self.gateway.setup_hook()
                sync.assert_awaited_once_with(guild=self.gateway.target)
                self.assertEqual(fetch.await_count, 2)
        command = self.gateway.tree.get_command("deploy", guild=self.gateway.target)
        assert isinstance(command, discord.app_commands.Command)
        translator = self.gateway.tree.translator
        assert translator is not None
        payload = await command.get_translated_payload(self.gateway.tree, translator)
        self.assertEqual(payload["description"], "Configure DiscordHermesManager")
        self.assertEqual(payload["description_localizations"]["fr"], "Configurer DiscordHermesManager")
        purge = self.gateway.tree.get_command("purge-reviews", guild=self.gateway.target)
        assert isinstance(purge, discord.app_commands.Command)
        payload = await purge.get_translated_payload(self.gateway.tree, translator)
        self.assertEqual(payload["name_localizations"]["fr"], "purger-demandes")
        self.assertEqual(payload["options"][0]["name_localizations"]["fr"], "id-membre")
        option.required = True
        with patch.object(self.gateway.tree, "fetch_commands", new=AsyncMock(side_effect=[[], remote])):
            with patch.object(self.gateway.tree, "sync", new=AsyncMock()):
                with self.assertRaises(SetupError):
                    await self.gateway.setup_hook()
