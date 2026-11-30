"""Thread panel mounts, fail-closed attach, and the restricted-text Plan path.

Pure unit tests run in the bootstrap-only CI. The native class needs a local patched
Hermes + discord.py on PYTHONPATH and runs only with DHM_TEST_NATIVE=1.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import os
import socket
import sys
import tempfile
import threading
import types
import unittest
from dataclasses import astuple
from pathlib import Path
from types import SimpleNamespace as NS

if "dhm_plugin" not in sys.modules:
    pkg = types.ModuleType("dhm_plugin")
    pkg.__path__ = [str(Path(__file__).resolve().parents[1])]
    sys.modules["dhm_plugin"] = pkg

from dhm_plugin.dhm_panels.components import Action, EventKind, EventResult, PublicEvent, custom_id
from dhm_plugin.dhm_panels.modes import Block, Mode, Phase, PlanInput, PolicyError, Scope
from dhm_plugin.dhm_panels.objective_documents import MAX_DOCUMENT_BYTES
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
            self.model_handler = None

            async def model(request):
                payload = await request.json()
                self.model_calls.append(payload)
                if self.model_handler:
                    return await self.model_handler(payload)
                return web.json_response({"text": "1. Review the authorized snapshot."})

            app = web.Application()
            app.router.add_post("/discord-forum-pilot/v1/complete", model)
            app.router.add_post("/{route}/chat/completions", model)
            self.server = web.AppRunner(app)
            await self.server.setup()
            site = web.TCPSite(self.server, "127.0.0.1", 0)
            await site.start()
            self.addAsyncCleanup(self.server.cleanup)
            def loopback_only(connect):
                def guarded(sock, address):
                    if sock.family in (socket.AF_INET, socket.AF_INET6):
                        assert ipaddress.ip_address(address[0]).is_loopback, f"Blocked non-loopback socket: {address}"
                    return connect(sock, address)
                return guarded
            self.enterContext(patch.object(socket.socket, "connect", loopback_only(socket.socket.connect)))
            self.enterContext(patch.object(socket.socket, "connect_ex", loopback_only(socket.socket.connect_ex)))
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
                      response=NS(is_done=lambda: False, defer=AsyncMock(), send_message=AsyncMock(),
                                  send_modal=AsyncMock()),
                      edit_original_response=AsyncMock(), type=discord.InteractionType.component, data=data)

        async def mount_objectif(self):
            from plugins.platforms.discord.forum_bridge_client import DiscordForumClient

            self.extra["forum_pilot"]["bounded_objectives"] = True
            self.client, self.adapter, self.authority = await self.connect()
            guild, self.project_thread, self.panel, self.member, messages = self.fake_thread()
            self.client.http = NS(token="fixture-not-a-real-discord-token")
            self.number = 2000
            self.objective_scope = Scope(str(GUILD_I), str(PFORUM), str(PTHREAD))

            def post(mid, text, author):
                message = NS(id=mid, guild=guild, channel=self.project_thread, author=author,
                             type=discord.MessageType.default, content=text, webhook_id=None,
                             edited_at=None, attachments=[], stickers=[], message_snapshots=[])
                messages[mid] = message
                return message

            async def rest(_sink, method, path, *, json):
                self.assertEqual((method, path), ("POST", f"channels/{PTHREAD}/messages"))
                reply = post(801, json["content"], self.client.user)
                return {"id": str(reply.id), "channel_id": str(PTHREAD),
                        "author": {"id": str(BOT_I)}, "content": reply.content}

            self.post = post
            self.discord_rest = self.enterContext(patch.object(DiscordForumClient, "_request", autospec=True,
                                                              side_effect=rest))
            self.assertTrue(await self.adapter._dispatch_discord_message(post(PTHREAD, "fixture starter", self.member)))
            mount = self.adapter._forum_thread_controls
            self.assertIsNotNone(mount)
            self.ledger = mount[1].store
            self.session = self.ledger.session_for(self.objective_scope)
            payload = serialized(self.project_thread.send.call_args.kwargs)
            menu = payload["components"][0]["components"][1]["components"][0]
            self.assertEqual([option["value"] for option in menu["options"]], ["chat", "plan", "objectif"])
            await self.client.emit("on_interaction", self.objective_event(Action.MODE, values=["objectif"]))
            self.assertEqual(self.ledger.read(self.objective_scope).mode, Mode.OBJECTIVE)
            self.model_calls.clear()

        def objective_event(self, action, *, values=None, override=None):
            self.number += 1
            revision = self.ledger.read(self.objective_scope).control_revision
            event = self.interaction(self.number, custom_id(action, revision), self.member,
                                     self.panel, self.project_thread, values=values)
            for key, value in (override or {}).items():
                setattr(event, key, value)
            return event

        async def open_objective(self, goal="Plan: Review the release", criteria="plan.recorded"):
            start = self.objective_event(Action.START)
            await asyncio.gather(*(self.client.emit("on_interaction", start) for _ in range(2)))
            start.response.defer.assert_not_awaited()
            start.response.send_message.assert_not_awaited()
            start.response.send_modal.assert_awaited_once()
            modal = start.response.send_modal.call_args.args[0].to_dict()
            for label, value in zip(modal["components"], (goal, criteria), strict=True):
                label["component"]["value"] = value
            return self.objective_event(Action.SUBMIT, override={
                "type": discord.InteractionType.modal_submit, "data": modal})

        async def deliver_objective(self, event):
            await self.client.emit("on_interaction", event)
            event.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            event.response.send_message.assert_not_awaited()
            event.edit_original_response.assert_awaited_once()
            return runtime_fixture.rendered(event.edit_original_response.call_args.kwargs)

        def stage_document(self, *, owner="120", operations=("document.read", "document.sha256"), scope=None):
            scope = scope or self.objective_scope
            root = self.directory / "objectif-docs" / scope.key
            root.mkdir(parents=True, exist_ok=True)
            body = b"# Fixture release notes\nUnpublished example text.\n"
            path = root / "release-notes.md"
            path.write_bytes(body)
            pin = hashlib.sha256(body).hexdigest()
            grant = root / "release-notes.json"
            dump(grant, {"owner_id": owner, "operations": list(operations), "sha256": pin})
            return path, grant, body, pin

        async def test_objectif_document_dispatch_and_private_cold_evidence(self):
            await self.mount_objectif()
            path, grant, body, pin = self.stage_document()
            stale = self.objective_event(Action.DETAILS)
            documents = self.adapter._forum_thread_controls[1].documents
            with patch.object(documents, "observe", wraps=documents.observe) as observe:
                submit = await self.open_objective("Read: release-notes", "document.read")
                self.assertIn("Document verified", await self.deliver_objective(submit))
                await self.client.emit("on_interaction", submit)
                self.assertEqual(observe.call_count, 2)
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.phase, obj.verified, obj.plan, astuple(obj.document_evidence)), (
                Phase.COMPLETE, (0,), (), ("document.read", pin, len(body))))
            self.assertNotIn(pin, runtime_fixture.rendered(self.panel.edit.call_args.kwargs))
            self.assertNotIn(pin, await self.deliver_objective(stale))
            other = NS(id=121, guild=self.guild, bot=False, system=False, pending=False, roles=[self.role],
                       is_timed_out=lambda: False)
            member_lookup = self.guild.fetch_member.side_effect
            self.guild.fetch_member.side_effect = lambda uid: other if uid == other.id else member_lookup(uid)
            other_click = self.objective_event(Action.DETAILS, override={"user": other})
            self.assertNotIn(pin, await self.deliver_objective(other_click))

            await self.adapter.disconnect()
            self.client, self.adapter, self.authority = await self.connect()
            details = await self.deliver_objective(self.objective_event(Action.DETAILS))
            self.assertIn(f"{len(body)} bytes", details)
            self.assertIn(pin, details)
            self.assertNotIn("Unpublished example", details)
            docs = self.adapter._forum_thread_controls[1].documents
            with patch.object(docs, "observe", wraps=docs.observe) as observe:
                submit = await self.open_objective("Verify: release-notes", "document.sha256")
                self.assertIn("Document verified", await self.deliver_objective(submit))
                observe.assert_called_once()
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual(astuple(obj.document_evidence), ("document.sha256", pin, len(body)))
            grant.unlink()
            self.assertNotIn(pin, await self.deliver_objective(self.objective_event(Action.DETAILS)))
            self.assertEqual(path.read_bytes(), body)
            self.assertEqual(self.model_calls, [])
            self.discord_rest.assert_awaited_once()
            transcript = self.authority.persistence.messages.read_transcript(self.session)
            self.assertEqual([row.content for row in transcript],
                             ["fixture starter", "1. Review the authorized snapshot."])

        async def test_objectif_document_requires_exact_grant_and_typed_criterion(self):
            await self.mount_objectif()
            documents = self.adapter._forum_thread_controls[1].documents
            with patch.object(documents, "observe", wraps=documents.observe) as observe:
                self.stage_document(scope=Scope(str(GUILD_I), str(PFORUM), str(PTHREAD + 1)))
                await self.deliver_objective(await self.open_objective("Read: release-notes", "document.read"))
                self.assertEqual(self.ledger.read(self.objective_scope).objective.block, Block.DENIED)
                self.stage_document(owner="121")
                await self.deliver_objective(await self.open_objective("Read: release-notes", "document.read"))
                self.assertEqual(self.ledger.read(self.objective_scope).objective.block, Block.DENIED)
                self.stage_document(operations=("document.read",))
                for goal, criterion, expected in (
                    ("Verify: release-notes", "document.sha256", Block.DENIED),
                    ("Read: ../release-notes", "document.read", Block.UNSUPPORTED_GOAL),
                    ("Read: release-notes", "plan.recorded", Block.UNSUPPORTED_CRITERION),
                ):
                    await self.deliver_objective(await self.open_objective(goal, criterion))
                    self.assertEqual(self.ledger.read(self.objective_scope).objective.block, expected)
                path, grant, _, _ = self.stage_document()
                alias = self.root / "moved-docs"
                path.parent.rename(alias)
                path.parent.symlink_to(alias, target_is_directory=True)
                await self.deliver_objective(await self.open_objective("Read: release-notes", "document.read"))
                self.assertEqual(self.ledger.read(self.objective_scope).objective.block, Block.DENIED)
                path.parent.unlink()
                alias.rename(path.parent)
                external_grant = self.root / "grant.json"
                grant.rename(external_grant)
                grant.symlink_to(external_grant)
                await self.deliver_objective(await self.open_objective("Read: release-notes", "document.read"))
                self.assertEqual(self.ledger.read(self.objective_scope).objective.block, Block.DENIED)
                observe.assert_not_called()
            self.assertEqual(self.model_calls, [])

        async def test_objectif_document_reopens_and_refuses_unsafe_or_changed_files(self):
            await self.mount_objectif()
            path, _, body, _ = self.stage_document()
            documents = self.adapter._forum_thread_controls[1].documents
            real_observe = documents.observe

            def mutate_after_first_read(*args):
                observation = real_observe(*args)
                if path.read_bytes() == body:
                    path.write_bytes(b"Changed after the first read")
                return observation

            with patch.object(documents, "observe", side_effect=mutate_after_first_read) as observe:
                await self.deliver_objective(await self.open_objective("Read: release-notes", "document.read"))
                self.assertEqual(observe.call_count, 2)
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.block, obj.verified, obj.document_evidence), (Block.DOCUMENT_MISMATCH, (), None))
            # Verify starts from disk too, not evidence from an earlier run.
            await self.deliver_objective(await self.open_objective("Verify: release-notes", "document.sha256"))
            self.assertEqual(self.ledger.read(self.objective_scope).objective.block, Block.DOCUMENT_MISMATCH)
            alias = self.root / "outside.md"
            alias.write_bytes(body)
            for replace in (lambda: path.symlink_to(alias), lambda: os.link(alias, path),
                            lambda: os.mkfifo(path), lambda: path.write_bytes(b"a" * (MAX_DOCUMENT_BYTES + 1))):
                path.unlink()
                replace()
                await self.deliver_objective(await self.open_objective("Verify: release-notes", "document.sha256"))
                obj = self.ledger.read(self.objective_scope).objective
                self.assertEqual((obj.block, obj.verified), (Block.DOCUMENT_UNAVAILABLE, ()))
            self.assertEqual(self.model_calls, [])

        async def test_objectif_document_inflight_stop_role_and_worker_fences(self):
            await self.mount_objectif()
            path, grant, _, pin = self.stage_document()
            for fence in ("stop", "role", "replace", "pause-and-repin", "remove-grant"):
                with self.subTest(fence=fence):
                    documents = self.adapter._forum_thread_controls[1].documents
                    real_observe = documents.observe
                    entered, release = asyncio.Event(), threading.Event()
                    loop = asyncio.get_running_loop()

                    def held(*args):
                        observation = real_observe(*args)
                        loop.call_soon_threadsafe(entered.set)
                        if not release.wait(timeout=10):
                            raise AssertionError("Document read not released")
                        return observation

                    with patch.object(documents, "observe", side_effect=held) as observe:
                        submit = await self.open_objective("Read: release-notes", "document.read")
                        task = asyncio.create_task(self.deliver_objective(submit))
                        try:
                            await asyncio.wait_for(entered.wait(), 5)
                            if fence == "stop":
                                await self.deliver_objective(self.objective_event(Action.STOP))
                            elif fence == "role":
                                self.member.roles = []
                            elif fence == "replace":
                                await self.adapter.disconnect()
                                self.client, self.adapter, self.authority = await self.connect()
                                await self.deliver_objective(self.objective_event(Action.REFRESH))
                            elif fence == "pause-and-repin":
                                await self.deliver_objective(self.objective_event(Action.PAUSE))
                                path.write_bytes(b"New approved version")
                                dump(grant, {"owner_id": "120", "operations": ["document.read"],
                                             "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
                                await self.deliver_objective(self.objective_event(Action.RESUME))
                            else:
                                grant.unlink()
                        finally:
                            release.set()
                            self.assertNotIn("Document verified", await task)
                        observe.assert_called_once()
                    self.member.roles = [self.role]
                    obj = self.ledger.read(self.objective_scope).objective
                    phase, block = {"stop": (Phase.STOPPED, None), "role": (Phase.BLOCKED, Block.DENIED),
                                    "replace": (Phase.BLOCKED, Block.WORKER_REPLACED),
                                    "pause-and-repin": (Phase.BLOCKED, Block.DENIED),
                                    "remove-grant": (Phase.BLOCKED, Block.DENIED)}[fence]
                    self.assertEqual((obj.phase, obj.block, obj.verified, obj.document_evidence), (phase, block, (), None))
                    self.assertNotIn(pin, await self.deliver_objective(self.objective_event(Action.DETAILS)))
                    await self.client.emit("on_interaction", submit)
                    self.stage_document()
            self.assertEqual(self.model_calls, [])

        async def test_objectif_native_verify_plan_and_restart_readback(self):
            await self.mount_objectif()

            async def model(_payload):
                return web.json_response({"text": '{"steps":["Check the release notes", "Summarize the result"]}'})

            self.model_handler = model
            submit = await self.open_objective()
            self.assertIn("Plan draft recorded and verified", await self.deliver_objective(submit))
            await self.client.emit("on_interaction", submit)
            submit.response.defer.assert_awaited_once()
            self.assertEqual(len(self.model_calls), 1)
            payload, = self.model_calls
            self.assertEqual(set(payload), {"messages"})
            prompt, = payload["messages"]
            self.assertEqual(set(prompt), {"role", "content"})
            self.assertTrue(prompt["content"].endswith("\nReview the release"))
            self.assertNotIn("fixture starter", prompt["content"])
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.phase, obj.verified, obj.steps, obj.pending), (Phase.COMPLETE, (0,), 1, False))
            self.assertIn("1/1 verified", runtime_fixture.rendered(self.panel.edit.call_args.kwargs))
            with patch.object(self.adapter, "handle_message", new_callable=AsyncMock) as generic:
                await self.adapter._dispatch_discord_message(self.post(803, "Do not turn this into a tool call", self.member))
                generic.assert_not_awaited()
            self.assertEqual(len(self.model_calls), 1)  # ordinary messages cannot start or advance Objectif
            self.discord_rest.assert_awaited_once()  # starter reply, never plan content or a tool result
            transcript = self.authority.persistence.messages.read_transcript(self.session)
            self.assertEqual([row.content for row in transcript], ["fixture starter", "1. Review the authorized snapshot."])
            await self.adapter.disconnect()
            self.client, self.adapter, self.authority = await self.connect()
            self.client.http = NS(token="fixture-not-a-real-discord-token")
            result = await self.deliver_objective(self.objective_event(Action.DETAILS))
            self.assertIn("Recorded plan draft — not executed", result)
            self.assertIn("Check the release notes", result)
            self.assertEqual(len(self.model_calls), 1)

        async def test_objectif_refuses_ungranted_goal_and_model_commands(self):
            await self.mount_objectif()
            await self.deliver_objective(await self.open_objective("Run tests via terminal"))
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.phase, obj.block, obj.steps), (Phase.BLOCKED, Block.UNSUPPORTED_GOAL, 0))
            await self.deliver_objective(await self.open_objective(criteria="plan.recorded\nTerminal tests pass"))
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.block, obj.blocked_on, obj.verified), (Block.UNSUPPORTED_CRITERION, 1, ()))
            self.assertIn("criterion 2", runtime_fixture.rendered(self.panel.edit.call_args.kwargs))
            self.assertEqual(self.model_calls, [])

            async def model(_payload):
                return web.json_response({"text": '{"steps":["test"],"tool_calls":[{"name":"terminal"}]}'})

            self.model_handler = model
            result = await self.deliver_objective(await self.open_objective())
            self.assertIn("did not return a valid plan", result)
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.phase, obj.block, obj.verified, obj.plan), (Phase.BLOCKED, Block.INVALID_PLAN, (), ()))
            self.assertEqual(len(self.model_calls), 1)
            self.discord_rest.assert_awaited_once()

        async def held_model(self):
            entered, release = asyncio.Event(), asyncio.Event()

            async def model(_payload):
                entered.set()
                await release.wait()
                return web.json_response({"text": '{"steps":["Inspect the release notes"]}'})

            self.model_handler = model
            self.addCleanup(release.set)
            return entered, release

        async def test_objectif_pause_resume_stop_fence_in_flight_results(self):
            await self.mount_objectif()
            entered, release = await self.held_model()
            submit = await self.open_objective()
            running = asyncio.create_task(self.deliver_objective(submit))
            await asyncio.wait_for(entered.wait(), 5)
            await self.deliver_objective(self.objective_event(Action.PAUSE))
            release.set()
            self.assertIn("No evidence was recorded", await running)
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.phase, obj.steps, obj.plan), (Phase.PAUSED, 1, ()))
            await self.adapter.disconnect()
            self.client, self.adapter, _ = await self.connect()
            self.assertEqual(len(self.model_calls), 1)
            entered, release = await self.held_model()
            resumed = asyncio.create_task(self.deliver_objective(self.objective_event(Action.RESUME)))
            await asyncio.wait_for(entered.wait(), 5)
            await self.deliver_objective(self.objective_event(Action.STOP))
            release.set()
            self.assertIn("No evidence was recorded", await resumed)
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.phase, obj.steps, obj.verified, obj.plan), (Phase.STOPPED, 2, (), ()))
            self.assertEqual(len(self.model_calls), 2)
            self.assertIn("Stopped", runtime_fixture.rendered(self.panel.edit.call_args.kwargs))
            self.discord_rest.assert_awaited_once()

        async def test_objectif_denial_after_inference_discards_without_publication_or_retry(self):
            await self.mount_objectif()
            entered, release = await self.held_model()
            submit = await self.open_objective()
            running = asyncio.create_task(self.deliver_objective(submit))
            await asyncio.wait_for(entered.wait(), 5)
            edits = self.panel.edit.await_count
            self.member.roles = []
            release.set()
            self.assertIn("access or controls changed", await running)
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.phase, obj.block, obj.verified, obj.plan), (Phase.BLOCKED, Block.DENIED, (), ()))
            self.assertEqual(self.panel.edit.await_count, edits)
            self.member.roles = [self.role]
            await self.deliver_objective(self.objective_event(Action.REFRESH))
            await self.client.emit("on_interaction", submit)
            self.assertEqual(len(self.model_calls), 1)
            self.discord_rest.assert_awaited_once()

        async def test_objectif_forged_form_and_role_revoked_before_dispatch(self):
            await self.mount_objectif()
            submit = await self.open_objective()
            forged = self.objective_event(Action.SUBMIT, override={"type": submit.type, "data": {
                **submit.data, "custom_id": submit.data["custom_id"].rsplit(":", 1)[0] + ":99999"}})
            self.assertIn("form is not available", await self.deliver_objective(forged))
            self.assertIsNone(self.ledger.read(self.objective_scope).objective)

            async def revoke(**_kwargs):
                self.member.roles = []

            # Running state edit is already authorized, but must not authorize the later model call.
            self.panel.edit.side_effect = revoke
            self.assertIn("stopped because its access", await self.deliver_objective(submit))
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.phase, obj.block, obj.plan), (Phase.BLOCKED, Block.DENIED, ()))
            self.assertEqual(self.model_calls, [])

        async def test_objectif_profile_dispatcher_does_not_send_to_fallback(self):
            from plugins.platforms.discord import forum_bridge_profile_model

            cfg = self.extra["forum_pilot"]
            port = cfg.pop("starter_text_model_port")
            cfg["use_profile_text_models"] = True
            dump(self.home / "config.yaml", {
                "model": {"provider": "custom", "default": "fixture-primary", "base_url": f"http://127.0.0.1:{port}/v1"},
                "fallback_providers": [{"provider": "custom", "model": "fixture-fallback",
                                        "base_url": f"http://127.0.0.1:{port}/fallback"}],
            })

            async def model(payload):
                if payload["messages"][0]["content"] == "fixture starter":
                    return web.json_response({"choices": [{"finish_reason": "stop", "message": {
                        "role": "assistant", "content": "fixture text"}}]})
                return web.Response(status=503)

            self.model_handler = model
            await self.mount_objectif()
            self.discord_rest.assert_awaited_once()
            with patch.object(forum_bridge_profile_model, "_resolve", side_effect=AssertionError("credential route")) as auth:
                text = await self.deliver_objective(await self.open_objective())
                auth.assert_not_called()
            self.assertIn("restricted model request failed", text)
            self.assertEqual([payload["model"] for payload in self.model_calls], ["fixture-primary"])
            self.assertEqual(set(self.model_calls[0]), {"messages", "model"})
            self.assertEqual(self.ledger.read(self.objective_scope).objective.block, Block.MODEL_UNAVAILABLE)

        async def test_objectif_worker_replacement_never_retries_interrupted_reservation(self):
            await self.mount_objectif()
            entered, release = await self.held_model()
            submit = await self.open_objective()
            running = asyncio.create_task(self.deliver_objective(submit))
            await asyncio.wait_for(entered.wait(), 5)
            running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await running
            release.set()
            self.assertTrue(self.ledger.read(self.objective_scope).objective.pending)
            await self.adapter.disconnect()
            self.client, self.adapter, _ = await self.connect()
            await self.deliver_objective(self.objective_event(Action.REFRESH))
            obj = self.ledger.read(self.objective_scope).objective
            self.assertEqual((obj.phase, obj.block, obj.pending), (Phase.BLOCKED, Block.WORKER_REPLACED, False))
            self.assertIn("no inference or evidence will be retried automatically",
                          runtime_fixture.rendered(self.panel.edit.call_args.kwargs))
            # Fresh adapter, same interaction: durable receipt forbids redispatch even on new worker.
            replay = self.objective_event(Action.SUBMIT, override={"id": submit.id, "type": submit.type, "data": submit.data})
            self.assertIn("already processed", await self.deliver_objective(replay))
            self.assertEqual(len(self.model_calls), 1)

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
            objective = self.interaction(905, custom_id(Action.MODE, 1), member, panel, thread, values=["objectif"])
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
