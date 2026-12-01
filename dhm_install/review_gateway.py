"""Discord transport for the standalone bot's private review queue."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
import sqlite3
import time
from uuid import uuid4

import discord

from .discord import SetupError, obj, snowflake
from .exec_engine import ExecutionEngine
from .native_reply import ReplyEngine
from .prompt_approvals import Decision, Grant, PromptApprovals, ReviewMessage, SourceMessage
from .review_audience import observe

PREFIX = "dhm-review:v1:"
NATIVE_PREFIX = "dhm-review:v2:"
TTL = 15 * 60
NO_MENTIONS = discord.AllowedMentions.none()
LABELS = {
    Decision.APPROVE_REPLY: "Réponse seule / Reply only",
    Decision.APPROVE_EXECUTION: "Exécution / Execute",
    Decision.REJECT: "Refuser / Reject",
}
VIEW_CHANNEL = 1 << 10



class SourceChanged(SetupError):
    """Positive Discord evidence that the binding is no longer valid."""


@dataclass(frozen=True)
class Recorded:
    source: SourceMessage
    policy: dict
    audience: str
    text: str | None


class ReviewGateway:
    def __init__(self, client, deployment, review_id: str, *, reply_engine: ReplyEngine | None = None,
                 exec_engine: ExecutionEngine | None = None):
        self.client = client
        self.deployment = deployment
        self.review_id = snowflake(review_id)
        self.reply_engine = reply_engine
        self.exec_engine = exec_engine
        self.prefix = NATIVE_PREFIX if (reply_engine is not None or exec_engine is not None) else PREFIX
        self.queue = PromptApprovals(deployment.directory / "prompt-approvals.sqlite")
        self._lock = deployment.policy_lock
        self._audience_slots = asyncio.Semaphore(2)
        self._exec_task: asyncio.Task | None = None

    async def current_owner(self, interaction):
        guild_id = int(self.deployment.guild_id)
        if interaction.guild_id != guild_id:
            raise SetupError("Wrong server")
        guild = await self.client.fetch_guild(guild_id)
        if guild.id != guild_id or interaction.user.id != guild.owner_id:
            raise SetupError("Only the current server owner can manage the review queue")
        return guild

    async def open_purge(self, interaction, member_id: str | None):
        fr = interaction.locale == discord.Locale.french
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.current_owner(interaction)
            if member_id is not None:
                snowflake(member_id)
        except (discord.HTTPException, SetupError):
            await interaction.edit_original_response(content=purge_text(fr, "denied"))
            return
        view = PurgeView(self, interaction.user.id, member_id, fr)
        summary = purge_text(fr, "server" if member_id is None else "member").format(member=member_id)
        await interaction.edit_original_response(content=f"{summary}\n{purge_text(fr, 'expires')}",
                                                 view=view, allowed_mentions=NO_MENTIONS)

    async def _abort_execution(self):
        # Revocation or drift stops the isolated worker; nothing is replayed.
        task = self._exec_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        abort = getattr(self.exec_engine, "abort", None) if self.exec_engine is not None else None
        if abort is not None:
            await abort()

    async def purge(self, interaction, member_id: str | None):
        async with self._lock:
            guild = await self.current_owner(interaction)
            await self._abort_execution()
            await asyncio.to_thread(self.queue.purge, self.deployment.guild_id, actor_id=str(interaction.user.id),
                                    current_owner_id=str(guild.owner_id), author_id=member_id)

    async def invalidate(self, guild_id: int | None, channel_id: int, message_ids):
        if guild_id != int(self.deployment.guild_id):
            return
        await self._abort_execution()
        async with self._lock:
            await asyncio.to_thread(self.queue.invalidate_source, self.deployment.guild_id, str(channel_id),
                                    tuple(str(message_id) for message_id in message_ids))

    async def verified_review(self):
        user = self.client.user
        if user is None:
            return None
        raw = await asyncio.to_thread(self.deployment.api.request, "GET", f"/channels/{self.review_id}")
        if (raw.get("id"), raw.get("guild_id"), raw.get("type")) != (
                self.review_id, self.deployment.guild_id, 0):
            return None
        overwrites = raw.get("permission_overwrites")
        if not isinstance(overwrites, list) or len(overwrites) != 2:
            return None
        identities = {(entry.get("id"), entry.get("type")): entry for entry in overwrites}
        public = identities.get((self.deployment.guild_id, 0), {})
        bot = identities.get((str(user.id), 1), {})
        if (int(public.get("allow", "0")) & VIEW_CHANNEL or not int(public.get("deny", "0")) & VIEW_CHANNEL
                or not int(bot.get("allow", "0")) & VIEW_CHANNEL or int(bot.get("deny", "0")) & VIEW_CHANNEL):
            return None
        return self.client.get_partial_messageable(int(self.review_id), guild_id=int(self.deployment.guild_id))

    async def audience(self, source: SourceMessage, policy: dict) -> str:
        scope = policy["scope"]
        async with asyncio.timeout(3):
            await self._audience_slots.acquire()
        try:
            return await asyncio.to_thread(
                observe, self.deployment.api, guild=source.guild_id, owner=scope["guild_owner_id"],
                bot=scope["bot_id"], source=source.channel_id, review=self.review_id, author=source.author_id,
                op=policy["op_role_id"], category=None if policy.get("entire_guild") is True else snowflake(scope.get("category_id")),
                excluded=frozenset(snowflake(scope.get(key)) for key in ("config_channel_id", "kanban_forum_id")),
            )
        finally:
            self._audience_slots.release()

    def eligible(self, message, policy, *, member=None, guild=None, parent=None):
        guild = guild if guild is not None else message.guild
        user = self.client.user
        author = member if member is not None else message.author
        if (guild is None or str(guild.id) != self.deployment.guild_id or user is None
                or message.author.bot or message.webhook_id is not None or message.edited_at is not None
                or not message.content.strip()
                or not isinstance(author, discord.Member) or author.id != message.author.id):
            return False
        scope = policy.get("scope") if policy else None
        if (not isinstance(scope, dict) or policy.get("ordinary_messages_requested") is not True
                or scope.get("guild_id") != str(guild.id) or scope.get("bot_id") != str(user.id)
                or scope.get("guild_owner_id") != str(guild.owner_id) or not policy.get("revision")):
            return False
        op = guild.get_role(int(snowflake(policy.get("op_role_id"))))
        if op is None or op.managed or op.is_default() or op in author.roles or author.id == guild.owner_id:
            return False
        channel = message.channel
        if parent is None:
            parent = channel.parent if isinstance(channel, discord.Thread) else channel
        # Unknown ancestry is not an invitation to accept the message.
        if not isinstance(parent, (discord.TextChannel, discord.ForumChannel)):
            return False
        blocked = {self.review_id, scope.get("config_channel_id"), scope.get("kanban_forum_id")}
        if str(channel.id) in blocked or str(parent.id) in blocked:
            return False
        return policy.get("entire_guild") is True or str(parent.category_id) == scope.get("category_id")

    async def offer(self, message):
        try:
            async with self._lock:
                policy = await asyncio.to_thread(self.deployment.current)
                if not self.eligible(message, policy):
                    return
            source = SourceMessage(str(message.guild.id), str(message.channel.id), str(message.id), str(message.author.id))
            audience = await self.audience(source, policy)
            async with self._lock:
                if policy != await asyncio.to_thread(self.deployment.current):
                    return
                review = await self.verified_review()
                if review is None:
                    return
                now = int(time.time())
                reserved = await asyncio.to_thread(self.queue.offer, source, message.content,
                                                   review_channel=self.review_id, now=now, expires=now + TTL,
                                                   revision=policy["revision"], audience=audience)
                if not reserved:
                    return
                view = discord.ui.View(timeout=None)
                for decision, label in LABELS.items():
                    view.add_item(discord.ui.Button(label=label, custom_id=self.prefix + decision.value,
                                                   disabled=self.exec_engine is None and decision is Decision.APPROVE_EXECUTION,
                                                   style=discord.ButtonStyle.danger if decision is Decision.APPROVE_EXECUTION
                                                   else discord.ButtonStyle.secondary))
                try:
                    link = f"https://discord.com/channels/{source.guild_id}/{source.channel_id}/{source.message_id}"
                    if self.exec_engine is not None:
                        help_text = ("Réponse seule : modèle local sans outils. Exécution : compte de service isolé, ce message uniquement.\n"
                                     "Reply only: local model, no tools. Execute: isolated service account, this message only.")
                    elif self.reply_engine is not None:
                        help_text = ("Réponse seule : modèle local. Exécution inactive.\n"
                                     "Reply only: local model. Execution is disabled.")
                    else:
                        help_text = ("Décision seulement, aucun envoi à Hermes.\n"
                                     "Records a decision only; nothing is sent to Hermes.")
                    sent = await review.send(f"**Demande Hermes / Hermes request**\n<{link}>\n{help_text}", view=view,
                                             allowed_mentions=NO_MENTIONS, nonce=source.message_id)
                    observed = await review.fetch_message(sent.id)
                    if (observed.id == sent.id and str(observed.channel.id) == self.review_id
                            and self.client.user is not None and observed.author.id == self.client.user.id):
                        await asyncio.to_thread(self.queue.bind, source, ReviewMessage(source.guild_id, self.review_id,
                                                str(observed.id)), now=int(time.time()))
                finally:
                    view.stop()
        except (discord.HTTPException, SetupError, OSError, sqlite3.Error, ValueError, TypeError):
            # Unconfirmed publications are not retried. Never log prompt text.
            return

    async def decide(self, interaction):
        payload = interaction.data or {}
        custom = payload.get("custom_id")
        if (interaction.type != discord.InteractionType.component or payload.get("component_type") != 2
                or not isinstance(custom, str) or not custom.startswith(self.prefix)):
            return
        fr = interaction.locale == discord.Locale.french
        await interaction.response.defer(ephemeral=True, thinking=True)
        outcome = ("Demande indisponible ou accès refusé." if fr else "Request unavailable or access denied.")
        try:
            choice = Decision(custom[len(self.prefix):])
            if choice is Decision.APPROVE_EXECUTION and self.exec_engine is None:
                raise SetupError("Tool-enabled execution is not installed")
            recorded = await self.record(interaction, choice)
            if recorded:
                if choice is Decision.REJECT:
                    outcome = "Demande refusée." if fr else "Request rejected."
                elif choice is Decision.APPROVE_REPLY and self.reply_engine is not None:
                    outcome = ("Réponse non confirmée. Aucun renvoi automatique." if fr else
                               "Reply not confirmed. No automatic retry.")
                    await self.reply(recorded, self.reply_engine)
                    outcome = "Réponse confirmée dans le salon source." if fr else "Reply confirmed in the source channel."
                elif choice is Decision.APPROVE_EXECUTION:
                    outcome = ("Exécution non confirmée. Aucun renvoi automatique." if fr else
                               "Execution not confirmed. No automatic retry.")
                    await self.execute(recorded, self.exec_engine)
                    outcome = "Exécution confirmée dans le salon source." if fr else "Execution confirmed in the source channel."
                else:
                    outcome = ("Accord enregistré. Aucun envoi à Hermes : moteur non connecté." if fr else
                               "Approval saved. Nothing was sent: the Hermes engine is not connected.")
        except (discord.HTTPException, SetupError, OSError, sqlite3.Error, ValueError, TypeError):
            pass
        await interaction.edit_original_response(content=outcome, allowed_mentions=NO_MENTIONS)


    async def original(self, source: SourceMessage, policy: dict, guild):
        channel = await self.client.fetch_channel(int(source.channel_id))
        fetched = await channel.fetch_message(int(source.message_id))
        if (fetched.guild is None or SourceMessage(str(fetched.guild.id), str(fetched.channel.id),
                str(fetched.id), str(fetched.author.id)) != source):
            raise SourceChanged("Source identity changed")
        member = await guild.fetch_member(int(source.author_id))
        parent = await self.client.fetch_channel(channel.parent_id) if isinstance(channel, discord.Thread) else channel
        if not self.eligible(fetched, policy, member=member, guild=guild, parent=parent):
            raise SourceChanged("Source no longer matches policy")
        return fetched

    async def record(self, interaction, choice: Decision):
        message, bot = interaction.message, self.client.user
        if (interaction.guild_id != int(self.deployment.guild_id) or interaction.channel_id != int(self.review_id)
                or message is None or bot is None or message.author.id != bot.id):
            return None
        guild = await self.current_owner(interaction)
        policy = await asyncio.to_thread(self.deployment.current)
        if (not policy or not policy.get("revision") or policy.get("ordinary_messages_requested") is not True
                or policy.get("scope", {}).get("guild_owner_id") != str(guild.owner_id)):
            return None
        review = ReviewMessage(self.deployment.guild_id, self.review_id, str(message.id))
        source = await asyncio.to_thread(self.queue.source_for, review,
                                         now=int(time.time()), revision=policy["revision"])
        if source is None:
            return None
        audience = ""
        fetched_text = None
        try:
            if not await self.verified_review():
                raise SourceChanged("Review channel is no longer private")
            if choice is not Decision.REJECT:
                fetched = await self.original(source, policy, guild)
                audience = await self.audience(source, policy)
                fetched_text = fetched.content
        except (SourceChanged, discord.NotFound):
            await self.invalidate(int(source.guild_id), int(source.channel_id), (int(source.message_id),))
            return None
        async with self._lock:
            if policy != await asyncio.to_thread(self.deployment.current):
                return None
            accepted = await asyncio.to_thread(self.queue.decide, review, choice,
                                               actor_id=str(interaction.user.id), current_owner_id=str(guild.owner_id),
                                               now=int(time.time()), revision=policy["revision"],
                                               fetched_text=fetched_text, audience=audience)
        return Recorded(accepted, policy, audience, fetched_text) if accepted else None

    def _journal(self, run_id: str, lane: str, event: str, source: SourceMessage, revision: str):
        # Append-only, prompt text never recorded: identities and workflow state only.
        path = self.deployment.directory / "execution-journal.jsonl"
        line = json.dumps({"ts": int(time.time()), "run_id": run_id, "lane": lane, "event": event,
                           "source": list(source.key), "revision": revision}, sort_keys=True) + "\n"

        def append():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)

        return asyncio.to_thread(append)

    async def _dispatch(self, request: Recorded, engine, *, expected: Grant, lane: str):
        source, policy, audience, text = request.source, request.policy, request.audience, request.text
        if text is None:
            raise SetupError("No approved text")
        revision = policy["revision"]
        run_id = uuid4().hex
        async with self._lock:
            if policy != await asyncio.to_thread(self.deployment.current):
                raise SetupError("Deployment changed")
            claimed = await asyncio.to_thread(self.queue.claim, source, text, now=int(time.time()), revision=revision,
                                               audience=audience, expected=expected)
        if claimed is not expected:
            raise SetupError(f"{lane} grant is no longer available")
        await self._journal(run_id, lane, "claimed", source, revision)
        if lane == "execution":
            active = lambda: asyncio.to_thread(self.queue.active_execution, source, text, now=int(time.time()),
                                               revision=revision, audience=audience)
            finish = lambda: asyncio.to_thread(self.queue.finish_execution, source)
        else:
            active = lambda: asyncio.to_thread(self.queue.active_reply, source, text, now=int(time.time()),
                                               revision=revision, audience=audience)
            finish = lambda: asyncio.to_thread(self.queue.finish_reply, source)

        async def verify_remote():
            guild = await self.client.fetch_guild(int(source.guild_id))
            if guild.id != int(source.guild_id) or str(guild.owner_id) != policy["scope"]["guild_owner_id"]:
                raise SourceChanged("Server owner changed")
            if await self.audience(source, policy) != audience:
                raise SourceChanged("Audience changed")
            if (await self.original(source, policy, guild)).content != text:
                raise SourceChanged("Source text changed")

        async def verify_local():
            if (policy != await asyncio.to_thread(self.deployment.current)
                    or not await active()):
                raise SetupError(f"{lane} grant was revoked or expired")

        async def before_attempt():
            await verify_remote()
            async with self._lock:
                await verify_local()

        try:
            await self._journal(run_id, lane, "launched", source, revision)
            turn = asyncio.ensure_future(engine(text, before_attempt=before_attempt))
            if lane == "execution":
                self._exec_task = turn
            try:
                answer = await turn
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                # The grant was revoked mid-run: stop cleanly, never publish, never replay.
                raise SetupError("Execution aborted by revocation") from None
            finally:
                if self._exec_task is turn:
                    self._exec_task = None
            if not isinstance(answer, str) or not answer.strip() or len(answer.encode("utf-16-le")) > 4000:
                raise SetupError("Answer does not fit one Discord message")
            await self._journal(run_id, lane, "result", source, revision)
            await verify_remote()
            async with self._lock:
                await verify_local()
                await self.post_reply(source, policy["scope"]["bot_id"], answer)
            await self._journal(run_id, lane, "published", source, revision)
        except BaseException:
            await self._journal(run_id, lane, "aborted", source, revision)
            raise
        finally:
            await finish()

    async def reply(self, request: Recorded, engine: ReplyEngine):
        await self._dispatch(request, engine, expected=Grant.REPLY_ONLY, lane="reply")

    async def execute(self, request: Recorded, engine: ExecutionEngine):
        await self._dispatch(request, engine, expected=Grant.EXECUTION, lane="execution")

    async def post_reply(self, source: SourceMessage, bot_id: str, text: str):
        path = f"/channels/{source.channel_id}/messages"
        reference = {"type": 0, "guild_id": source.guild_id, "channel_id": source.channel_id,
                     "message_id": source.message_id, "fail_if_not_exists": True}
        payload = {"content": text, "message_reference": reference, "flags": 4,
                   "allowed_mentions": {"parse": [], "replied_user": False},
                   "nonce": "r" + source.message_id, "enforce_nonce": True}
        api = self.deployment.api
        sent = obj(await asyncio.to_thread(api.request, "POST", path, payload))
        receipt_id = snowflake(sent.get("id"))
        receipt = obj(await asyncio.to_thread(api.request, "GET", f"{path}/{receipt_id}"))
        observed_ref = obj(receipt.get("message_reference"))
        if (receipt.get("id") != receipt_id or receipt.get("channel_id") != source.channel_id
                or obj(receipt.get("author")).get("id") != bot_id or receipt.get("type") != 19
                or receipt.get("content") != text
                or any(observed_ref.get(key) != reference[key] for key in ("guild_id", "channel_id", "message_id"))):
            raise SetupError("Discord reply receipt could not be verified")



def purge_text(fr, key):
    return {
        "server": ("Revoke all outstanding requests in this server?", "Révoquer toutes les demandes en attente de ce serveur ?"),
        "member": ("Revoke all outstanding requests from <@{member}>?", "Révoquer toutes les demandes en attente de <@{member}> ?"),
        "confirm": ("Revoke requests", "Révoquer les demandes"),
        "cancel": ("Cancel", "Annuler"),
        "cancelled": ("Purge cancelled.", "Purge annulée."),
        "expires": ("Confirm within two minutes. If the bot restarts, reopen the command.",
                    "Confirme dans les deux minutes. Si le bot redémarre, relance la commande."),
        "denied": ("Purge unavailable or access denied.", "Purge indisponible ou accès refusé."),
        "done": ("Outstanding requests revoked. Existing cards can no longer be approved.",
                 "Demandes en attente révoquées. Les cartes existantes ne peuvent plus être approuvées."),
    }[key][fr]


class PurgeView(discord.ui.View):
    def __init__(self, gateway, actor_id, member_id, fr):
        super().__init__(timeout=120)
        self.gateway, self.actor_id, self.member_id, self.fr = gateway, actor_id, member_id, fr
        self.finished = False
        confirm = discord.ui.Button(label=purge_text(fr, "confirm"), style=discord.ButtonStyle.danger)
        cancel = discord.ui.Button(label=purge_text(fr, "cancel"))
        confirm.callback = self.confirm
        cancel.callback = self.cancel
        self.add_item(confirm).add_item(cancel)

    async def take(self, interaction):
        if (self.finished or interaction.user.id != self.actor_id
                or interaction.guild_id != int(self.gateway.deployment.guild_id)):
            await interaction.response.send_message(purge_text(self.fr, "denied"), ephemeral=True)
            return False
        self.finished = True
        self.stop()
        return True

    async def confirm(self, interaction):
        if not await self.take(interaction):
            return
        await interaction.response.defer()
        try:
            await self.gateway.purge(interaction, self.member_id)
        except (discord.HTTPException, SetupError, OSError, sqlite3.Error):
            outcome = "denied"
        else:
            outcome = "done"
        await interaction.edit_original_response(content=purge_text(self.fr, outcome), view=None)

    async def cancel(self, interaction):
        if await self.take(interaction):
            await interaction.response.edit_message(content=purge_text(self.fr, "cancelled"), view=None)