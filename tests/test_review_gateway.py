import asyncio
from importlib.util import find_spec
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace as NS
from typing import Any, TYPE_CHECKING, cast
import unittest
from unittest.mock import AsyncMock, Mock, patch

HAS_DISCORD = find_spec("discord") is not None
if TYPE_CHECKING or HAS_DISCORD:
    import discord
    from dhm_install.standalone import Gateway
    from dhm_install.review_gateway import NATIVE_PREFIX, PREFIX
    from dhm_install.native_reply import native_loopback

from dhm_install.prompt_approvals import Decision, Grant, ReviewMessage, SourceMessage


@unittest.skipUnless(HAS_DISCORD, "requires the standalone Discord SDK")
class ReviewGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.op = NS(id=15, managed=False, is_default=lambda: False)
        self.scope = {"guild_id": "10", "guild_owner_id": "11", "bot_id": "12", "category_id": "20",
                      "config_channel_id": "21", "kanban_forum_id": "22"}
        self.settings = {"scope": self.scope, "op_role_id": "15", "ordinary_messages_requested": True, "revision": "first",
                         "entire_guild": False}
        self.acl = [{"id": "10", "type": 0, "allow": "0", "deny": "1024"},
                    {"id": "12", "type": 1, "allow": "1024", "deny": "0"}]
        self.raw_roles = [{"id": "10", "permissions": "1024", "managed": False},
                          {"id": "15", "permissions": "0", "managed": False},
                          {"id": "17", "permissions": "8", "managed": False}]
        self.raw_members = [{"user": {"id": mid}, "roles": []} for mid in ("11", "12", "16")]
        self.raw_source = {"id": "24", "guild_id": "10", "type": 0, "parent_id": "20", "permission_overwrites": []}
        api = self.api = Mock()
        api.request.side_effect = lambda method, path: {
            "/channels/23": {"id": "23", "guild_id": "10", "type": 0, "permission_overwrites": self.acl},
            "/channels/24": self.raw_source,
            "/guilds/10": {"id": "10", "owner_id": "11", "roles": self.raw_roles},
            "/guilds/10/members?limit=1000": self.raw_members,
        }[path]
        service: Any = NS(directory=directory, guild_id="10", api=api, current=lambda: self.settings,
                          policy_lock=asyncio.Lock())
        self.gateway = Gateway(service, review_channel_id="23")
        self.addAsyncCleanup(self.gateway.close)
        self.enterContext(patch.object(Gateway, "user", NS(id=12)))
        self.card = NS(id=60, author=NS(id=12), channel=NS(id=23))
        self.review_channel = NS(send=AsyncMock(return_value=self.card), fetch_message=AsyncMock(return_value=self.card))
        self.enterContext(patch.object(self.gateway, "get_partial_messageable", return_value=self.review_channel))

        role_lookup = lambda role_id: self.op if role_id == 15 else None
        self.guild = NS(id=10, owner_id=11, get_role=role_lookup)
        author = Mock(spec=discord.Member, bot=False, roles=[], id=16)
        channel = Mock(spec=discord.TextChannel, id=24, category_id=20)
        self.msg: Any = NS(id=50, guild=self.guild, author=author, channel=channel,
                           webhook_id=None, edited_at=None, content="must not appear on the card")
        self.fetch = AsyncMock(side_effect=lambda _: self.msg)
        channel.fetch_message = self.fetch
        self.enterContext(patch.object(self.gateway, "fetch_channel", new=AsyncMock(return_value=channel)))
        self.fresh_guild = NS(id=10, owner_id=11, get_role=role_lookup, fetch_member=AsyncMock(return_value=author))
        self.enterContext(patch.object(self.gateway, "fetch_guild", new=AsyncMock(
            return_value=self.fresh_guild)))
        assert self.gateway.review is not None
        self.queue = self.gateway.review.queue

    def click(self, choice, *, user=11, channel=23) -> Any:
        return NS(type=discord.InteractionType.component,
                  data={"component_type": 2, "custom_id": PREFIX + choice.value},
                  guild_id=10, channel_id=channel, message=self.card, user=NS(id=user),
                  locale=discord.Locale.french, response=AsyncMock(), edit_original_response=AsyncMock())

    async def test_sdk_event_posts_one_card_and_owner_can_review_it(self):
        await self.gateway.on_message(self.msg)
        await self.gateway.on_message(self.msg)
        self.review_channel.send.assert_awaited_once()
        self.review_channel.fetch_message.assert_awaited_once_with(self.card.id)
        post = self.review_channel.send.call_args
        self.assertIn("/10/24/50", post.args[0])
        self.assertNotIn(self.msg.content, post.args[0])
        labels = [button.label for button in post.kwargs["view"].children]
        self.assertEqual(len(labels), 3)
        denied = self.click(Decision.APPROVE_EXECUTION, user=16)
        await self.gateway.on_interaction(denied)
        self.assertIn("refusé", denied.edit_original_response.call_args.kwargs["content"])
        approved = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(approved)
        self.assertIn("Aucun envoi", approved.edit_original_response.call_args.kwargs["content"])
        replay = self.click(Decision.APPROVE_EXECUTION)
        await self.gateway.on_interaction(replay)
        self.assertIn("refusé", replay.edit_original_response.call_args.kwargs["content"])
        source = SourceMessage("10", "24", "50", "16")
        assert self.gateway.review is not None
        audience = await self.gateway.review.audience(source, self.settings)
        self.assertIsNone(self.queue.claim(source, self.msg.content, now=int(time.time()), revision="first", audience="wrong"))
        self.assertIs(self.queue.claim(source, self.msg.content, now=int(time.time()), revision="first",
                                       audience=audience), Grant.REPLY_ONLY)

    async def test_source_edit_and_policy_cycle_block_previous_card(self):
        await self.gateway.on_message(self.msg)
        original = self.msg.content
        self.msg.content = "changed content"
        click = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(click)
        self.assertIn("refusé", click.edit_original_response.call_args.kwargs["content"])
        self.fetch.assert_awaited_once_with(self.msg.id)
        self.msg.content = original
        self.settings["ordinary_messages_requested"] = False
        self.settings["revision"] = "disabled"
        self.settings["ordinary_messages_requested"] = True
        self.settings["revision"] = "second"
        click = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(click)
        self.assertIn("refusé", click.edit_original_response.call_args.kwargs["content"])
        self.fetch.assert_awaited_once()

    async def test_edit_returning_to_same_text_is_not_eligible(self):
        await self.gateway.on_message(self.msg)
        self.msg.edited_at = discord.utils.utcnow()
        click = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(click)
        self.assertIn("refusé", click.edit_original_response.call_args.kwargs["content"])

    async def test_raw_edit_revokes_a_grant_and_metadata_only_updates_do_not(self):
        await self.gateway.on_message(self.msg)
        await self.gateway.on_raw_message_edit(discord.RawMessageUpdateEvent(cast(Any, {"embeds": []}), self.msg))
        await self.gateway.on_interaction(self.click(Decision.APPROVE_REPLY))
        self.fetch.assert_awaited_once()
        await self.gateway.on_raw_message_edit(discord.RawMessageUpdateEvent(
            cast(Any, {"edited_timestamp": "2026-01-01T00:00:00Z"}), self.msg))
        source = SourceMessage("10", "24", "50", "16")
        assert self.gateway.review is not None
        audience = await self.gateway.review.audience(source, self.settings)
        self.assertIsNone(self.queue.claim(source, self.msg.content, now=int(time.time()), revision="first", audience=audience))

    async def test_bulk_delete_invalidates_only_matching_sources_and_blocks_redelivery(self):
        await self.gateway.on_message(self.msg)
        await self.gateway.on_raw_message_delete(discord.RawMessageDeleteEvent(
            {"guild_id": "99", "channel_id": "24", "id": "50"}))
        card = ReviewMessage("10", "23", "60")
        self.assertIsNotNone(self.queue.source_for(card, now=int(time.time()), revision="first"))
        await self.gateway.on_raw_bulk_message_delete(discord.RawBulkMessageDeleteEvent(
            {"guild_id": "10", "channel_id": "24", "ids": ["50", "51"]}))
        self.assertIsNone(self.queue.source_for(card, now=int(time.time()), revision="first"))
        await self.gateway.on_message(self.msg)
        self.review_channel.send.assert_awaited_once()

    async def test_fresh_missing_role_prevents_decision_even_if_cache_still_has_role(self):
        await self.gateway.on_message(self.msg)
        self.fresh_guild.get_role = lambda _: None
        click = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(click)
        self.assertIn("refusé", click.edit_original_response.call_args.kwargs["content"])

    async def purge_preview(self, member: Any = None, *, actor=11):
        command = self.gateway.tree.get_command("purge-reviews", guild=self.gateway.target)
        assert isinstance(command, discord.app_commands.Command)
        interaction = self.click(Decision.REJECT, user=actor)
        await command.callback(interaction, member)
        return interaction.edit_original_response.call_args.kwargs.get("view")

    async def test_purge_confirmation_member_is_scoped_and_server_revokes_the_rest(self):
        await self.gateway.on_message(self.msg)
        other = SourceMessage("10", "24", "51", "99")
        now = int(time.time())
        self.assertTrue(self.queue.offer(other, "synthetic", review_channel="23", now=now, expires=now + 60,
                                         revision="first", audience="a" * 64))
        self.assertIsNone(await self.purge_preview(actor=16))
        self.assertIsNone(await self.purge_preview(" 16"))
        cancelled = await self.purge_preview("16")
        await cancelled.children[1].callback(self.click(Decision.REJECT))
        view = await self.purge_preview("16")
        denied = self.click(Decision.REJECT, user=99)
        await view.children[0].callback(denied)
        denied.response.send_message.assert_awaited_once()
        confirmed = self.click(Decision.REJECT)
        await view.children[0].callback(confirmed)
        self.assertIn("révoquées", confirmed.edit_original_response.call_args.kwargs["content"])
        replay = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(replay)
        self.fetch.assert_not_awaited()
        other_card = ReviewMessage("10", "23", "61")
        self.assertTrue(self.queue.bind(other, other_card, now=now))
        self.assertEqual(self.queue.source_for(other_card, now=now, revision="first"), other)
        all_requests = await self.purge_preview()
        await all_requests.children[0].callback(self.click(Decision.REJECT))
        self.assertIsNone(self.queue.source_for(other_card, now=now, revision="first"))

    async def test_purge_checks_owner_again_at_confirmation(self):
        view = await self.purge_preview()
        self.fresh_guild.owner_id = 90
        confirmed = self.click(Decision.REJECT)
        await view.children[0].callback(confirmed)
        self.assertIn("refusé", confirmed.edit_original_response.call_args.kwargs["content"])

    async def test_review_channel_drift_blocks_post_and_decision(self):
        extra = {"id": "90", "type": 0, "allow": "1024", "deny": "0"}
        self.acl.append(extra)
        await self.gateway.on_message(self.msg)
        self.review_channel.send.assert_not_awaited()
        self.acl.pop()
        await self.gateway.on_message(self.msg)
        self.review_channel.send.assert_awaited_once()
        self.acl.append(extra)
        click = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(click)
        self.assertIn("refusé", click.edit_original_response.call_args.kwargs["content"])
        self.acl.pop()
        restored = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(restored)
        self.assertIn("refusé", restored.edit_original_response.call_args.kwargs["content"])

    async def test_opt_out_and_out_of_scope_and_op_never_create_requests(self):
        self.settings["ordinary_messages_requested"] = False
        await self.gateway.on_message(self.msg)
        self.settings["ordinary_messages_requested"] = True
        self.msg.channel.category_id = 99
        await self.gateway.on_message(self.msg)
        self.msg.channel.category_id = 20
        self.msg.author.roles = [self.op]
        await self.gateway.on_message(self.msg)
        self.review_channel.send.assert_not_awaited()

    async def test_fresh_administrator_join_invalidates_card_even_if_one_leaves_later(self):
        await self.gateway.on_message(self.msg)
        self.raw_members.append({"user": {"id": "90"}, "roles": ["17"]})
        click = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(click)
        self.assertIn("refusé", click.edit_original_response.call_args.kwargs["content"])
        self.raw_members.pop()
        another = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(another)
        self.assertIn("refusé", another.edit_original_response.call_args.kwargs["content"])

    async def test_fresh_source_visibility_change_is_not_accepted(self):
        await self.gateway.on_message(self.msg)
        self.raw_members.append({"user": {"id": "90"}, "roles": []})
        click = self.click(Decision.APPROVE_REPLY)
        await self.gateway.on_interaction(click)
        self.assertIn("refusé", click.edit_original_response.call_args.kwargs["content"])

    async def test_partial_roster_or_private_thread_produces_no_card(self):
        members = self.raw_members[:]
        self.raw_members.extend([members[0]] * 1000)
        await self.gateway.on_message(self.msg)
        self.raw_members[:] = members
        self.raw_source["type"] = 12
        await self.gateway.on_message(self.msg)
        self.review_channel.send.assert_not_awaited()
    def enable_reply(self, engine):
        assert self.gateway.review is not None
        self.gateway.review.reply_engine = engine
        self.gateway.review.prefix = NATIVE_PREFIX
        self.writes = []
        self.receipt = None
        original_read = self.api.request.side_effect

        def rest(method, path, payload=None):
            if path == "/channels/24/messages" and method == "POST":
                assert payload is not None
                self.writes.append(payload)
                self.receipt = {"id": "70", "type": 19, "author": {"id": "12"}, "channel_id": "24",
                                "content": payload["content"], "message_reference": payload["message_reference"]}
                return {"id": "70"}
            if path == "/channels/24/messages/70" and method == "GET":
                return self.receipt
            return original_read(method, path)
        self.api.request.side_effect = rest

    def reply_click(self, choice=Decision.APPROVE_REPLY, *, user=11):
        click = self.click(choice, user=user)
        click.data["custom_id"] = NATIVE_PREFIX + choice.value
        return click

    async def test_inflight_purge_prevents_late_reply(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def engine(content, *, before_attempt):
            await before_attempt()
            entered.set()
            await release.wait()
            return "No late publication"

        self.enable_reply(engine)
        await self.gateway.on_message(self.msg)
        click = self.reply_click()
        turn = asyncio.create_task(self.gateway.on_interaction(click))
        self.addAsyncCleanup(self._stop_task, turn)
        await asyncio.wait_for(entered.wait(), 2)
        view = await self.purge_preview("16")
        await view.children[0].callback(self.click(Decision.REJECT))
        release.set()
        await turn
        self.assertIn("non confirmée", click.edit_original_response.call_args.kwargs["content"])
        self.assertEqual(self.writes, [])
        await self.gateway.on_interaction(self.reply_click())
        self.assertEqual(self.writes, [])

    async def _stop_task(self, task):
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @unittest.skipUnless(os.environ.get("DHM_TEST_NATIVE") == "1", "requires pinned Hermes runtime")
    async def test_native_wire_and_exact_discord_reply_without_tools(self):
        from aiohttp import web
        calls = []

        async def complete(request):
            calls.append((request.path, await request.json()))
            return web.json_response({"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": "Une réponse à la source"}}]})

        app = web.Application()
        app.router.add_post("/{endpoint:.*}", complete)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        home = self.directory / "profile"
        home.mkdir(mode=0o700)
        (home / "config.yaml").write_text(json.dumps({
            "model": {"provider": "custom", "default": "fixture", "base_url": f"http://127.0.0.1:{port}/v1"},
            "fallback_providers": [{"provider": "custom", "model": "never", "base_url": f"http://127.0.0.1:{port}/fallback"}],
        }))
        self.enterContext(patch.dict(os.environ, {"HERMES_HOME": str(home)}))
        self.enable_reply(native_loopback(home))
        await self.gateway.on_message(self.msg)
        await self.gateway.on_interaction(self.click(Decision.APPROVE_REPLY))  # dry-run namespace
        await self.gateway.on_interaction(self.reply_click(Decision.APPROVE_EXECUTION))
        await self.gateway.on_interaction(self.reply_click(user=16))
        self.assertEqual(calls, [])
        self.assertEqual(self.writes, [])
        approved = self.reply_click()
        await self.gateway.on_interaction(approved)
        self.assertIn("Réponse confirmée", approved.edit_original_response.call_args.kwargs["content"])
        await self.gateway.on_interaction(self.reply_click())
        self.assertEqual(calls, [("/v1/chat/completions", {"model": "fixture", "messages": [
            {"role": "user", "content": self.msg.content}]})])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0]["message_reference"], {"type": 0, "guild_id": "10", "channel_id": "24",
                         "message_id": "50", "fail_if_not_exists": True})
        self.assertEqual(self.writes[0]["allowed_mentions"], {"parse": [], "replied_user": False})
        self.api.request.assert_any_call("GET", "/channels/24/messages/70")
    def enable_exec(self, engine):
        assert self.gateway.review is not None
        self.gateway.review.exec_engine = engine
        self.gateway.review.prefix = NATIVE_PREFIX
        self.writes = []
        self.receipt = None
        original_read = self.api.request.side_effect

        def rest(method, path, payload=None):
            if path == "/channels/24/messages" and method == "POST":
                assert payload is not None
                self.writes.append(payload)
                self.receipt = {"id": "70", "type": 19, "author": {"id": "12"}, "channel_id": "24",
                                "content": payload["content"], "message_reference": payload["message_reference"]}
                return {"id": "70"}
            if path == "/channels/24/messages/70" and method == "GET":
                return self.receipt
            return original_read(method, path)
        self.api.request.side_effect = rest

    def exec_click(self, choice=Decision.APPROVE_EXECUTION, *, user=11):
        click = self.click(choice, user=user)
        click.data["custom_id"] = NATIVE_PREFIX + choice.value
        return click

    async def test_execution_button_disabled_and_refused_until_engine_installed(self):
        await self.gateway.on_message(self.msg)
        post = self.review_channel.send.call_args
        buttons = {button.custom_id: button for button in post.kwargs["view"].children}
        self.assertTrue(buttons[PREFIX + Decision.APPROVE_EXECUTION.value].disabled)
        self.assertFalse(buttons[PREFIX + Decision.APPROVE_REPLY.value].disabled)
        # Server-side refusal even if the disabled button is forged: the card stays pending.
        click = self.click(Decision.APPROVE_EXECUTION)
        await self.gateway.on_interaction(click)
        self.assertIn("refusé", click.edit_original_response.call_args.kwargs["content"])
        card = ReviewMessage("10", "23", "60")
        self.assertIsNotNone(self.queue.source_for(card, now=int(time.time()), revision="first"))
        self.assertIsNone(self.queue.claim(SourceMessage("10", "24", "50", "16"), self.msg.content,
                                            now=int(time.time()), revision="first", audience="a" * 64))

    async def test_execution_lane_runs_once_and_publishes_in_reference(self):
        calls = []

        async def engine(content, *, before_attempt):
            calls.append(content)
            await before_attempt()
            return "Texte d'exécution"

        self.enable_exec(engine)
        await self.gateway.on_message(self.msg)
        post = self.review_channel.send.call_args
        buttons = {button.custom_id: button for button in post.kwargs["view"].children}
        self.assertFalse(buttons[NATIVE_PREFIX + Decision.APPROVE_EXECUTION.value].disabled)
        click = self.exec_click()
        await self.gateway.on_interaction(click)
        self.assertIn("confirmée", click.edit_original_response.call_args.kwargs["content"])
        self.assertEqual(calls, [self.msg.content])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0]["message_reference"], {"type": 0, "guild_id": "10", "channel_id": "24",
                                                              "message_id": "50", "fail_if_not_exists": True})
        self.assertEqual(self.writes[0]["content"], "Texte d'exécution")
        self.assertEqual(self.writes[0]["allowed_mentions"], {"parse": [], "replied_user": False})
        source = SourceMessage("10", "24", "50", "16")
        audience = await self.gateway.review.audience(source, self.settings)
        # Consumed exactly once: no claim, no replay, tombstone without text hash.
        self.assertIsNone(self.queue.claim(source, self.msg.content, now=int(time.time()), revision="first",
                                           audience=audience))
        replay = self.exec_click()
        await self.gateway.on_interaction(replay)
        self.assertIn("refusé", replay.edit_original_response.call_args.kwargs["content"])
        self.assertEqual(calls, [self.msg.content])
        self.assertEqual(len(self.writes), 1)
        journal = (self.directory / "execution-journal.jsonl").read_text(encoding="utf-8").splitlines()
        events = [json.loads(line) for line in journal]
        self.assertEqual([e["event"] for e in events if e["lane"] == "execution"],
                         ["claimed", "launched", "result", "published"])
        self.assertNotIn(self.msg.content, "\n".join(journal))

    async def test_inflight_purge_stops_execution_and_publishes_nothing(self):
        entered, release = asyncio.Event(), asyncio.Event()
        cancelled = []

        async def engine(content, *, before_attempt):
            await before_attempt()
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            return "Late execution"

        self.enable_exec(engine)
        await self.gateway.on_message(self.msg)
        click = self.exec_click()
        turn = asyncio.create_task(self.gateway.on_interaction(click))
        self.addAsyncCleanup(self._stop_task, turn)
        await asyncio.wait_for(entered.wait(), 2)
        view = await self.purge_preview("16")
        await view.children[0].callback(self.click(Decision.REJECT))
        release.set()
        await turn
        self.assertIn("non confirmée", click.edit_original_response.call_args.kwargs["content"])
        self.assertEqual(self.writes, [])
        self.assertTrue(cancelled)
        await self.gateway.on_interaction(self.exec_click())
        self.assertEqual(self.writes, [])
        journal = (self.directory / "execution-journal.jsonl").read_text(encoding="utf-8")
        self.assertIn('"aborted"', journal)
        self.assertNotIn("published", journal)

    async def test_execution_refuses_invalid_answer_and_source_drift(self):
        async def empty(content, *, before_attempt):
            await before_attempt()
            return "   "

        self.enable_exec(empty)
        await self.gateway.on_message(self.msg)
        click = self.exec_click()
        await self.gateway.on_interaction(click)
        self.assertIn("non confirmée", click.edit_original_response.call_args.kwargs["content"])
        self.assertEqual(self.writes, [])

        other = NS(id=52, guild=self.guild, author=self.msg.author, channel=self.msg.channel,
                   webhook_id=None, edited_at=None, content="second synthetic message")
        self.fetch.side_effect = lambda mid: other if mid == other.id else self.msg
        self.card = NS(id=61, author=NS(id=12), channel=NS(id=23))
        self.review_channel.send = AsyncMock(return_value=self.card)
        self.review_channel.fetch_message = AsyncMock(return_value=self.card)

        async def drifting(content, *, before_attempt):
            await before_attempt()
            other.content = "changed mid-run"
            return "answer"

        self.enable_exec(drifting)
        await self.gateway.on_message(other)
        click = self.exec_click()
        await self.gateway.on_interaction(click)
        self.assertIn("non confirmée", click.edit_original_response.call_args.kwargs["content"])
        self.assertEqual(self.writes, [])
