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


GUILD, BOT, APP, OWNER, ROLE, CATEGORY, CONFIG, FORUM = range(10, 18)
CONFIG_MESSAGE, KANBAN_THREAD = 30, 31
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
        return False

    def get_guild(self, gid):
        return self.guild if gid == self.guild.id else None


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
        self.guild.get_channel = {CONFIG: self.config, FORUM: self.forum}.get
        self.guild.fetch_channel = AsyncMock(side_effect=self.guild.get_channel)
        self.rest = TaskREST(self.directory)
        self.guild.active_threads = AsyncMock(side_effect=lambda: self.rest.find(False))
        self.tag_ids = {name: 50 + i for i, name in enumerate(KANBAN_TAGS)}
        self.forum.available_tags = [NS(id=tid, name=name, moderated=False) for name, tid in self.tag_ids.items()]
        self.forum.archived_threads = self.archived_threads
        self.thread = Mock(spec=discord.Thread)
        self.thread.id, self.thread.guild, self.thread.parent_id = KANBAN_THREAD, self.guild, FORUM
        self.thread.type = discord.ChannelType.public_thread
        self.config_message = self.message(CONFIG_MESSAGE, self.config)
        self.kanban_message = self.message(KANBAN_THREAD, self.thread)
        self.config.send = AsyncMock(return_value=self.config_message)
        self.config.fetch_message = AsyncMock(return_value=self.config_message)
        self.forum.create_thread = AsyncMock(return_value=NS(thread=self.thread, message=self.kanban_message))
        self.thread.fetch_message = AsyncMock(return_value=self.kanban_message)

    async def reset_home(self, token):
        reset_hermes_home_override(token)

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

    async def connect(self):
        manager = PluginManager()
        manifest = PluginManifest(name="discord-hermes-manager", version="0.1.0", description="test")
        plugin.register(PluginContext(manifest=manifest, manager=manager))
        self.assertEqual(len(manager.get_platform_handler_factories("discord")), 1)
        client = FakeBot(self.guild)
        adapter = native.DiscordAdapter(PlatformConfig(enabled=True, token="fixture-not-a-real-discord-token", extra={}))
        self.addAsyncCleanup(adapter._cancel_bot_task)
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
            while not path.exists() or not json.loads(path.read_text())["panels"].get("kanban"):
                await asyncio.sleep(0.005)
        await asyncio.wait_for(completed(), timeout=1)

    async def click(self, client, action, msg, *, has_role=True, user_id=100, full=False, **overrides):
        member = Mock(spec=discord.Member)
        member.id, member.guild, member.bot, member.pending = user_id, self.guild, False, False
        member.is_timed_out.return_value = False
        member.roles = [self.role] if has_role else [NS(id=GUILD, permissions=discord.Permissions.all())]
        response = NS(is_done=lambda: False, send_message=AsyncMock(), defer=AsyncMock())
        edit_original_response = AsyncMock()
        event = dict(id=800, application_id=APP, guild_id=GUILD, channel=msg.channel,
                     channel_id=msg.channel.id, user=member, message=msg,
                     permissions=discord.Permissions(view_channel=True), response=response,
                     edit_original_response=edit_original_response,
                     type=discord.InteractionType.component,
                     data={"custom_id": action, "component_type": 2})
        event.update(overrides)
        await client.emit("on_interaction", NS(**event))
        if response.defer.await_count:
            response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            response.send_message.assert_not_awaited()
            edit_original_response.assert_awaited_once()
            reply = edit_original_response.call_args.kwargs
        else:
            edit_original_response.assert_not_awaited()
            if response.send_message.call_args is None:
                return None
            response.send_message.assert_awaited_once()
            reply = response.send_message.call_args.kwargs
            self.assertTrue(reply["ephemeral"])
        payload = serialized(reply)
        self.assertEqual(payload["flags"], 1 << 15)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        return payload if full else rendered(reply)


class NativeRuntimeTests(RuntimeFixture):
    async def test_real_registration_connect_publish_and_restart(self):
        client = await self.connect()
        # Connect happens after first READY; mounting must not need a second READY.
        await self.wait_for_initial_mount()
        self.config.fetch_message.assert_awaited_once_with(CONFIG_MESSAGE)
        self.thread.fetch_message.assert_awaited_once_with(KANBAN_THREAD)
        for post, control in ((self.config.send, "dhm:v1:config:0"),
                              (self.forum.create_thread, "dhm:v1:kanban:0")):
            payload = serialized(post.call_args.kwargs)
            self.assertTrue(payload["flags"] & (1 << 15))
            self.assertEqual(payload["allowed_mentions"], {"parse": []})
            container = payload["components"][0]
            self.assertEqual(container["type"], 17)
            self.assertEqual(container["components"][1]["components"][0]["custom_id"], control)
        await client.emit("on_ready")
        rebuilt = await self.connect()
        await rebuilt.emit("on_ready")
        self.config.send.assert_awaited_once()
        self.forum.create_thread.assert_awaited_once()
        summary = await self.click(rebuilt, "dhm:v1:config:0", self.config_message)
        self.assertIn("Main model configured: yes", summary)
        self.assertIn("fallback entries: 2", summary)
        self.assertNotIn("secret", summary)
        self.home.joinpath("config.yaml").write_text("{}\n", encoding="utf-8")
        self.assertIn("Main model configured: no", await self.click(rebuilt, "dhm:v1:config:0", self.config_message))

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
        self.config.overwrites.pop(self.role)
        self.assertIn("unavailable", await self.click(client, "dhm:v1:config:0", self.config_message))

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
        await self.wait_for_initial_mount()
        self.config.send.assert_not_awaited()
        self.config.overwrites = self.channel(CONFIG, "config_channel", "hermes-config", discord.ChannelType.text).overwrites
        client.application_id = 999
        await client.emit("on_ready")
        self.config.send.assert_not_awaited()
        client.application_id = APP
        await client.emit("on_ready")
        self.config.send.assert_awaited_once()

    async def test_no_repost_on_ambiguous_or_invalid_publication(self):
        # Config POST returns an identity that cannot be verified; forum still mounts.
        self.config.fetch_message.return_value = self.message(999, self.config)
        client = await self.connect()
        await self.wait_for_initial_mount()
        state = json.loads((self.directory / "panels.json").read_text())
        self.assertIsNone(state["panels"]["config"])
        await client.emit("on_ready")
        self.config.send.assert_awaited_once()
        self.assertIn("unavailable", await self.click(client, "dhm:v1:config:0", self.config_message))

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
