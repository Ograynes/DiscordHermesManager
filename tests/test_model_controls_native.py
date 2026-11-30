"""Exercise model edits through native adapter events and isolated Hermes config."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import patch

import test_runtime_native as fixture


class NativeModelControlsTests(fixture.RuntimeFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        connect = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("unexpected outbound connection")))
        self.addCleanup(connect.assert_not_called)
        self.path = self.home / "config.yaml"
        self.client = await self.connect()
        await self.wait_for_initial_mount()

    async def open_editor(self, interaction_id):
        payload = await self.click(self.client, "dhm:v1:config:0", self.config_message, id=interaction_id, full=True)
        assert isinstance(payload, dict)
        rows = payload["components"][0]["components"]
        menus = {row["components"][0]["custom_id"].split(":")[3]: row["components"][0] for row in rows[1:]}
        for menu in menus.values():
            self.assertEqual(menu["type"], 3)
            self.assertLessEqual(len(menu["options"]), 25)
        msg = self.message(interaction_id + 1000, self.config)
        msg.flags = fixture.discord.MessageFlags(components_v2=True, ephemeral=True)
        msg.interaction_metadata = NS(id=interaction_id)
        return rows[0]["content"], menus, msg

    async def select(self, control, msg, value, **overrides):
        result = await self.click(self.client, control["custom_id"], msg, data={"custom_id": control["custom_id"],
                                  "component_type": 3, "values": [value]}, **overrides)
        assert isinstance(result, str)
        return result

    def effective(self):
        from hermes_cli.config_effective import load_user_config_effective
        from hermes_cli.fallback_config import get_fallback_chain

        effective = load_user_config_effective(self.path, fail_closed=True)
        return effective, get_fallback_chain(effective)

    async def test_primary_and_fallback_changes_persist_in_native_profile(self):
        self.path.write_text(
            '# keep this comment\nmodel: {provider: openrouter, default: secret-model, context_length: 4242}\n'
            'fallback_providers: [{provider: openrouter, model: secret-route, api_key: "${FIXTURE_KEY}"}]\n'
            'fallback_model: [{provider: openrouter, model: secret-route}, '
            '{provider: custom, model: private-model, base_url: "http://private.invalid/v1"}]\n'
            'agent: {max_turns: 17}\n', encoding="utf-8")
        self.home.joinpath(".env").write_text("FIXTURE_KEY=fake-inline-secret\n", encoding="utf-8")
        with patch.dict("os.environ", {"FIXTURE_KEY": "fake-inline-secret"}):
            text, menus, msg = await self.open_editor(801)
            serialized = json.dumps([text, menus])
            for hidden in ("secret", "private-model", "private.invalid", "FIXTURE_KEY"):
                self.assertNotIn(hidden, serialized)
            chosen = next(o for o in menus["main"]["options"] if o["label"] == "openai-api · gpt-4o-mini")
            self.assertIn("Saved and verified", await self.select(menus["main"], msg, chosen["value"]))
            self.assertEqual(self.effective()[0]["model"], {"provider": "openai-api", "default": "gpt-4o-mini"})

            _, menus, msg = await self.open_editor(802)
            chosen = next(o for o in menus["add"]["options"] if o["label"] == "openrouter · openai/gpt-5.4-mini")
            self.assertIn("Saved and verified", await self.select(menus["add"], msg, chosen["value"]))
            self.assertEqual([r["model"] for r in self.effective()[1]],
                             ["secret-route", "private-model", "openai/gpt-5.4-mini"])
            _, menus, msg = await self.open_editor(803)
            self.assertIn("Saved and verified", await self.select(menus["up"], msg, "1"))
            self.assertEqual([r["model"] for r in self.effective()[1]],
                             ["secret-route", "openai/gpt-5.4-mini", "private-model"])
            _, menus, msg = await self.open_editor(804)
            self.assertIn("Saved and verified", await self.select(menus["remove"], msg, "2"))
            effective, chain = self.effective()
            self.assertEqual([r["model"] for r in chain], ["secret-route", "openai/gpt-5.4-mini"])
            self.assertEqual(chain[0]["api_key"], "fake-inline-secret")
            self.assertEqual(effective["agent"], {"max_turns": 17})
            self.assertNotIn("fallback_model", effective)
            self.assertIn("${FIXTURE_KEY}", self.path.read_text())
            self.assertIn("# keep this comment", self.path.read_text())

    async def test_only_bound_private_editor_and_exact_role_can_write(self):
        _, menus, msg = await self.open_editor(811)
        action = menus["add"]
        original = self.path.read_bytes()
        for invalid in ("http://unconfigured.invalid", "openai-api/gpt-4o-mini", "99", "00"):
            self.assertIn("unavailable", await self.select(action, msg, invalid))
        self.assertIn("unavailable", await self.select(action, self.config_message, "0"))
        self.assertIn("unavailable", await self.select(action, msg, "0", user_id=101))
        self.assertIn("unavailable", await self.select(action, msg, "0", has_role=False))
        self.assertIn("unavailable", await self.select(action, msg, "0", channel_id=404))
        self.assertIn("unavailable", await self.select(action, msg, "0", application_id=404))
        msg.interaction_metadata.id = 1
        self.assertIn("unavailable", await self.select(action, msg, "0"))
        self.assertEqual(self.path.read_bytes(), original)
        msg.interaction_metadata.id = 811
        self.assertIn("Saved and verified", await self.select(action, msg, "0"))
        after = self.path.read_bytes()
        self.assertIn("unavailable", await self.select(action, msg, "0"))
        self.assertEqual(self.path.read_bytes(), after)

    async def test_stale_edit_does_not_replace_desktop_change_or_competing_click(self):
        from hermes_cli.config import atomic_config_replace, read_user_config_raw

        _, menus, msg = await self.open_editor(821)
        raw = read_user_config_raw(self.path)
        raw["agent"] = {"max_turns": 29}
        atomic_config_replace(self.path, raw)
        self.assertIn("Settings changed", await self.select(menus["remove"], msg, "0"))
        self.assertEqual(read_user_config_raw(self.path), raw)

        _, first, first_msg = await self.open_editor(822)
        _, second, second_msg = await self.open_editor(823)
        results = await asyncio.gather(self.select(first["remove"], first_msg, "0"),
                                       self.select(second["remove"], second_msg, "1"))
        self.assertEqual(sum("Saved and verified" in result for result in results), 1)
        self.assertEqual(len(self.effective()[1]), 1)
        self.assertEqual(self.effective()[0]["agent"], {"max_turns": 29})

    async def test_unverified_write_is_not_reported_as_saved(self):
        _, menus, msg = await self.open_editor(831)
        with patch("hermes_cli.config.atomic_config_replace", return_value=None):
            result = await self.select(menus["remove"], msg, "0")
        self.assertIn("could not be verified", result)
        self.assertNotIn("Saved", result)
        self.assertEqual(len(self.effective()[1]), 2)

    async def test_malformed_config_is_not_replaced_or_echoed(self):
        _, menus, msg = await self.open_editor(835)
        broken = b"{sensitive-config: [\n"
        self.path.write_bytes(broken)
        self.assertIn("could not be confirmed", await self.select(menus["remove"], msg, "0"))
        text, menus, _ = await self.open_editor(836)
        self.assertEqual(menus, {})
        self.assertIn("could not be read", text)
        self.assertNotIn("sensitive-config", text)
        self.assertEqual(self.path.read_bytes(), broken)

    async def test_managed_and_custom_routes_stay_local(self):
        from hermes_cli import managed_scope

        self.path.write_text('model: {provider: custom, default: sensitive, base_url: "http://private.invalid"}\n')
        with patch.object(managed_scope, "load_managed_config", return_value={"fallback_providers": []}):
            text, menus, _ = await self.open_editor(841)
        self.assertEqual(menus, {})
        self.assertIn("can only be edited in Desktop", text)
        self.assertNotIn("private.invalid", text)
        self.assertNotIn("sensitive", text)
