"""Exercise Plugins & Skills through native adapter events, with no outbound network."""

import asyncio
from hashlib import sha256
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import test_runtime_native as fixture


PLUGINS = "dhm:v1:extensions:plugins"
SKILLS = "dhm:v1:extensions:skills"


class NativeExtensionControlsTests(fixture.RuntimeFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for method in ("connect", "connect_ex"):
            blocked = self.enterContext(patch(f"socket.socket.{method}", side_effect=AssertionError("outbound socket")))
            self.addCleanup(blocked.assert_not_called)
        self.config_path = self.home / "config.yaml"
        self.config_path.write_text(
            '# keep comment\nmodel: {api_key: "${FIXTURE_SECRET}"}\n'
            'plugins: {enabled: [aaa-fixture-plugin]}\nskills:\n  disabled: [globally-blocked]\n'
            '  platform_disabled: {discord: [other], telegram: [aaa-reviewed]}\n')
        self.home.joinpath(".env").write_text("FIXTURE_SECRET=fake-secret-value\n")
        plugin = self.home / "plugins" / "aaa-fixture-plugin"
        plugin.mkdir(parents=True)
        plugin.joinpath("plugin.yaml").write_text(
            'name: aaa-fixture-plugin\nversion: 1.0.0\ndescription: https://private.invalid/secret-plugin-path\n')
        plugin.joinpath("__init__.py").write_text("raise AssertionError('inventory must not load plugin code')\n")
        self.skill = self.make_skill("aaa-reviewed")
        self.unapproved = self.make_skill("bbb-unapproved")
        self.blocked = self.make_skill("globally-blocked")
        self.essential = self.make_skill("hermes-agent")
        self.make_skill("unsafe-metadata", name="/private/secret-skill-file")
        self.policy_path = self.directory / "discord-skill-toggles.json"
        self.client = await self.connect()
        await self.wait_for_initial_mount()
        self.guild.fetch_member = AsyncMock(return_value=self.build_event(SKILLS, self.extensions_message).user)

    def make_skill(self, directory, name=None):
        path = self.home / "skills" / directory / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name or directory}\ndescription: /private/secret-skill-path\n---\n\n# Skill\n")
        return path

    def approve(self, *files, **overrides):
        fixture.dump(self.policy_path, {"guild_id": str(fixture.GUILD), "channel_id": str(fixture.CONFIG),
                    "skills": {path.parent.name: sha256(path.read_bytes()).hexdigest() for path in files}, **overrides})

    async def open(self, iid, **overrides):
        payload = await self.click(self.client, SKILLS, self.extensions_message, id=iid, full=True, **overrides)
        assert isinstance(payload, dict)
        rows = payload["components"][0]["components"]
        message = self.message(iid + 1000, self.config)
        message.flags = fixture.discord.MessageFlags(components_v2=True, ephemeral=True)
        message.interaction_metadata = NS(id=iid)
        return rows[0]["content"], rows[1]["components"][0] if len(rows) == 2 else None, message

    async def select(self, menu, msg, *values, **overrides):
        assert menu is not None
        data = {"custom_id": menu["custom_id"], "component_type": 3, "values": list(values)}
        result = await self.click(self.client, menu["custom_id"], msg, data=data, **overrides)
        assert isinstance(result, str)
        return result

    async def test_native_inventory_is_private_redacted_and_read_only_without_opt_in(self):
        original = self.config_path.read_bytes()
        plugin_module = self.home / "plugins" / "aaa-fixture-plugin" / "__init__.py"
        payload = await self.click(self.client, PLUGINS, self.extensions_message, full=True)
        assert isinstance(payload, dict)
        rows = payload["components"][0]["components"]
        self.assertEqual(len(rows), 1)
        self.assertIn("`aaa-fixture-plugin` — selected", rows[0]["content"])
        self.assertIn("Read-only", rows[0]["content"])
        self.assertFalse(plugin_module.with_name("__pycache__").exists())
        text, menu, _ = await self.open(810)
        self.assertIn("`aaa-reviewed` — available", text)
        self.assertIn("`globally-blocked` — disabled", text)
        self.assertIsNone(menu)
        for secret in ("private", "secret", str(self.home), "FIXTURE_SECRET"):
            self.assertNotIn(secret, json.dumps(payload) + text)
        for message, extra in ((self.config_message, {}), (self.extensions_message, {"guild_id": 404}),
                               (self.extensions_message, {"has_role": False}),
                               (self.message(999, self.config), {}),
                               (self.extensions_message, {"application_id": 404})):
            text = await self.click(self.client, PLUGINS, message, **extra)
            assert isinstance(text, str)
            self.assertIn("unavailable", text)
            self.assertNotIn("aaa-fixture-plugin", text)
        self.assertEqual(self.config_path.read_bytes(), original)

    async def test_allowlisted_skill_roundtrip_changes_discord_only(self):
        from agent.skill_utils import get_disabled_skill_names
        from hermes_cli.config import read_user_config_raw

        self.approve(self.skill, self.blocked, self.essential)
        before = read_user_config_raw(self.config_path)
        _, menu, msg = await self.open(811)
        assert menu is not None
        self.assertEqual([(o["label"], o["value"]) for o in menu["options"]], [("Disable aaa-reviewed", "0")])
        self.assertIn("Saved and verified", await self.select(menu, msg, "0"))
        # The server-side OP gate re-fetches the member on the interaction, and the
        # write gate re-fetches it again before mutating.
        self.guild.fetch_member.assert_awaited_with(100)
        self.assertGreaterEqual(self.guild.fetch_member.await_count, 2)
        after = read_user_config_raw(self.config_path)
        before["skills"]["platform_disabled"]["discord"].append("aaa-reviewed")
        self.assertEqual(after, before)
        self.assertIn("aaa-reviewed", get_disabled_skill_names("discord"))
        self.assertIn("aaa-reviewed", get_disabled_skill_names("telegram"))
        self.assertIn("${FIXTURE_SECRET}", self.config_path.read_text())
        self.assertIn("# keep comment", self.config_path.read_text())
        self.assertIn("unavailable", await self.select(menu, msg, "0"))
        text, menu, msg = await self.open(812)
        assert menu is not None
        self.assertIn("`aaa-reviewed` — disabled", text)
        self.assertEqual(menu["options"][0]["label"], "Enable aaa-reviewed")
        self.assertIn("Saved and verified", await self.select(menu, msg, "0"))
        self.assertNotIn("aaa-reviewed", get_disabled_skill_names("discord"))
        self.assertIn("aaa-reviewed", get_disabled_skill_names("telegram"))

    async def test_forged_or_revoked_editor_cannot_write(self):
        self.approve(self.skill)
        _, menu, msg = await self.open(813)
        original = self.config_path.read_bytes()
        for values in ((), ("https://example.invalid/install",), ("bbb-unapproved",), ("1",), ("0", "0"), (0,)):
            self.assertIn("unavailable", await self.select(menu, msg, *values))
        for overrides in ({"user_id": 101}, {"has_role": False}, {"guild_id": 404}, {"channel_id": 404}):
            self.assertIn("unavailable", await self.select(menu, msg, "0", **overrides))
        self.assertIn("unavailable", await self.select(menu, self.extensions_message, "0"))
        msg.interaction_metadata.id = 999
        self.assertIn("unavailable", await self.select(menu, msg, "0"))
        msg.interaction_metadata.id = 813
        self.guild.fetch_member.return_value = self.build_event(SKILLS, self.extensions_message, has_role=False).user
        self.assertIn("unavailable", await self.select(menu, msg, "0"))
        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertIn("unavailable", await self.select(menu, msg, "0"))

    async def test_stale_policy_contents_and_config_refuse_and_competing_clicks_serialize(self):
        self.approve(self.skill, self.unapproved)
        _, menu, msg = await self.open(815)
        self.skill.write_text(self.skill.read_text() + "\nlocal edit\n")
        original = self.config_path.read_bytes()
        self.assertIn("changed", await self.select(menu, msg, "0"))
        self.assertEqual(self.config_path.read_bytes(), original)
        self.approve(self.skill)
        _, menu, msg = await self.open(816)
        self.policy_path.unlink()
        self.assertIn("changed", await self.select(menu, msg, "0"))
        self.approve(self.skill, self.unapproved)
        _, menu, msg = await self.open(817)
        changed = original + b"agent: {max_turns: 23}\n"
        self.config_path.write_bytes(changed)
        self.assertIn("changed", await self.select(menu, msg, "0"))
        self.assertEqual(self.config_path.read_bytes(), changed)
        _, first, first_msg = await self.open(818)
        _, second, second_msg = await self.open(819)
        results = await asyncio.gather(self.select(first, first_msg, "0"), self.select(second, second_msg, "1"))
        self.assertEqual(sum("Saved and verified" in result for result in results), 1)
        self.assertIn("max_turns: 23", self.config_path.read_text())

    async def test_fresh_channel_drift_and_symlinked_skill_cannot_write(self):
        self.approve(self.skill)
        _, menu, msg = await self.open(820)
        drifted = NS(**vars(self.config))
        drifted.overwrites = {}
        self.guild.fetch_channel.side_effect = lambda _cid: drifted
        before = self.config_path.read_bytes()
        self.assertIn("unavailable", await self.select(menu, msg, "0"))
        self.assertEqual(self.config_path.read_bytes(), before)
        external = self.root / "other.md"
        self.skill.rename(external)
        self.skill.symlink_to(external)
        self.assertIsNone((await self.open(826))[1])

    async def test_invalid_policy_managed_config_and_unverified_write_fail_closed(self):
        self.approve(self.skill, channel_id="404")
        self.assertIsNone((await self.open(821))[1])
        self.policy_path.write_text("[malformed-secret\n")
        text, menu, _ = await self.open(822)
        self.assertIsNone(menu)
        self.assertNotIn("malformed-secret", text)
        self.approve(self.skill)
        with patch("hermes_cli.managed_scope.load_managed_config", return_value={"skills.platform_disabled.discord": []}):
            self.assertIsNone((await self.open(823))[1])
        _, menu, msg = await self.open(824)
        before = self.config_path.read_bytes()
        with patch("hermes_cli.config.atomic_config_replace", return_value=None):
            self.assertIn("could not be verified", await self.select(menu, msg, "0"))
        self.assertEqual(self.config_path.read_bytes(), before)
        self.config_path.write_bytes(b"{malformed-config-secret: [\n")
        text, menu, _ = await self.open(825)
        self.assertIn("could not be read", text)
        self.assertNotIn("malformed-config-secret", text)
        self.assertIsNone(menu)
