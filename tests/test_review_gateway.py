import asyncio
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace as NS
from typing import Any, TYPE_CHECKING
import unittest
from unittest.mock import AsyncMock, Mock, patch

HAS_DISCORD = find_spec("discord") is not None
if TYPE_CHECKING or HAS_DISCORD:
    import discord
    from dhm_install.standalone import Gateway
    from dhm_install.review_gateway import PREFIX

from dhm_install.prompt_approvals import Decision, Grant, SourceMessage


@unittest.skipUnless(HAS_DISCORD, "requires the standalone Discord SDK")
class ReviewGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.op = NS(id=15, managed=False, is_default=lambda: False)
        self.scope = {"guild_id": "10", "guild_owner_id": "11", "bot_id": "12", "category_id": "20",
                      "config_channel_id": "21", "kanban_forum_id": "22"}
        self.settings = {"scope": self.scope, "op_role_id": "15", "ordinary_messages_requested": True, "revision": "first",
                         "entire_guild": False}
        self.acl = [{"id": "10", "type": 0, "allow": "0", "deny": "1024"},
                    {"id": "12", "type": 1, "allow": "1024", "deny": "0"}]
        api = Mock()
        api.request.side_effect = lambda method, path: {"id": "23", "guild_id": "10", "type": 0,
                                                         "permission_overwrites": self.acl}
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
                           webhook_id=None, content="must not appear on the card")
        self.fetch = AsyncMock(side_effect=lambda _: self.msg)
        self.enterContext(patch.object(self.gateway, "fetch_channel", new=AsyncMock(return_value=NS(fetch_message=self.fetch))))
        self.enterContext(patch.object(self.gateway, "fetch_guild", new=AsyncMock(
            return_value=NS(owner_id=11, fetch_member=AsyncMock(return_value=author)))))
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
        self.assertIs(self.queue.claim(SourceMessage("10", "24", "50", "16"), self.msg.content,
                                       now=int(time.time()), revision="first"), Grant.REPLY_ONLY)

    async def test_source_edit_and_policy_cycle_block_previous_card(self):
        await self.gateway.on_message(self.msg)
        original = self.msg.content
        self.msg.content = "changed content"
        click = self.click(Decision.APPROVE_EXECUTION)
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

    async def test_review_channel_drift_blocks_post_and_decision(self):
        extra = {"id": "90", "type": 0, "allow": "1024", "deny": "0"}
        self.acl.append(extra)
        await self.gateway.on_message(self.msg)
        self.review_channel.send.assert_not_awaited()
        self.acl.pop()
        await self.gateway.on_message(self.msg)
        self.review_channel.send.assert_awaited_once()
        self.acl.append(extra)
        click = self.click(Decision.APPROVE_EXECUTION)
        await self.gateway.on_interaction(click)
        self.assertIn("refusé", click.edit_original_response.call_args.kwargs["content"])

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
