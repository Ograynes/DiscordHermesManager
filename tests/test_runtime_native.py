"""Offline end-to-end test against a local Hermes + discord.py installation.

Run with the Hermes interpreter and its source on PYTHONPATH; DHM_TEST_NATIVE=1
requires all native imports rather than silently skipping in the bootstrap-only CI.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from typing import Any, cast
import unittest
from unittest.mock import AsyncMock, Mock, patch


if os.environ.get("DHM_TEST_NATIVE") == "1":
    import discord
    from gateway.config import PlatformConfig
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect as connect_board
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from plugins.platforms.discord import adapter as native

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("dhm_native_fixture", root / "__init__.py",
                                                 submodule_search_locations=[str(root)])
    assert spec is not None and spec.loader is not None
    plugin = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = plugin
    spec.loader.exec_module(plugin)
    from dhm_native_fixture.dhm_install.discord import DiscordAPI
    from dhm_native_fixture.dhm_install.provision import KANBAN_TAGS
    from dhm_native_fixture.dhm_panels import runtime
    from dhm_native_fixture.dhm_panels.kanban_controls import CONFIRM, LEDGER, reserve
    from dhm_native_fixture.dhm_panels.kanban_tasks import MANAGE_TASK


GUILD, BOT, APP, OWNER, ROLE, CATEGORY, CONFIG, FORUM = range(10, 18)
CONFIG_MESSAGE, KANBAN_THREAD, PROJECTS_MESSAGE, EXTENSIONS_MESSAGE, EXECUTION_MESSAGE = 30, 31, 32, 33, 34
CONFIRM_MESSAGE = 40
NONCE = "1234567890abcdef12345678"
BOARD = "private-project"
TASK_STATE = "kanban-tasks.json"


def dump(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def serialized(kw):
    # Run real discord.py HTTP serialization; no network or SDK private APIs in the bridge.
    params = discord.http.handle_message_parameters(view=kw["view"], allowed_mentions=kw["allowed_mentions"])
    return params.payload


def rendered(reply):
    return serialized(reply)["components"][0]["components"][0]["content"]


class FakeBot:
    def __init__(self, guild):
        self.user, self.application_id = NS(id=BOT), APP
        self.guild, self.listeners, self.events = guild, {}, {}
        self.ready = False
        self.closed = False

    def add_listener(self, handler, name):
        self.listeners.setdefault(name, []).append(handler)

    def event(self, handler):
        self.events[handler.__name__] = handler
        return handler

    async def start(self, _token):
        self.ready = True
        await self.emit("on_ready")
        # Subsequent READY emissions in this fixture only exercise the plugin
        # listeners; core's initial READY already drove DiscordAdapter.connect.
        self.events.pop("on_ready", None)
        await asyncio.Event().wait()

    async def emit(self, name, *args):
        if name in self.events:
            await self.events[name](*args)
        for listener in self.listeners.get(name, []):
            await listener(*args)

    def is_ready(self):
        return self.ready

    def is_closed(self):
        return self.closed

    async def close(self):
        self.ready = False
        self.closed = True

    def get_guild(self, gid):
        return self.guild if gid == self.guild.id else None

    async def fetch_guild(self, gid, *, with_counts):
        assert not with_counts
        return self.get_guild(gid)


class TaskREST:
    """In-memory Discord through the real single-attempt HTTPS connector seam."""

    def __init__(self, directory):
        self.state = directory / TASK_STATE
        self.requests, self.posts = [], {}
        self.create_failure = None
        self.bad_starter = False
        self.ignore_patch = False
        self.lose_patch_receipt = False

    def connect(self, host, port, *, timeout):
        assert host == "discord.com" and port == 443 and timeout > 0
        conn = NS(close=lambda: None)

        def request(method, path, body, headers):
            assert headers["Authorization"] == "Bot fixture-not-a-real-discord-token"
            status, data = self.respond(method, path, json.loads(body) if body else None)
            payload = json.dumps(data).encode()
            conn.response = NS(status=status, read=lambda size: payload[:size])

        conn.request = request
        conn.getresponse = lambda: conn.response
        return conn

    def respond(self, method, path, payload):
        self.requests.append((method, path, deepcopy(payload)))
        if method == "POST":
            assert path == f"/api/v10/channels/{FORUM}/threads"
            # Intent reached disk before the actual HTTP write, not at receipt time.
            key = payload["name"].split()[-1]
            assert json.loads(self.state.read_text())["tasks"][key] is None
            if self.create_failure == "not_committed":
                return 502, {}
            tid = str(1000 + len(self.posts))
            channel = {"id": tid, "guild_id": str(GUILD), "parent_id": str(FORUM), "owner_id": str(BOT),
                       "type": 11, "name": payload["name"], "applied_tags": payload["applied_tags"],
                       "thread_metadata": {"archived": False, "locked": False}}
            starter = {"id": tid, "channel_id": tid, "author": {"id": str(BOT)}, **payload["message"]}
            self.posts[tid] = (channel, starter)
            if self.create_failure == "committed":
                return 502, {}
            return 201, {**channel, "message": starter}

        parts = path.split("/")
        assert parts[:4] == ["", "api", "v10", "channels"]
        tid = parts[4]
        if tid not in self.posts:
            return 404, {}
        channel, starter = self.posts[tid]
        if method == "PATCH" and parts[5:] == ["messages", tid]:
            # Starter-message edit (installing the Manage status controls).
            if not self.ignore_patch:
                starter.update(payload)
            return 200, starter
        if method == "PATCH":
            assert len(parts) == 5
            if not self.ignore_patch:
                channel["thread_metadata"]["archived"] = payload["archived"]
                if "applied_tags" in payload:
                    channel["applied_tags"] = payload["applied_tags"]
            if self.lose_patch_receipt:
                return 502, {}
            # The write receipt claims success even if the actual readback disagrees.
            return 200, {**channel, **payload}
        if parts[5:]:
            assert parts[5:] == ["messages", tid]
            return 200, {**starter, "author": {"id": "999"}} if self.bad_starter else starter
        return 200, channel

    def find(self, archived):
        return [NS(id=int(channel["id"]), parent_id=int(channel["parent_id"]),
                   owner_id=int(channel["owner_id"]), name=channel["name"])
                for channel, _ in self.posts.values() if channel["thread_metadata"]["archived"] == archived]

    def writes(self):
        return [request for request in self.requests if request[0] in {"POST", "PATCH"}]


@unittest.skipUnless(os.environ.get("DHM_TEST_NATIVE") == "1", "requires local Hermes and discord.py")
class RuntimeFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home, self.board_home = self.root / "profile", self.root / "board-home"
        self.directory = self.home / "plugin-data" / "discord-hermes-manager"
        self.directory.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "HERMES_HOME": str(self.home),
                                                   "HERMES_KANBAN_HOME": str(self.board_home)}, clear=False))
        home_token = set_hermes_home_override(self.home)
        self.addAsyncCleanup(self.reset_home, home_token)
        self.scope = {"schema_version": 1, "guild_id": str(GUILD), "bot_id": str(BOT),
                      "application_id": str(APP), "guild_owner_id": str(OWNER), "admin_role_id": str(ROLE),
                      "category_id": str(CATEGORY), "config_channel_id": str(CONFIG), "kanban_forum_id": str(FORUM)}
        dump(self.directory / "provisioned.json", self.scope)
        dump(self.directory / "provisioning.json", {
            **{field: self.scope[field] for field in ("schema_version", "guild_id", "bot_id", "application_id",
                                                       "guild_owner_id")}, "nonce": NONCE, "pending": None,
            "ids": {slot: self.scope[f"{slot}_id"] for slot in ("admin_role", "category", "config_channel",
                                                                  "kanban_forum")},
        })
        self.home.joinpath("config.yaml").write_text(
            'model: {default: secret-model-name, api_key: secret-config-token}\n'
            'fallback_providers: [{provider: openrouter, model: secret-fallback}]\n'
            'fallback_model: [{provider: openrouter, model: secret-fallback}, {provider: openai, model: distinct}]\n',
            encoding="utf-8",
        )
        self.role = Mock(spec=discord.Role)
        self.role.id, self.role.name = ROLE, "Hermes Manager " + NONCE
        self.role.managed, self.role.tags, self.role.permissions = False, None, discord.Permissions.none()
        self.guild = NS(id=GUILD, owner_id=OWNER, unavailable=False,
                        me=NS(id=BOT, guild_permissions=discord.Permissions.none()),
                        get_role=lambda rid: self.role if rid == ROLE else None)
        self.config = self.channel(CONFIG, "config_channel", "hermes-config", discord.ChannelType.text)
        self.forum = self.channel(FORUM, "kanban_forum", "kanban", discord.ChannelType.forum)
        self.category = self.channel(CATEGORY, "category", "Hermes", discord.ChannelType.category)
        self.guild.get_channel = {CONFIG: self.config, FORUM: self.forum, CATEGORY: self.category}.get
        self.guild.fetch_channel = AsyncMock(side_effect=self.guild.get_channel)
        self.guild.fetch_roles = AsyncMock(return_value=[self.role])
        self.guild.fetch_member = AsyncMock(side_effect=lambda uid: self.make_member(uid))
        self.rest = TaskREST(self.directory)
        self.guild.active_threads = AsyncMock(side_effect=lambda: self.rest.find(False))
        self.tag_ids = {name: 50 + i for i, name in enumerate(KANBAN_TAGS)}
        self.forum.available_tags = [NS(id=tid, name=name, moderated=False) for name, tid in self.tag_ids.items()]
        self.forum.archived_threads = self.archived_threads
        self.thread = Mock(spec=discord.Thread)
        self.thread.id, self.thread.guild, self.thread.parent_id = KANBAN_THREAD, self.guild, FORUM
        self.thread.type = discord.ChannelType.public_thread
        # The restart reconciler resolves the Kanban panel thread through the guild.
        self.guild.get_channel = {CONFIG: self.config, FORUM: self.forum, CATEGORY: self.category,
                                  KANBAN_THREAD: self.thread}.get
        self.config_message = self.message(CONFIG_MESSAGE, self.config)
        self.projects_message = self.message(PROJECTS_MESSAGE, self.config)
        self.extensions_message = self.message(EXTENSIONS_MESSAGE, self.config)
        self.execution_message = self.message(EXECUTION_MESSAGE, self.config)
        self.kanban_message = self.message(KANBAN_THREAD, self.thread)
        self.config_messages = {CONFIG_MESSAGE: self.config_message, PROJECTS_MESSAGE: self.projects_message,
                                EXTENSIONS_MESSAGE: self.extensions_message, EXECUTION_MESSAGE: self.execution_message}

        async def send_config(view=None, **kwargs):
            payload = serialized({"view": view, "allowed_mentions": kwargs["allowed_mentions"]})
            control = payload["components"][0]["components"][1]["components"][0]["custom_id"]
            return {"config": self.config_message, "projects": self.projects_message,
                    "extensions": self.extensions_message, "execution": self.execution_message}[control.split(":")[2]]

        self.config.send = AsyncMock(side_effect=send_config)
        self.fetch_fail_once = set()
        self.config.fetch_message = AsyncMock(side_effect=self._fetch_config_message)
        self.forum.create_thread = AsyncMock(return_value=NS(thread=self.thread, message=self.kanban_message))
        self.thread.fetch_message = AsyncMock(return_value=self.kanban_message)

    async def reset_home(self, token):
        reset_hermes_home_override(token)

    def _fetch_config_message(self, mid):
        # Simule une source réelle temporairement illisible (ex. message supprimé).
        if mid in self.fetch_fail_once:
            self.fetch_fail_once.discard(mid)
            raise KeyError(mid)
        return self.config_messages[mid]

    async def archived_threads(self, *, limit):
        self.assertIsNone(limit)
        for thread in self.rest.find(True):
            yield thread

    def channel(self, cid, slot, name, channel_type):
        access = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                             read_message_history=True, send_messages_in_threads=True)
        return NS(id=cid, guild=self.guild, category_id=CATEGORY, type=channel_type, name=name,
                  topic=f"[discord-hermes-manager:v1:{NONCE}:{slot}]",
                  overwrites={discord.Object(GUILD, type=discord.Role): discord.PermissionOverwrite(view_channel=False),
                              self.role: access, discord.Object(BOT, type=discord.User): access},
                  permissions_for=lambda member: access.pair()[0] | member.guild_permissions)

    def message(self, mid, channel):
        return NS(id=mid, channel=channel, author=NS(id=BOT), flags=discord.MessageFlags(components_v2=True))

    async def connect(self, *, extra=None):
        manager = PluginManager()
        manifest = PluginManifest(name="discord-hermes-manager", version="0.1.0", description="test")
        plugin.register(PluginContext(manifest=manifest, manager=manager))
        self.assertEqual(len(manager.get_platform_handler_factories("discord")), 1)
        client = FakeBot(self.guild)
        adapter = native.DiscordAdapter(PlatformConfig(enabled=True, token="fixture-not-a-real-discord-token",
                                                         extra=extra or {}))
        self.addAsyncCleanup(adapter.disconnect)
        adapter._slash_commands = False
        with (patch("hermes_cli.plugins.get_plugin_manager", return_value=manager),
              patch.object(native.commands, "Bot", return_value=client),
              patch.object(native.discord.opus, "is_loaded", return_value=True),
              patch.object(runtime, "DiscordAPI", side_effect=lambda token: DiscordAPI(token, connection=self.rest.connect)),
              patch.object(adapter, "_acquire_platform_lock", return_value=True),
              patch.object(adapter, "_resolve_allowed_usernames", new_callable=AsyncMock),
              patch.object(adapter, "_run_post_connect_initialization", new_callable=AsyncMock),
              patch.object(adapter, "_missed_message_backfill_enabled", return_value=False),
              patch.object(adapter, "_start_liveness_probe"),
              patch.object(adapter, "_mark_connected")):
            self.assertTrue(await adapter.connect())
            adapter.rewire_plugin_handlers()
        self.assertEqual(len(client.listeners["on_interaction"]), 1)
        return client

    async def wait_for_initial_mount(self):
        path = self.directory / "panels.json"
        async def completed():
            while not path.exists() or any(
                    json.loads(path.read_text())["panels"].get(surface) is None
                    for surface in ("kanban", "projects", "extensions", "execution")):
                await asyncio.sleep(0.005)
        await asyncio.wait_for(completed(), timeout=1)

    def make_member(self, user_id=100, has_role=True):
        member = Mock(spec=discord.Member)
        member.id, member.guild, member.bot, member.pending = user_id, self.guild, False, False
        member.guild_permissions = discord.Permissions.none() if has_role else discord.Permissions.all()
        member.is_timed_out.return_value = False
        member.roles = [self.role] if has_role else [NS(id=GUILD, permissions=discord.Permissions.all())]
        return member

    def build_event(self, action, msg, *, has_role=True, user_id=100, **overrides):
        member = self.make_member(user_id, has_role)
        response = NS(is_done=lambda: False, send_message=AsyncMock(), defer=AsyncMock(), send_modal=AsyncMock())
        event = dict(id=800, application_id=APP, guild_id=GUILD, channel=msg.channel,
                     channel_id=msg.channel.id, user=member, message=msg,
                     permissions=discord.Permissions(view_channel=True), response=response,
                     edit_original_response=AsyncMock(),
                     type=discord.InteractionType.component,
                     data={"custom_id": action, "component_type": 2})
        event.update(overrides)
        return NS(**event)

    async def click(self, client, action, msg, *, full=False, **overrides):
        event = self.build_event(action, msg, **overrides)
        response = event.response
        await client.emit("on_interaction", event)
        if response.defer.await_count:
            response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            response.send_message.assert_not_awaited()
            event.edit_original_response.assert_awaited_once()
            reply = event.edit_original_response.call_args.kwargs
        else:
            event.edit_original_response.assert_not_awaited()
            if response.send_message.call_args is None:
                return None
            response.send_message.assert_awaited_once()
            reply = response.send_message.call_args.kwargs
            self.assertTrue(reply["ephemeral"])
        payload = serialized(reply)
        self.assertEqual(payload["flags"], 1 << 15)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        return payload if full else rendered(reply)

    def bind_tasks(self, **overrides):
        dump(self.directory / "kanban-board.json", {"guild_id": str(GUILD), "forum_id": str(FORUM),
                                                    "board": BOARD, "sync_tasks": True, **overrides})

    def make_task(self, board=BOARD, **kwargs):
        if board != kb.DEFAULT_BOARD and not kb.board_exists(board):
            kb.create_board(board)
        with closing(connect_board(board=board)) as conn:
            return kb.create_task(conn, title="private title @everyone", body="secret-body with <@42>",
                                  board=board, **kwargs)

    def receipts(self):
        path = self.directory / TASK_STATE
        return json.loads(path.read_text())["tasks"] if path.exists() else {}


class StandalonePanelsTests(RuntimeFixture):
    def policy(self, role):
        dump(self.directory / "gateway-policy.json", {"schema_version": 1, "scope": self.scope,
             "op_role_id": str(role), "revision": "fixture", "ordinary_messages_requested": False})

    async def test_real_gateway_mounts_reconciles_and_restarts_without_native_adapter(self):
        import discord
        from plugins.platforms.discord import adapter as native
        from dhm_install.discord import ConnectionFactory, DiscordAPI as StandaloneAPI
        from dhm_install.standalone import Deployment, Gateway

        self.guild.me.guild_permissions = discord.Permissions(manage_threads=True)
        self.bind_tasks(manage_tasks=True)
        self.make_task()
        api = StandaloneAPI("fixture-not-a-real-discord-token", connection=cast(ConnectionFactory, self.rest.connect))
        service = Deployment(api, self.directory, str(GUILD))
        self.enterContext(patch.object(Gateway, "user", NS(id=BOT)))
        self.enterContext(patch.object(Gateway, "application_id", APP))
        self.enterContext(patch.object(Gateway, "get_guild", return_value=self.guild))
        self.enterContext(patch.object(Gateway, "fetch_guild", new=AsyncMock(return_value=self.guild)))

        def client():
            gateway = Gateway(service, panels_home=self.home)
            self.addAsyncCleanup(gateway.close)
            self.assertFalse(gateway.intents.message_content)
            return gateway

        with patch.object(native.DiscordAdapter, "connect", new=AsyncMock(side_effect=AssertionError("second bot"))) as adapter:
            first = client()
            self.policy(999)
            await first.on_ready()
            self.config.send.assert_not_awaited()
            self.policy(ROLE)
            await first.on_ready()
            self.assertEqual(self.config.send.await_count, 4)
            self.forum.create_thread.assert_awaited_once()
            self.assertEqual(len(self.receipts()), 1)
            click = self.build_event("dhm:v1:projects:list", self.projects_message, locale=discord.Locale.french)
            await first.on_interaction(cast(Any, click))
            self.assertTrue(click.response.send_message.call_args.kwargs["ephemeral"])
            self.assertIn("project", rendered(click.response.send_message.call_args.kwargs).lower())
            self.guild.fetch_member = AsyncMock(side_effect=lambda uid: self.make_member(uid, has_role=False))
            click = self.build_event("dhm:v1:projects:list", self.projects_message, locale=discord.Locale.french)
            await first.on_interaction(cast(Any, click))
            self.assertIn("OP non vérifié", rendered(click.response.send_message.call_args.kwargs))
            await first.close()
            await client().on_ready()
            self.assertEqual(self.config.send.await_count, 4)
            self.forum.create_thread.assert_awaited_once()
            self.assertEqual(len(self.receipts()), 1)
            adapter.assert_not_awaited()


class NativeRuntimeTests(RuntimeFixture):
    async def test_real_registration_connect_publish_and_restart(self):
        client = await self.connect()
        # Connect happens after first READY; mounting must not need a second READY.
        await self.wait_for_initial_mount()
        self.assertEqual(self.config.fetch_message.await_count, 4)
        self.config.fetch_message.assert_any_await(CONFIG_MESSAGE)
        self.config.fetch_message.assert_any_await(PROJECTS_MESSAGE)
        self.config.fetch_message.assert_any_await(EXTENSIONS_MESSAGE)
        self.config.fetch_message.assert_any_await(EXECUTION_MESSAGE)
        self.thread.fetch_message.assert_awaited_once_with(KANBAN_THREAD)
        posted = [serialized(call.kwargs) for call in self.config.send.call_args_list]
        posted.append(serialized(self.forum.create_thread.call_args.kwargs))
        controls = set()
        for payload in posted:
            self.assertTrue(payload["flags"] & (1 << 15))
            self.assertEqual(payload["allowed_mentions"], {"parse": []})
            container = payload["components"][0]
            self.assertEqual(container["type"], 17)
            controls.update(button["custom_id"] for button in container["components"][1]["components"])
        self.assertEqual(controls, {"dhm:v1:config:0", "dhm:v1:kanban:0", "dhm:v1:projects:list", "dhm:v1:projects:create",
                                    "dhm:v1:extensions:plugins", "dhm:v1:extensions:skills", "dhm:v1:execution:0"})
        await client.emit("on_ready")
        rebuilt = await self.connect()
        await rebuilt.emit("on_ready")
        self.assertEqual(self.config.send.await_count, 4)
        self.forum.create_thread.assert_awaited_once()
        summary = await self.click(rebuilt, "dhm:v1:config:0", self.config_message)
        self.assertIn("Main model configured: yes", summary)
        self.assertIn("fallback entries: 2", summary)
        self.assertNotIn("secret", summary)
        self.home.joinpath("config.yaml").write_text("{}\n", encoding="utf-8")
        self.assertIn("Main model configured: no", await self.click(rebuilt, "dhm:v1:config:0", self.config_message))
        self.assertIn("No active projects", await self.click(rebuilt, "dhm:v1:projects:list", self.projects_message))

    async def test_scope_role_and_canonical_message_are_required(self):
        client = await self.connect()
        await self.wait_for_initial_mount()
        unrelated = await self.click(client, "hermes:another-control", self.config_message)
        self.assertIsNone(unrelated)
        for msg, overrides in ((self.config_message, {"has_role": False}),
                               (self.config_message, {"guild_id": 999}),
                               (self.config_message, {"application_id": 999}),
                               (self.message(999, self.config), {}),
                               (self.config_message, {"permissions": discord.Permissions.none()}),
                               (self.config_message, {"channel_id": 999}),
                               (self.config_message, {"data": {"component_type": 2, "custom_id": "dhm:v1:stop:0"}})):
            self.assertIn("unavailable", await self.click(client, "dhm:v1:config:0", msg, **overrides))
        self.assertIn("unavailable", await self.click(client, "dhm:v1:kanban:0", self.config_message))
        self.thread.parent_id = 999
        self.assertIn("unavailable", await self.click(client, "dhm:v1:kanban:0", self.kanban_message))
        self.assertIn("unavailable", await self.click(client, "dhm:v1:projects:list", self.config_message))
        self.assertIn("unavailable", await self.click(client, "dhm:v1:projects:list", self.projects_message, has_role=False))
        self.assertIn("unavailable", await self.click(client, "dhm:v1:projects:list", self.message(999, self.config)))
        self.assertIn("No active projects", await self.click(client, "dhm:v1:projects:list", self.projects_message))
        self.config.overwrites.pop(self.role)
        self.assertIn("unavailable", await self.click(client, "dhm:v1:config:0", self.config_message))
        self.assertIn("unavailable", await self.click(client, "dhm:v1:projects:list", self.projects_message))

    async def test_board_is_native_explicit_redacted_and_live(self):
        client = await self.connect()
        await self.wait_for_initial_mount()
        action = "dhm:v1:kanban:0"
        self.assertIn("No data source", await self.click(client, action, self.kanban_message))
        dump(self.directory / "kanban-board.json", {"guild_id": str(GUILD), "forum_id": str(FORUM), "board": "default"})
        self.assertIn("No data source", await self.click(client, action, self.kanban_message))
        kb.create_board("private-project")
        with closing(connect_board(board="private-project")) as conn:
            kb.create_task(conn, title="private-title", body="private-body", triage=True, board="private-project")
        with closing(connect_board(board="default")) as conn:
            kb.create_task(conn, title="global-private", board="default")
        dump(self.directory / "kanban-board.json", {"guild_id": str(GUILD), "forum_id": str(FORUM), "board": "private-project"})
        summary = await self.click(client, action, self.kanban_message)
        self.assertIn("triage: 1", summary)
        self.assertNotIn("private", summary)
        self.assertNotIn("ready", summary)
        with closing(connect_board(board="private-project")) as conn:
            kb.create_task(conn, title="another private task", triage=True, board="private-project")
        self.assertIn("triage: 2", await self.click(client, action, self.kanban_message))

    async def test_publication_requires_provisioned_bot_and_private_audience(self):
        self.config.overwrites.pop(self.role)
        client = await self.connect()
        await client.emit("on_ready")
        self.config.send.assert_not_awaited()
        self.config.overwrites = self.channel(CONFIG, "config_channel", "hermes-config", discord.ChannelType.text).overwrites
        client.application_id = 999
        await client.emit("on_ready")
        self.config.send.assert_not_awaited()
        client.application_id = APP
        await client.emit("on_ready")
        self.assertEqual(self.config.send.await_count, 4)

    async def test_no_repost_on_ambiguous_or_invalid_publication(self):
        # Config POST returns an identity that cannot be verified; forum and projects still mount.
        self.config_messages[CONFIG_MESSAGE] = self.message(999, self.config)
        client = await self.connect()
        await self.wait_for_initial_mount()
        state = json.loads((self.directory / "panels.json").read_text())
        self.assertIsNone(state["panels"]["config"])
        self.assertEqual(state["panels"]["projects"]["message_id"], str(PROJECTS_MESSAGE))
        await client.emit("on_ready")
        self.assertEqual(self.config.send.await_count, 4)
        self.assertIn("unavailable", await self.click(client, "dhm:v1:config:0", self.config_message))
        self.assertIn("No active projects", await self.click(client, "dhm:v1:projects:list", self.projects_message))

    async def test_restart_reconciles_bindings_and_republishes_only_drifted_panel(self):
        client = await self.connect()
        await self.wait_for_initial_mount()
        self.assertEqual(self.config.send.await_count, 4)
        # Le message Projets devient illisible côté Discord : le lien enregistré diverge de la source réelle.
        self.fetch_fail_once.add(PROJECTS_MESSAGE)
        await client.emit("on_ready")  # redémarrage / second READY
        state = json.loads((self.directory / "panels.json").read_text())
        self.assertEqual(state["panels"]["projects"]["message_id"], str(PROJECTS_MESSAGE))
        self.assertEqual(state["panels"]["config"]["message_id"], str(CONFIG_MESSAGE))
        self.assertEqual(state["panels"]["execution"]["message_id"], str(EXECUTION_MESSAGE))
        self.assertEqual(state["panels"]["kanban"]["message_id"], str(KANBAN_THREAD))
        # Seul le panneau dérivé est republié ; aucun autre n'est reposé.
        self.assertEqual(self.config.send.await_count, 5)
        self.forum.create_thread.assert_awaited_once()
        self.assertIn("No active projects", await self.click(client, "dhm:v1:projects:list", self.projects_message))

    async def test_server_side_op_check_overrides_payload_role_claim(self):
        client = await self.connect()
        await self.wait_for_initial_mount()
        # Le payload de l'interaction prétend le rôle OP, mais le fetch frais auprès de
        # Discord ne le retourne pas : le serveur refuse sans effet.
        self.guild.fetch_member = AsyncMock(side_effect=lambda uid: self.make_member(uid, has_role=False))
        event = self.build_event("dhm:v1:config:0", self.config_message, has_role=True)
        await client.emit("on_interaction", event)
        self.assertIn("unavailable", rendered(event.response.send_message.call_args.kwargs))
        # Le rôle retiré dans les deux lectures est aussi refusé, en français cette fois.
        event = self.build_event("dhm:v1:config:0", self.config_message, has_role=False,
                                 locale=discord.Locale.french)
        await client.emit("on_interaction", event)
        self.assertIn("OP non vérifié", rendered(event.response.send_message.call_args.kwargs))

    async def test_execution_panel_reads_real_approvals_store_in_both_languages(self):
        from dhm_install.prompt_approvals import Decision, PromptApprovals, ReviewMessage, SourceMessage

        client = await self.connect()
        await self.wait_for_initial_mount()
        # Sans registre d'approbations : indisponible, jamais fabriqué.
        self.assertIn("No data source", await self.click(client, "dhm:v1:execution:0", self.execution_message))
        approvals = PromptApprovals(self.directory / "prompt-approvals.sqlite")
        now = 1_800_000_000
        audience = "ab" * 32
        src = SourceMessage(str(GUILD), "900", "901", "100")
        self.assertTrue(approvals.offer(src, "texte privé", review_channel="950", now=now,
                                        expires=now + 600, audience=audience, revision="r1"))
        review = ReviewMessage(str(GUILD), "950", "960")
        self.assertTrue(approvals.bind(src, review, now=now))
        self.assertIsNotNone(approvals.decide(review, Decision.REJECT, actor_id=str(OWNER),
                                              current_owner_id=str(OWNER), now=now, revision="r1"))
        summary = await self.click(client, "dhm:v1:execution:0", self.execution_message)
        self.assertIn("rejected: 1", summary)
        self.assertNotIn("texte privé", summary)
        self.assertNotIn("901", summary)
        event = self.build_event("dhm:v1:execution:0", self.execution_message, locale=discord.Locale.french)
        await client.emit("on_interaction", event)
        fr = rendered(event.response.send_message.call_args.kwargs)
        self.assertIn("Décisions d'exécution", fr)
        self.assertIn("refusé : 1", fr)

    def write_root(self):
        workspace = self.root / "workspaces"
        (workspace / "alpha").mkdir(parents=True, exist_ok=True)
        (workspace / "beta").mkdir(exist_ok=True)
        dump(self.directory / "project-root.json",
             {"guild_id": str(GUILD), "channel_id": str(CONFIG), "root": str(workspace)})
        return workspace

    async def open_create_form(self, client, **kwargs):
        event = self.build_event("dhm:v1:projects:create", self.projects_message, **kwargs)
        await client.emit("on_interaction", event)
        event.response.send_modal.assert_awaited_once()
        return event.response.send_modal.call_args.args[0].custom_id

    def submit_event(self, token, name, folder, **kwargs):
        return self.build_event(token, self.projects_message, type=discord.InteractionType.modal_submit,
                                data={"custom_id": token, "components": [
                                    {"type": 18, "component": {"type": 4, "custom_id": "name", "value": name}},
                                    {"type": 18, "component": {"type": 4, "custom_id": "folder", "value": folder}}]},
                                **kwargs)

    def submit_text(self, event):
        if event.response.defer.await_count:
            event.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            reply = event.edit_original_response.call_args.kwargs
        else:
            reply = event.response.send_message.call_args.kwargs
            self.assertTrue(reply["ephemeral"])
        return rendered(reply)

    async def test_projects_panel_create_verifies_store_and_replays_safely(self):
        from hermes_cli import projects_db
        workspace = self.write_root()
        client = await self.connect()
        await self.wait_for_initial_mount()
        self.assertIn("No active projects", await self.click(client, "dhm:v1:projects:list", self.projects_message))
        token = await self.open_create_form(client)
        self.assertTrue(token.startswith("dhm:v1:projects:submit:"))
        event = self.submit_event(token, "Alpha Project", "alpha")
        await client.emit("on_interaction", event)
        body = self.submit_text(event)
        self.assertIn("Created and verified", body)
        self.assertIn("Data only: no Discord forum rollout is enabled", body)
        pid = body.split("`")[1]
        self.assertRegex(pid, r"^p_[0-9a-f]{8}$")
        with projects_db.connect_closing(self.home / "projects.db") as conn:
            projects = projects_db.list_projects(conn)
        self.assertEqual([(p.id, p.slug, p.name, p.primary_path) for p in projects],
                         [(pid, "alpha", "Alpha Project", str(workspace / "alpha"))])
        self.assertEqual([(f.path, f.is_primary) for f in projects[0].folders], [(str(workspace / "alpha"), True)])
        self.assertIn("1 active", await self.click(client, "dhm:v1:projects:list", self.projects_message))
        # Replaying the consumed modal token changes nothing.
        replay = self.submit_event(token, "Alpha Project", "alpha")
        await client.emit("on_interaction", replay)
        self.assertIn("unavailable", self.submit_text(replay))
        # A fresh form for the same folder converges to the existing verified record.
        event = self.submit_event(await self.open_create_form(client), "Alpha Project", "alpha")
        await client.emit("on_interaction", event)
        body = self.submit_text(event)
        self.assertIn("Already registered and verified", body)
        self.assertIn(pid, body)
        # Invalid input and unknown folders are refused without writes.
        for name, folder in (("Bad", "../escape"), ("Bad", "a/b"), ("Bad\x00", "alpha"), ("Bad", "ghost")):
            event = self.submit_event(await self.open_create_form(client), name, folder)
            await client.emit("on_interaction", event)
            self.assertNotIn("verified", self.submit_text(event))
        # Role revocation denies the panel privately.
        event = self.submit_event(await self.open_create_form(client), "Other", "beta", has_role=False)
        await client.emit("on_interaction", event)
        self.assertIn("unavailable", self.submit_text(event))
        with projects_db.connect_closing(self.home / "projects.db") as conn:
            self.assertEqual(len(projects_db.list_projects(conn)), 1)

    async def test_projects_rollout_status_is_data_only_unless_provisioner_verified(self):
        from hermes_cli import projects_db
        self.write_root()
        client = await self.connect(extra={"project_forums": {"enabled": True, "guild_id": GUILD,
                                                              "category_id": CATEGORY}})
        await self.wait_for_initial_mount()
        event = self.submit_event(await self.open_create_form(client), "Alpha Project", "alpha")
        await client.emit("on_interaction", event)
        body = self.submit_text(event)
        self.assertIn("Created and verified", body)
        self.assertIn("If activated, the native provisioner can pick up eligible projects", body)
        self.assertNotIn("Data only", body)
        # An enabled provisioner outside the approved scope is reported as data-only, never claimed.
        client2 = await self.connect(extra={"project_forums": {"enabled": True, "guild_id": 999,
                                                               "category_id": CATEGORY}})
        event = self.submit_event(await self.open_create_form(client2), "Beta Project", "beta")
        await client2.emit("on_interaction", event)
        body = self.submit_text(event)
        self.assertIn("Created and verified", body)
        self.assertIn("Data only", body)
        with projects_db.connect_closing(self.home / "projects.db") as conn:
            self.assertEqual([p.slug for p in projects_db.list_projects(conn)], ["alpha", "beta"])

    async def test_task_cards_sync_on_startup_and_poll_with_native_status(self):
        self.guild.me.guild_permissions = discord.Permissions(manage_threads=True)
        self.bind_tasks()
        main = self.make_task()
        other = self.make_task(triage=True)
        self.make_task(kb.DEFAULT_BOARD, triage=True)
        self.make_task("unapproved", triage=True)
        kb.set_current_board("unapproved")
        with patch.object(runtime, "KANBAN_SYNC_SECONDS", 0.03):
            client = await self.connect()

            async def wait_for(predicate):
                async with asyncio.timeout(3):
                    while not predicate():
                        await asyncio.sleep(0.005)

            # Initial sync starts on connect, without another READY event.
            await wait_for(lambda: len(self.receipts()) == 2 and all(self.receipts().values()))
            posts = self.rest.writes()
            self.assertEqual([method for method, _, _ in posts], ["POST", "POST"])
            self.assertEqual({tuple(payload["applied_tags"]) for _, _, payload in posts},
                             {(str(self.tag_ids["ready"]),), (str(self.tag_ids["triage"]),)})
            for _, _, payload in posts:
                self.assertRegex(payload["name"], r"^Hermes task · [0-9a-f]{32}$")
                self.assertEqual(payload["message"]["flags"], 1 << 15)
                self.assertEqual(payload["message"]["allowed_mentions"], {"parse": []})
                for private in (main, other, BOARD, "private title", "secret-body", "@everyone", "<@42>"):
                    self.assertNotIn(private, json.dumps(payload))
            key, before = next((key, row) for key, row in self.receipts().items() if row["status"] == "ready")
            tid = before["thread_id"]
            self.assertIn(("GET", f"/api/v10/channels/{tid}/messages/{tid}", None), self.rest.requests)
            with closing(connect_board(board=BOARD)) as conn:
                self.assertTrue(kb.block_task(conn, main, reason="secret reason"))
            # No fake gateway READY was emitted; the actual polling lifecycle sees the commit.
            await wait_for(lambda: self.receipts()[key]["status"] == "blocked")
            self.assertEqual(self.receipts()[key]["thread_id"], tid)
            self.assertEqual(self.rest.posts[tid][0]["applied_tags"], [str(self.tag_ids["blocked"])])
            with closing(connect_board(board=BOARD)) as conn:
                self.assertTrue(kb.archive_task(conn, main))
            await wait_for(lambda: self.receipts()[key]["status"] == "archived")
            self.assertTrue(self.rest.posts[tid][0]["thread_metadata"]["archived"])
            await client.emit("on_ready")
            self.assertEqual([m for m, _, _ in self.rest.writes()], ["POST", "POST", "PATCH", "PATCH"])

    async def test_task_sync_denies_unapproved_board_and_permission_drift(self):
        self.guild.me.guild_permissions = discord.Permissions(manage_threads=True)
        main = self.make_task()
        self.make_task(kb.DEFAULT_BOARD)
        self.make_task("not-approved")
        self.bind_tasks(sync_tasks=False)
        client = await self.connect()
        await client.emit("on_ready")
        self.assertEqual(self.rest.requests, [])
        for overrides in ({"board": "default"}, {"forum_id": "998"}, {"guild_id": "999"}, {"board": "missing"}):
            self.bind_tasks(**overrides)
            await client.emit("on_ready")
            self.assertEqual(self.rest.requests, [])
        self.bind_tasks()
        await client.emit("on_ready")
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual(len(self.rest.writes()), 1)
        self.bind_tasks(board="not-approved")  # No automatic rebind of a used forum.
        await client.emit("on_ready")
        self.assertEqual(len(self.rest.writes()), 1)
        self.bind_tasks()
        with closing(connect_board(board=BOARD)) as conn:
            self.assertTrue(kb.block_task(conn, main, reason="private"))
        # A changed private ACL and loss of a required effective permission both stop task writes.
        exact = self.forum.overwrites.copy()
        self.forum.overwrites.pop(self.role)
        await client.emit("on_ready")
        self.assertEqual(len(self.rest.writes()), 1)
        self.forum.overwrites = exact
        self.guild.me.guild_permissions = discord.Permissions.none()
        await client.emit("on_ready")
        self.assertEqual(len(self.rest.writes()), 1)
        self.guild.me.guild_permissions = discord.Permissions(manage_threads=True)
        self.forum.available_tags[0].moderated = True
        await client.emit("on_ready")
        self.assertEqual(len(self.rest.writes()), 1)
        self.forum.available_tags[0].moderated = False
        self.rest.ignore_patch = True
        await client.emit("on_resumed")
        self.assertEqual(len(self.rest.writes()), 2)
        self.assertEqual(next(iter(self.receipts().values()))["status"], "ready")
        self.rest.ignore_patch = False
        await client.emit("on_ready")
        self.assertEqual(next(iter(self.receipts().values()))["status"], "blocked")
        self.assertEqual([m for m, _, _ in self.rest.writes()], ["POST", "PATCH", "PATCH"])

        # If a PATCH commits but its receipt is lost, a native reversion to the
        # last confirmed status must still trigger a fresh observation.
        self.rest.lose_patch_receipt = True
        with closing(connect_board(board=BOARD)) as conn:
            self.assertTrue(kb.unblock_task(conn, main))
        await client.emit("on_ready")
        receipt = next(iter(self.receipts().values()))
        self.assertEqual(receipt["status"], "blocked")
        self.assertTrue(receipt["needs_readback"])
        remote = self.rest.posts[receipt["thread_id"]][0]
        self.assertEqual(remote["applied_tags"], [str(self.tag_ids["ready"])])
        self.rest.lose_patch_receipt = False
        with closing(connect_board(board=BOARD)) as conn:
            self.assertTrue(kb.block_task(conn, main, reason="private", kind="needs_input"))
            self.assertEqual(kb.get_task(conn, main).status, "blocked")
        await client.emit("on_ready")
        self.assertEqual(remote["applied_tags"], [str(self.tag_ids["blocked"])])
        self.assertNotIn("needs_readback", next(iter(self.receipts().values())))

    async def test_task_create_ambiguous_never_retries_and_recovers_verified_archived_post(self):
        self.guild.me.guild_permissions = discord.Permissions(manage_threads=True)
        self.bind_tasks()
        task = self.make_task()
        self.rest.create_failure = "not_committed"
        client = await self.connect()
        await client.emit("on_ready")
        self.assertEqual(len(self.rest.writes()), 1)
        self.assertEqual(list(self.receipts().values()), [None])
        await client.emit("on_disconnect")
        self.rest.create_failure = "committed"
        self.make_task(triage=True)
        rebuilt = await self.connect()
        await rebuilt.emit("on_ready")
        self.assertEqual([m for m, _, _ in self.rest.writes()], ["POST", "POST"])
        self.assertEqual(list(self.receipts().values()), [None, None])
        tid = next(iter(self.rest.posts))
        self.rest.posts[tid][0]["thread_metadata"]["archived"] = True
        self.rest.bad_starter = True
        await rebuilt.emit("on_ready")
        self.assertEqual(list(self.receipts().values()), [None, None])
        self.rest.bad_starter = False
        await rebuilt.emit("on_resumed")
        self.assertEqual(len(self.rest.writes()), 2)
        receipts = [r for r in self.receipts().values() if r]
        self.assertEqual(receipts, [{"thread_id": tid, "status": "triage", "tag_id": str(self.tag_ids["triage"])}])
        with closing(connect_board(board=BOARD)) as conn:
            self.assertEqual(kb.get_task(conn, task).status, "ready")


class NativeKanbanControlsTests(RuntimeFixture):
    async def wait_for(self, predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.005)

    async def setup_synced_post(self, *, manage=True):
        self.guild.me.guild_permissions = discord.Permissions(manage_threads=True)
        self.bind_tasks(manage_tasks=manage)
        task = self.make_task()
        client = await self.connect()
        await self.wait_for(lambda: len(self.receipts()) == 1 and all(self.receipts().values()))
        return client, task, next(iter(self.receipts().values()))

    def task_thread(self, tid):
        thread = Mock(spec=discord.Thread)
        thread.id, thread.guild, thread.parent_id = int(tid), self.guild, FORUM
        thread.type = discord.ChannelType.public_thread
        return thread

    def task_message(self, tid, *, ephemeral=False, mid=None):
        flags = discord.MessageFlags(components_v2=True, ephemeral=ephemeral)
        return NS(id=int(tid) if mid is None else mid, channel=self.task_thread(tid), author=NS(id=BOT), flags=flags)

    def manage_click(self, client, tid, *, interaction_id, message_id=CONFIRM_MESSAGE, **kwargs):
        return self.click(client, MANAGE_TASK, self.task_message(tid), full=True, id=interaction_id,
                          edit_original_response=AsyncMock(return_value=NS(id=message_id)), **kwargs)

    def confirm_click(self, client, custom, tid, *, interaction_id, message_id=CONFIRM_MESSAGE, **kwargs):
        return self.click(client, custom, self.task_message(tid, ephemeral=True, mid=message_id),
                          id=interaction_id, **kwargs)

    @staticmethod
    def text_of(payload):
        return payload["components"][0]["components"][0]["content"]

    @staticmethod
    def confirm_custom(payload):
        return payload["components"][0]["components"][1]["components"][0]["custom_id"]

    async def test_task_controls_block_unblock_readback_and_tag_sync(self):
        with patch.object(runtime, "KANBAN_SYNC_SECONDS", 0.03):
            client, task, receipt = await self.setup_synced_post()
            self.assertTrue(receipt.get("controls"))
            tid = receipt["thread_id"]
            starter = self.rest.posts[tid][1]
            self.assertEqual(starter["components"][0]["components"][1]["components"][0]["custom_id"], MANAGE_TASK)
            # Manage status -> ephemeral Components V2 confirmation.
            payload = await self.manage_click(client, tid, interaction_id=801)
            self.assertIn("Current status: **ready**", self.text_of(payload))
            confirm = self.confirm_custom(payload)
            self.assertTrue(confirm.startswith(CONFIRM))
            # Confirm -> bounded native transition, read back from the committed DB.
            out = await self.confirm_click(client, confirm, tid, interaction_id=802)
            self.assertIn("Confirmed in Hermes: **blocked**", out)
            with closing(connect_board(board=BOARD)) as conn:
                self.assertEqual(kb.get_task(conn, task).status, "blocked")
            # The one-way sync mirrors the new native status onto the forum tag.
            await self.wait_for(lambda: self.rest.posts[tid][0]["applied_tags"] == [str(self.tag_ids["blocked"])])
            await self.wait_for(lambda: next(iter(self.receipts().values()))["status"] == "blocked")
            # And back: blocked -> ready through the same flow.
            payload = await self.manage_click(client, tid, interaction_id=803, message_id=CONFIRM_MESSAGE + 1)
            self.assertIn("Current status: **blocked**", self.text_of(payload))
            out = await self.confirm_click(client, self.confirm_custom(payload), tid,
                                           interaction_id=804, message_id=CONFIRM_MESSAGE + 1)
            self.assertIn("Confirmed in Hermes: **ready**", out)
            with closing(connect_board(board=BOARD)) as conn:
                self.assertEqual(kb.get_task(conn, task).status, "ready")
            await self.wait_for(lambda: self.rest.posts[tid][0]["applied_tags"] == [str(self.tag_ids["ready"])])

    async def test_task_controls_deny_stale_replay_and_role_drift(self):
        with patch.object(runtime, "KANBAN_SYNC_SECONDS", 9999):
            client, task, receipt = await self.setup_synced_post()
            tid = receipt["thread_id"]
            # No configured role on the interaction itself: denied.
            payload = await self.manage_click(client, tid, interaction_id=811, has_role=False)
            self.assertIn("unavailable", self.text_of(payload))
            # Role revoked after the interaction snapshot: the fresh read denies it too.
            self.guild.fetch_member = AsyncMock(return_value=self.make_member(100, has_role=False))
            payload = await self.manage_click(client, tid, interaction_id=812)
            self.assertIn("unavailable", self.text_of(payload))
            self.guild.fetch_member = AsyncMock(side_effect=lambda uid: self.make_member(uid))
            # A native change between Manage and Confirm makes the confirmation stale.
            payload = await self.manage_click(client, tid, interaction_id=813)
            confirm = self.confirm_custom(payload)
            with closing(connect_board(board=BOARD)) as conn:
                self.assertTrue(kb.block_task(conn, task, kind="needs_input"))
            out = await self.confirm_click(client, confirm, tid, interaction_id=814)
            self.assertIn("changed", out)
            with closing(connect_board(board=BOARD)) as conn:
                self.assertEqual(kb.get_task(conn, task).status, "blocked")
                self.assertEqual(len([e for e in kb.list_events(conn, task) if e.kind == "blocked"]), 1)
            # Replaying the same interaction is refused and mutates nothing more.
            out = await self.confirm_click(client, confirm, tid, interaction_id=814)
            self.assertIn("expired", out)
            with closing(connect_board(board=BOARD)) as conn:
                self.assertEqual(len([e for e in kb.list_events(conn, task) if e.kind == "blocked"]), 1)
            # The durable ledger refuses a repeated interaction id outright.
            ledger = self.directory / LEDGER
            self.assertFalse(reserve(ledger, "814"))  # the stale attempt already reserved it durably
            self.assertTrue(reserve(ledger, "999"))
            self.assertFalse(reserve(ledger, "999"))

    async def test_task_controls_require_manage_opt_in_and_install_on_existing_post(self):
        with patch.object(runtime, "KANBAN_SYNC_SECONDS", 9999):
            # Without manage_tasks the post syncs read-only and carries no controls.
            client, task, receipt = await self.setup_synced_post(manage=False)
            self.assertNotIn("controls", receipt)
            tid = receipt["thread_id"]
            self.assertEqual(len(self.rest.posts[tid][1]["components"][0]["components"]), 1)
            payload = await self.manage_click(client, tid, interaction_id=821)
            self.assertIn("unavailable", self.text_of(payload))
            # Opting in installs the controls on the existing post at the next sync.
            self.bind_tasks(manage_tasks=True)
            await client.emit("on_ready")
            await self.wait_for(lambda: next(iter(self.receipts().values())).get("controls") is True)
            self.assertEqual(len(self.rest.posts[tid][1]["components"][0]["components"]), 2)
            self.assertIn(("PATCH", f"/api/v10/channels/{tid}/messages/{tid}"),
                          [(m, p) for m, p, _ in self.rest.requests])
            payload = await self.manage_click(client, tid, interaction_id=822)
            self.assertIn("Current status: **ready**", self.text_of(payload))