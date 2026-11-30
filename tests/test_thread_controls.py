"""Thread panel mounts, fail-closed attach, and the restricted-text Plan path.

Pure unit tests run in the bootstrap-only CI. The native class needs a local patched
Hermes + discord.py on PYTHONPATH and runs only with DHM_TEST_NATIVE=1.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

if "dhm_plugin" not in sys.modules:
    pkg = types.ModuleType("dhm_plugin")
    pkg.__path__ = [str(Path(__file__).resolve().parents[1])]
    sys.modules["dhm_plugin"] = pkg

from dhm_plugin.dhm_panels.components import Action, EventKind, EventResult, PublicEvent, custom_id
from dhm_plugin.dhm_panels.modes import Mode, PlanInput, PolicyError, Scope
from dhm_plugin.dhm_panels.routes import Binding, PanelRouter, Surface
from dhm_plugin.dhm_panels.thread_controls import RestrictedTextPlanner, Store, ThreadControls

GUILD, ROLE, USER, CAT = "100", "101", "102", "103"
FORUM, PROJECT_FORUM, THREAD, MESSAGE = "200", "205", "300", "400"
SCOPE = Scope(GUILD, PROJECT_FORUM, THREAD)
SID = "discord-forum-prompt-" + "ab" * 16

PROVISION = {"guild_id": GUILD, "category_id": CAT, "admin_role_id": ROLE, "kanban_forum_id": FORUM}


def fake_pilot(**overrides):
    pilot = NS(destination=NS(guild_id=GUILD, category_id=CAT, role_id=ROLE, forum_id=PROJECT_FORUM),
               text_runtime_enabled=True, use_profile_text_models=False, starter_text_model_port=None)
    pilot.__dict__.update(overrides)
    return pilot


def attach_with(pilot, hook=True, install=(PROVISION, {"nonce": "n"})):
    tmp = tempfile.TemporaryDirectory()
    runtime = NS(bot=object(), directory=Path(tmp.name), home=Path(tmp.name))
    adapter = NS(_forum_pilot=pilot, _client=None)
    if hook:
        adapter.install_forum_thread_controls = lambda bot, controls: True
    controls = ThreadControls.attach(runtime, adapter, installation=lambda directory: install,
                                     layout=lambda discord, payload: payload)
    return tmp, runtime, adapter, controls


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "thread-panels.db")

    def test_mount_persists_canonical_session_and_panel_message(self):
        reserved, message = self.store.mount(SCOPE, SID, reserve=True)
        self.assertTrue(reserved)
        self.assertIsNone(message)
        self.assertEqual(self.store.session_for(SCOPE), SID)
        self.store.confirm(SCOPE, SID, MESSAGE)
        self.assertEqual(self.store.mount(SCOPE, SID), (False, MESSAGE))
        with self.assertRaises(ValueError):
            self.store.mount(SCOPE, "discord-forum-prompt-" + "cd" * 16)  # no rebind to another session
        with self.assertRaises(ValueError):
            self.store.confirm(SCOPE, SID, THREAD)  # the starter message is not a panel receipt

    def test_activity_is_redacted_projection_and_bounded(self):
        for index in range(25):
            self.store.record(SCOPE, EventResult.STARTED if index % 2 else EventResult.SUCCEEDED)
        events = self.store.events(SCOPE, None)
        self.assertEqual(len(events), 20)
        self.assertTrue(all(event.kind is EventKind.MODEL for event in events))
        self.assertEqual({event.result for event in events}, {EventResult.STARTED, EventResult.SUCCEEDED})


class AttachTests(unittest.TestCase):
    def test_fail_closed_without_adapter_seam_runtime_or_matching_scope(self):
        tmp, _, _, controls = attach_with(fake_pilot(), hook=False)
        self.assertIsNone(controls)
        self.addCleanup(tmp.cleanup)
        tmp, _, _, controls = attach_with(fake_pilot(text_runtime_enabled=False))
        self.assertIsNone(controls)
        self.addCleanup(tmp.cleanup)
        # The provisioned Kanban forum is never a project forum.
        tmp, _, _, controls = attach_with(fake_pilot(destination=NS(
            guild_id=GUILD, category_id=CAT, role_id=ROLE, forum_id=FORUM)))
        self.assertIsNone(controls)
        self.addCleanup(tmp.cleanup)
        tmp, _, _, controls = attach_with(fake_pilot())
        self.assertIsNotNone(controls)
        self.addCleanup(tmp.cleanup)


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.planner = RestrictedTextPlanner(fake_pilot(), Path(self.id()))

    def test_messages_are_single_user_turn_of_question_and_snapshots(self):
        messages = self.planner._messages(PlanInput("describe", ("  snapshot A  ", "", "snapshot B")))
        self.assertEqual(messages, [{"role": "user", "content": "describe\n\nsnapshot A\n\nsnapshot B"}])

    def test_empty_or_oversized_input_fails_closed(self):
        with self.assertRaises(PolicyError):
            self.planner._messages(PlanInput("   ", ("",)))
        with self.assertRaises(PolicyError):
            self.planner._messages(PlanInput("x" * 4001))

    def test_no_dispatcher_configured_fails_closed(self):
        with self.assertRaises(PolicyError):
            self.planner.complete(PlanInput("describe"))


class PlannerLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_refuses_to_run_on_the_event_loop(self):
        planner = RestrictedTextPlanner(fake_pilot(starter_text_model_port=8080), Path("."))
        with self.assertRaises(PolicyError):
            planner.complete(PlanInput("describe"))


class RouterIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "thread-panels.db")
        self.store.mount(SCOPE, SID, reserve=True)
        self.store.confirm(SCOPE, SID, MESSAGE)

        class Views:
            def configuration(self, scope, actor):
                return None

            def kanban(self, scope, actor):
                return None

            def events(self, scope, actor):
                return (PublicEvent(EventKind.MODEL, EventResult.SUCCEEDED),)

        self.router = PanelRouter(self.store, {MESSAGE: Binding(SCOPE, Surface.THREAD)},
                                  guild_id=GUILD, role_id=ROLE, views=Views(), objective_available=False)

    def click(self, number, action, revision=0, *, mode=None, roles=(ROLE,)):
        data = {"custom_id": custom_id(action, revision)}
        if mode:
            data.update(component_type=3, values=[mode])
        else:
            data["component_type"] = 2
        raw = {"id": str(number), "type": 3, "guild_id": GUILD, "channel_id": THREAD,
               "message": {"id": MESSAGE}, "data": data,
               "member": {"user": {"id": USER}, "roles": list(roles)}}
        return self.router.route(raw, SCOPE)

    def test_mode_control_updates_durable_state_and_details_shows_redacted_feed(self):
        reply = self.click(900, Action.MODE, mode="plan")
        self.assertEqual(reply["type"], 7)
        self.assertEqual(self.store.read(SCOPE).mode, Mode.PLAN)
        details = self.click(901, Action.DETAILS, 1)
        self.assertEqual(details["type"], 4)
        text = details["data"]["components"][0]["components"][0]["content"]
        self.assertIn("Redacted execution activity", text)
        self.assertIn("Model: succeeded", text)
        # The exact role is required for every effectful control.
        denied = self.click(902, Action.MODE, 1, mode="chat", roles=("999",))
        self.assertEqual(denied["type"], 4)
        self.assertEqual(self.store.read(SCOPE).mode, Mode.PLAN)


class PlanFailClosedTests(unittest.TestCase):
    def test_plan_without_live_authority_fails_closed(self):
        tmp, runtime, adapter, controls = attach_with(fake_pilot())
        self.addCleanup(tmp.cleanup)
        with self.assertRaises(PolicyError):
            asyncio.run(controls.plan(int(THREAD), int(USER), "describe"))


if os.environ.get("DHM_TEST_NATIVE") == "1":
    from unittest.mock import AsyncMock, Mock, patch

    import discord
    from aiohttp import web

    from gateway.authz_mixin import GatewayAuthorizationMixin
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_forum_import import DESKTOP_LABEL
    from hermes_cli import projects_db
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from plugins.platforms.discord import adapter as native

    import test_runtime_native as runtime_fixture

    FakeBot, dump, serialized = runtime_fixture.FakeBot, runtime_fixture.dump, runtime_fixture.serialized
    plugin_runtime = runtime_fixture.runtime

    GUILD_I, BOT_I, APP_I, OWNER_I, ROLE_I, CATEGORY_I = range(10, 16)
    CONFIG_I, FORUM_I = 16, 17
    NONCE = "1234567890abcdef12345678"
    PFORUM, PTHREAD, PMESSAGE = 500, 600, 700

    class Runner(GatewayAuthorizationMixin):
        def __init__(self, home):
            self.config = GatewayConfig()
            self.session_store = SessionStore(home / "sessions", self.config)
            self._session_db = self.session_store.persistence
            self._draining = False
            self.adapters = {}

        def _cached_agent_for(self, key):
            raise AssertionError("import-only lane tried to resolve an agent")

        def _adapter_for_source(self, source):
            return self.adapters.get(source.platform)

    def register_plugin():
        manager = PluginManager()
        manifest = PluginManifest(name="discord-hermes-manager", version="0.1.0", description="test")
        runtime_fixture.plugin.register(PluginContext(manifest=manifest, manager=manager))
        return manager

    @unittest.skipUnless(os.environ.get("DHM_TEST_NATIVE") == "1", "requires local Hermes and discord.py")
    class NativeThreadControlsTests(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
            self.addCleanup(self.temp.cleanup)
            self.root = Path(self.temp.name)
            self.home = self.root / "profile"
            self.directory = self.home / "plugin-data" / "discord-hermes-manager"
            self.directory.mkdir(parents=True)
            self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "HERMES_HOME": str(self.home)},
                                         clear=False))
            self.home_token = set_hermes_home_override(self.home)
            self.addCleanup(reset_hermes_home_override, self.home_token)
            self.provision = {"schema_version": 1, "guild_id": str(GUILD_I), "bot_id": str(BOT_I),
                              "application_id": str(APP_I), "guild_owner_id": str(OWNER_I),
                              "admin_role_id": str(ROLE_I), "category_id": str(CATEGORY_I),
                              "config_channel_id": str(CONFIG_I), "kanban_forum_id": str(FORUM_I)}
            dump(self.directory / "provisioned.json", self.provision)
            dump(self.directory / "provisioning.json", {
                **{field: self.provision[field] for field in ("schema_version", "guild_id", "bot_id",
                                                               "application_id", "guild_owner_id")},
                "nonce": NONCE, "pending": None,
                "ids": {slot: self.provision[f"{slot}_id"] for slot in ("admin_role", "category", "config_channel",
                                                                        "kanban_forum")},
            })
            self.role = Mock(spec=discord.Role)
            self.role.id, self.role.name = ROLE_I, "Hermes Manager " + NONCE
            self.role.managed, self.role.tags, self.role.permissions = False, None, discord.Permissions.none()
            self.guild = NS(id=GUILD_I, owner_id=OWNER_I, unavailable=False,
                            me=NS(id=BOT_I, guild_permissions=discord.Permissions.none()),
                            fetch_channel=AsyncMock(return_value=None),
                            get_role=lambda rid: self.role if rid == ROLE_I else None)
            # An approved Hermes project bound to the isolated profile.
            self.primary = self.root / "approved"
            self.primary.mkdir()
            with projects_db.connect_closing(self.home / "projects.db") as conn:
                self.project_id = projects_db.create_project(conn, name="Approved", folders=[str(self.primary)])
            # Loopback restricted text dispatcher: no tools, no redirects, loopback only.
            self.model_calls = []

            async def model(request):
                self.model_calls.append(await request.json())
                return web.json_response({"text": "1. Review the authorized snapshot."})

            app = web.Application()
            app.router.add_post("/discord-forum-pilot/v1/complete", model)
            self.server = web.AppRunner(app)
            await self.server.setup()
            site = web.TCPSite(self.server, "127.0.0.1", 0)
            await site.start()
            self.addAsyncCleanup(self.server.cleanup)
            self.extra = {"forum_pilot": {
                "enabled": True, "guild_id": str(GUILD_I), "category_id": str(CATEGORY_I), "forum_id": str(PFORUM),
                "role_id": str(ROLE_I), "project_id": self.project_id, "primary": str(self.primary),
                "queue_discord_starter": True, "desktop_text_member_id": "120",
                "starter_text_model_port": self.server.addresses[0][1]}}

        async def connect(self):
            manager = register_plugin()
            client = FakeBot(self.guild)
            adapter = native.DiscordAdapter(PlatformConfig(
                enabled=True, token="fixture-not-a-real-discord-token", extra=self.extra))
            self.addAsyncCleanup(adapter.disconnect)
            adapter._slash_commands = False
            with (patch("hermes_cli.plugins.get_plugin_manager", return_value=manager),
                  patch.object(native.commands, "Bot", return_value=client),
                  patch.object(native.discord.opus, "is_loaded", return_value=True),
                  patch.object(plugin_runtime, "DiscordAPI", side_effect=plugin_runtime.SetupError("no task transport")),
                  patch.object(adapter, "_acquire_platform_lock", return_value=True),
                  patch.object(adapter, "_resolve_allowed_usernames", new_callable=AsyncMock),
                  patch.object(adapter, "_run_post_connect_initialization", new_callable=AsyncMock),
                  patch.object(adapter, "_missed_message_backfill_enabled", return_value=False),
                  patch.object(adapter, "_start_liveness_probe"),
                  patch.object(adapter, "_mark_connected")):
                self.assertTrue(await adapter.connect())
                adapter.rewire_plugin_handlers()
            runner = Runner(self.home)
            self.addCleanup(runner.session_store.close_all_db_handles)
            authority = await initialize_session_authority(runner, profile_id=str(self.home), instance_id="warm")
            adapter.gateway_runner = runner
            adapter._forum_profile_home = self.home
            runner.adapters[Platform.DISCORD] = adapter
            adapter._ready_event.set()
            return client, adapter, authority

        def fake_thread(self):
            guild, role = self.guild, self.role
            access = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                 read_message_history=True, send_messages_in_threads=True)
            guild.default_role = NS(id=GUILD_I)
            forum = NS(id=PFORUM, guild=guild, category_id=CATEGORY_I, type=discord.ChannelType.forum,
                       permissions_for=lambda member: access.pair()[0] if member is not guild.default_role
                       else discord.Permissions.none(),
                       overwrites={discord.Object(GUILD_I, type=discord.Role):
                                   discord.PermissionOverwrite(view_channel=False),
                                   role: access, discord.Object(BOT_I, type=discord.User): access})
            thread = Mock(spec=discord.Thread)
            thread.id, thread.guild, thread.parent_id = PTHREAD, guild, PFORUM
            thread.parent, thread.owner_id = forum, 120
            thread.type = discord.ChannelType.public_thread
            thread.archived = thread.locked = False
            guild.fetch_channel.side_effect = {PTHREAD: thread, PFORUM: forum}.get
            panel = NS(id=PMESSAGE, channel=thread, author=NS(id=BOT_I),
                       flags=discord.MessageFlags(components_v2=True), webhook_id=None, edit=AsyncMock())
            thread.send = AsyncMock(return_value=panel)
            messages = {PMESSAGE: panel}
            thread.fetch_message = AsyncMock(side_effect=messages.__getitem__)
            member = Mock(spec=discord.Member)
            member.id, member.guild, member.bot, member.system, member.pending = 120, guild, False, False, False
            member.is_timed_out = lambda: False
            member.roles = [role]
            bot_member = Mock(spec=discord.Member)
            bot_member.id, bot_member.guild, bot_member.bot = BOT_I, guild, True
            bot_member.guild_permissions = discord.Permissions.none()
            guild.fetch_member = AsyncMock(side_effect={120: member, BOT_I: bot_member}.__getitem__)
            guild.get_role = lambda rid: role if rid == ROLE_I else None
            return guild, thread, panel, member, messages

        def interaction(self, number, custom, member, panel, thread, *, values=None):
            data = {"custom_id": custom, "component_type": 3 if values else 2}
            if values:
                data["values"] = values
            return NS(id=number, application_id=APP_I, guild_id=GUILD_I, channel=thread, channel_id=PTHREAD,
                      user=member, message=panel, permissions=discord.Permissions(view_channel=True),
                      response=NS(is_done=lambda: False, defer=AsyncMock(), send_message=AsyncMock()),
                      edit_original_response=AsyncMock(), type=discord.InteractionType.component, data=data)

        async def test_mount_route_plan_and_redacted_feed(self):
            from plugins.platforms.discord.forum_bridge_client import DiscordForumClient

            client, adapter, authority = await self.connect()
            self.assertIs(adapter.install_forum_thread_controls.__func__,
                          native.DiscordAdapter.install_forum_thread_controls)
            self.assertEqual(len(client.listeners["on_interaction"]), 2)  # landing and one thread listener
            controls = client.listeners["on_interaction"][0].__self__.thread_controls
            self.assertIsNotNone(controls)
            self.assertFalse(adapter.install_forum_thread_controls(client, controls))
            guild, thread, panel, member, messages = self.fake_thread()
            client.http = NS(token="fixture-not-a-real-discord-token")
            replies = []

            async def rest(_sink, method, path, *, json):
                self.assertEqual((method, path), ("POST", f"channels/{PTHREAD}/messages"))
                replies.append(json["content"])
                mid = 800 + len(replies)
                messages[mid] = NS(id=mid, guild=guild, channel=thread, author=client.user,
                                   type=discord.MessageType.default, content=replies[-1], webhook_id=None,
                                   edited_at=None, attachments=[], stickers=[], message_snapshots=[])
                return {"id": str(mid), "channel_id": str(PTHREAD),
                        "author": {"id": str(BOT_I)}, "content": replies[-1]}

            def post(number, text):
                message = NS(id=number, guild=guild, channel=thread, author=member,
                             type=discord.MessageType.default, content=text, webhook_id=None,
                             edited_at=None, attachments=[], stickers=[], message_snapshots=[])
                messages[number] = message
                return message

            scope = Scope(str(GUILD_I), str(PFORUM), str(PTHREAD))
            # Neither a live message nor a spoofed click in an unbound thread can mount it.
            self.assertFalse(await adapter._dispatch_discord_message(post(601, "unbound follow-up")))
            early = self.interaction(899, custom_id(Action.MODE, 0), member, panel, thread, values=["plan"])
            await client.emit("on_interaction", early)
            thread.send.assert_not_awaited()
            self.assertEqual(controls.store.read(scope).mode, Mode.CHAT)
            starter = post(PTHREAD, "fixture starter")
            with patch.object(DiscordForumClient, "_request", rest):
                self.assertTrue(await adapter._dispatch_discord_message(starter))
            sid = controls.store.session_for(scope)
            self.assertTrue(sid.startswith("discord-forum-prompt-"))
            thread.send.assert_awaited_once()
            payload = serialized(thread.send.call_args.kwargs)
            self.assertTrue(payload["flags"] & (1 << 15))
            menu = payload["components"][0]["components"][1]["components"][0]
            self.assertEqual([option["value"] for option in menu["options"]], ["chat", "plan"])
            self.assertEqual(controls.store.mount(scope, sid), (False, str(PMESSAGE)))
            # Mode control routed only through the exact role with fresh checks.
            click = self.interaction(900, custom_id(Action.MODE, 0), member, panel, thread, values=["plan"])
            await asyncio.gather(client.emit("on_interaction", click), client.emit("on_interaction", click))
            click.response.send_message.assert_not_awaited()  # no competing landing listener ACK
            click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            self.assertEqual(controls.store.read(scope).mode, Mode.PLAN)
            panel.edit.assert_awaited_once()
            objective = self.interaction(905, custom_id(Action.MODE, 1), member, panel, thread, values=["objective"])
            await client.emit("on_interaction", objective)
            self.assertEqual(controls.store.read(scope).mode, Mode.PLAN)
            with patch.object(DiscordForumClient, "_request", rest):
                followup = post(602, "describe the snapshot")
                self.assertTrue(await adapter._dispatch_discord_message(followup))
                self.assertFalse(await adapter._dispatch_discord_message(followup))
            self.assertEqual(len(replies), 2)
            self.assertEqual(self.model_calls[0], {"messages": [{"role": "user", "content": "fixture starter"}]})
            plan_payload = self.model_calls[1]
            self.assertEqual(set(plan_payload), {"messages"})
            self.assertEqual(plan_payload["messages"][:2], [*self.model_calls[0]["messages"],
                             {"role": "assistant", "content": replies[0]}])
            self.assertTrue(plan_payload["messages"][-1]["content"].startswith("Plan mode:"))
            self.assertTrue(plan_payload["messages"][-1]["content"].endswith("describe the snapshot"))
            self.assertEqual([row.content for row in authority.persistence.messages.read_transcript(sid)],
                             ["fixture starter", replies[0], "describe the snapshot", replies[1]])
            thread.send.assert_awaited_once()
            feed = controls.events(scope, NS(user_id="120"))
            self.assertEqual([(event.kind.value, event.result.value) for event in feed],
                             [("Model", "succeeded"), ("Model", "succeeded")])
            # Details projects the closed feed only.
            details = self.interaction(901, custom_id(Action.DETAILS, 1), member, panel, thread)
            await client.emit("on_interaction", details)
            reply = serialized(details.edit_original_response.call_args.kwargs)
            text = reply["components"][0]["components"][0]["content"]
            self.assertIn("Redacted execution activity", text)
            self.assertIn("Model: succeeded", text)
            self.assertNotIn("snapshot", text)

            from gateway.owner_identity import host_owner_subject
            from gateway.session_controls import AuthorityConnection

            owner = {"provider": "local", "user_id": host_owner_subject(), "native_bootstrap": True,
                     "profile_id": authority.profile_id, "instance_id": authority.instance_id,
                     "capabilities": ["session:read", "session:submit"]}
            desktop = AuthorityConnection(authority, NS(desktop_local=True), owner, operator=True)
            self.addAsyncCleanup(desktop.close)
            resumed = await desktop.dispatch({"id": 1, "method": "session.resume", "params": {"session_id": sid}})
            self.assertEqual(resumed["result"]["session_id"], sid)
            request = {"id": 1, "method": "prompt.submit", "params": {
                "session_id": sid, "submission_id": "offline-01", "text": "plan the Desktop request",
                "clarify_batch": True}}
            with patch.object(DiscordForumClient, "_request", rest):
                receipt = await desktop.dispatch(request)
                self.assertEqual(receipt["result"]["outcome"], "completed")
                self.assertEqual((await desktop.dispatch(request))["result"], receipt["result"])
            self.assertEqual(len(self.model_calls), 3)
            self.assertTrue(self.model_calls[-1]["messages"][-1]["content"].startswith("Plan mode:"))
            self.assertEqual(replies[-2], DESKTOP_LABEL + "plan the Desktop request")
            self.assertEqual(len(replies), 4)

            member.roles = []
            revoked = self.interaction(903, custom_id(Action.MODE, 1), member, panel, thread, values=["chat"])
            await client.emit("on_interaction", revoked)
            self.assertEqual(controls.store.read(scope).mode, Mode.PLAN)
            member.roles = [self.role]
            thread.archived = True
            stale = self.interaction(902, custom_id(Action.MODE, 1), member, panel, thread, values=["chat"])
            await client.emit("on_interaction", stale)
            self.assertEqual(controls.store.read(scope).mode, Mode.PLAN)
            panel.edit.assert_awaited_once()

        async def test_existing_passive_binding_cannot_mount_or_run(self):
            client, adapter, authority = await self.connect()
            guild, thread, panel, member, messages = self.fake_thread()
            pilot = adapter._forum_pilot
            self.assertTrue(await asyncio.to_thread(pilot._write, authority, str(PTHREAD), str(PTHREAD),
                                                   "historical passive starter", True))
            click = self.interaction(900, custom_id(Action.MODE, 0), member, panel, thread, values=["plan"])
            await client.emit("on_interaction", click)
            msg = NS(id=PTHREAD, guild=guild, channel=thread, author=member, type=discord.MessageType.default,
                     content="historical passive starter", webhook_id=None, edited_at=None,
                     attachments=[], stickers=[], message_snapshots=[])
            messages[PTHREAD] = msg
            self.assertFalse(await adapter._dispatch_discord_message(msg))
            thread.send.assert_not_awaited()
            panel.edit.assert_not_awaited()
            self.assertEqual(self.model_calls, [])


if __name__ == "__main__":
    unittest.main()
