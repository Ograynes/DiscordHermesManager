"""Controls for the patched bridge's single restricted-text pilot, not generic Discord chat.

Mounting is fail-closed: ``ThreadControls.attach`` only activates when the patched native
adapter exposes ``install_forum_thread_controls``. The native text dispatcher reads the
verified panel mode at turn entry; these views never grant a generic execution capability.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets

from ..dhm_install.provision import CHANNEL_ACCESS, VIEW_CHANNEL
from .components import PREFIX, Action, EventKind, EventResult, PublicEvent, notice, thread_panel
from .i18n import EN as EN_DEFAULT, normalize_locale, t
from .modes import Block, PlanInput, PolicyError, RunPolicy, Scope, ThreadStore, snowflake
from .objective import GOAL_PREFIX, PLAN_INSTRUCTION, ObjectiveLedger, Operation, PlanEvidence
from .objective_documents import DocumentChanged, DocumentOperation, DocumentRequest, ProjectDocuments
from .routes import Binding, PanelRouter, Surface

log = logging.getLogger(__name__)
THREAD_STATE = "thread-panels.db"
_MAX_ACTIVITY = 20
# Closed projection of canonical admission outcomes; no payloads, prompts, or IDs cross over.
_OUTCOME_RESULT = {"completed": EventResult.SUCCEEDED, "failed": EventResult.FAILED,
                   "rejected": EventResult.BLOCKED, "interrupted": EventResult.BLOCKED}


class ObjectiveDenied(Exception):
    """A current attempt's scope or lifecycle no longer allows an operation."""


class Store(ThreadStore):
    """Panel mounts (canonical session + published message ID) and a redacted activity log."""

    def __init__(self, path):
        # The enclosing plugin directory is profile-local. Don't follow a replaced DB symlink.
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        super().__init__(path)
        with self.transaction() as tx:
            tx._db.execute("CREATE TABLE IF NOT EXISTS mounts (scope TEXT PRIMARY KEY, session TEXT NOT NULL, "
                           "message TEXT UNIQUE)")
            tx._db.execute("CREATE TABLE IF NOT EXISTS activity (seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, "
                           "result TEXT NOT NULL)")
            tx._db.execute("CREATE INDEX IF NOT EXISTS activity_scope_seq ON activity (scope, seq)")

    def mount(self, scope, sid, *, reserve=False):
        with self.transaction(timeout=0.25) as tx:
            row = tx._db.execute("SELECT session, message FROM mounts WHERE scope = ?", (scope.key,)).fetchone()
            if row is not None:
                if row[0] != sid:
                    raise ValueError("A thread cannot be rebound to another canonical session")
                return False, row[1]
            if reserve:
                tx._db.execute("INSERT INTO mounts VALUES (?, ?, NULL)", (scope.key, sid))
            return reserve, None

    def confirm(self, scope, sid, message_id):
        if not snowflake(message_id) or message_id == scope.thread_id:
            raise ValueError("Invalid thread panel receipt")
        with self.transaction(timeout=0.25) as tx:
            if tx._db.execute("UPDATE mounts SET message = ? WHERE scope = ? AND session = ? AND message IS NULL",
                              (message_id, scope.key, sid)).rowcount != 1:
                raise ValueError("Missing thread panel publication intent")

    def session_for(self, scope):
        with self.transaction(timeout=0.25) as tx:
            row = tx._db.execute("SELECT session FROM mounts WHERE scope = ?", (scope.key,)).fetchone()
            return row[0] if row is not None else None

    def record(self, scope, result):
        with self.transaction(timeout=0.25) as tx:
            tx._db.execute("INSERT INTO activity (scope, result) VALUES (?, ?)", (scope.key, result.value))
            tx._db.execute("DELETE FROM activity WHERE scope = ? AND seq NOT IN "
                           "(SELECT seq FROM activity WHERE scope = ? ORDER BY seq DESC LIMIT ?)",
                           (scope.key, scope.key, _MAX_ACTIVITY))

    def events(self, scope, _actor):
        with self.transaction(timeout=0.25) as tx:
            rows = tx._db.execute("SELECT result FROM activity WHERE scope = ? ORDER BY seq", (scope.key,))
            return tuple(PublicEvent(EventKind.MODEL, EventResult(value)) for value, in rows)


class StaticGrants:
    """One-shot grants captured by a fresh member/permission check; no implicit access."""

    def __init__(self, roles, operations=("plan.infer",)):
        self.roles, self.operations = frozenset(roles), frozenset(operations)

    def roles_for(self, scope, user_id):
        return self.roles

    def allows(self, scope, user_id, operation):
        return operation in self.operations


class RestrictedTextPlanner:
    """Plan-mode inference through the patched bridge's restricted text dispatcher only.

    This is the same bounded, tool-free text path the forum pilot uses for queued
    starter/follow-up turns: a loopback single-attempt call, or the profile's own
    text-model routes when ``use_profile_text_models`` is set. It never receives an
    agent, tool definitions, a write-capable session, prompts, or secrets. When the
    dispatcher is absent or refuses, planning fails closed.
    """

    MAX_CHARS = 4000

    def __init__(self, pilot, home):
        self.pilot, self.home = pilot, home

    def complete(self, data: PlanInput) -> str:
        messages = self._messages(data)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self._dispatch(messages))
        raise PolicyError("Text-only planning must run off the event loop.")

    def _messages(self, data: PlanInput) -> list[dict[str, str]]:
        parts = [data.question.strip(), *(snapshot.strip() for snapshot in data.snapshots)]
        content = "\n\n".join(part for part in parts if part)
        if not content or len(content) > self.MAX_CHARS:
            raise PolicyError("Planning input is empty or too long.")
        return [{"role": "user", "content": content}]

    async def _dispatch(self, messages, *, before_attempt=None, local_primary_only=False):
        pilot = self.pilot
        if getattr(pilot, "use_profile_text_models", False):
            from plugins.platforms.discord.forum_bridge_profile_model import ProfileModelError, complete
            try:
                if local_primary_only:
                    return await complete(self.home, messages, before_attempt=before_attempt, local_primary_only=True)
                return await complete(self.home, messages)
            except ProfileModelError as exc:
                raise PolicyError("The profile's restricted text routes are unavailable.") from exc
        port = getattr(pilot, "starter_text_model_port", None)
        if port is None:
            raise PolicyError("No restricted text dispatcher is configured.")
        from plugins.platforms.discord import forum_bridge_text_turn
        complete_port = getattr(forum_bridge_text_turn, "_complete", None)
        if complete_port is None:
            raise PolicyError("The restricted text dispatcher is not available.")
        if before_attempt is not None:
            await before_attempt()
        return await complete_port(port, messages)


class ThreadControls:
    # Only closed lifecycle values can cross from the dispatcher into the panel database.
    def __init__(self, runtime, adapter, pilot, install, *, installation, layout):
        self.runtime, self.adapter, self.pilot, self.install = runtime, adapter, pilot, install
        self.installation, self.layout = installation, layout
        self.store = Store(runtime.directory / THREAD_STATE)
        self.planner = RestrictedTextPlanner(pilot, runtime.home)
        self.documents = ProjectDocuments(runtime.directory)
        self.objectives = ObjectiveLedger(self.store, self.documents)
        self.lanes = tuple(asyncio.Lock() for _ in range(16))

    def objective_granted(self, scope):
        pilot = self.pilot
        return (getattr(pilot, "bounded_objectives", False) is True and pilot.text_runtime_enabled
                and hasattr(self.runtime.discord.ui, "Label")
                and self.adapter._forum_thread_controls == (self.runtime.bot, self) and not self.adapter._disconnecting
                and scope.thread_id is not None
                and (scope.guild_id, scope.parent_id) == (str(pilot.scope.guild_id), str(pilot.scope.forum_id)))

    @classmethod
    def attach(cls, runtime, adapter, *, installation, layout):
        register = getattr(adapter, "install_forum_thread_controls", None)
        pilot = getattr(adapter, "_forum_pilot", None)
        if register is None or pilot is None or not pilot.text_runtime_enabled:
            return None
        install = installation(runtime.directory)
        if install is None:
            return None
        p, _ = install
        d = pilot.destination
        if ((str(d.guild_id), str(d.category_id), str(d.role_id))
                != (p["guild_id"], p["category_id"], p["admin_role_id"])
                or str(d.forum_id) == p["kanban_forum_id"]):
            return None
        controls = cls(runtime, adapter, pilot, install, installation=installation, layout=layout)
        return controls if register(runtime.bot, controls) else None

    def authority(self):
        if (self.adapter._client is not self.runtime.bot or self.adapter._forum_pilot is not self.pilot
                or self.installation(self.runtime.directory) != self.install):
            return None
        authority = self.pilot.prompt_authority(self.adapter)
        if authority is not None and authority.persistence.scope.profile_dir == self.runtime.home:
            return authority
        return None

    def bound_session(self, authority, thread_id):
        from gateway.session_authorities import require_serving
        from gateway.session_forum_import import PROMPT_PREFIX

        require_serving(authority)
        journal = self.pilot._bound(authority, str(thread_id), read_only=True)
        binding = journal.by_thread(str(thread_id)) if journal is not None else None
        if binding is not None and binding.session_id.startswith(PROMPT_PREFIX):
            row = authority.persistence.sessions.get(binding.session_id)
            if (row is not None and not (row.archived or row.hidden or row.expiry_finalized)
                    and row.ended_at is None):
                return binding.session_id
        return None

    async def fresh(self, thread_id, user_id, *, write):
        """Fresh view/write check: live thread scope, exact role, private audience, permissions."""
        authority = self.authority()
        if authority is None:
            return None
        from plugins.platforms.discord.forum_bridge_auth import ForumBridgeAuth

        bot = self.runtime.bot
        p, journal = self.install
        if str(bot.user.id) != p["bot_id"] or str(bot.application_id) != p["application_id"]:
            return None
        guild, thread, observed = await self.pilot._fetch_forum_thread(bot, thread_id)
        auth = ForumBridgeAuth(self.pilot.scope, guild.fetch_member)
        if (guild.unavailable or str(guild.owner_id) != p["guild_owner_id"]
                or auth._route(observed, guild.id) is not None or not auth._open(observed)):
            return None
        role = guild.get_role(self.pilot.scope.role_id)
        if not self.runtime._managed_role(role, journal):
            return None
        # Allow only the managed private audience, not extra view grants. The exact
        # role may be read-only (e.g. to inspect Details after send was revoked).
        overwrites = self.runtime._overwrites(observed.parent)
        everyone = (p["guild_id"], True)
        manager = (p["admin_role_id"], True)
        application = (p["bot_id"], False)
        if (overwrites.keys() != {everyone, manager, application} or overwrites[everyone] != (0, VIEW_CHANNEL)
                or overwrites[application] != (CHANNEL_ACCESS, 0)
                or overwrites[manager][0] & ~CHANNEL_ACCESS or overwrites[manager][1] & ~CHANNEL_ACCESS):
            return None
        user = await guild.fetch_member(user_id)
        me = await guild.fetch_member(int(p["bot_id"]))
        if (user.id != user_id or user.guild.id != guild.id or user.bot or user.system or user.pending
                or user.is_timed_out() or role.id not in {entry.id for entry in user.roles}
                or str(me.id) != p["bot_id"] or me.guild.id != guild.id or not me.bot
                or me.guild_permissions.administrator):
            return None
        for member, needs_send in ((user, write), (me, write)):
            perms = observed.permissions_for(member)
            if not (perms.view_channel and perms.read_message_history
                    and (not needs_send or perms.send_messages_in_threads)):
                return None
        sid = await asyncio.to_thread(self.bound_session, authority, thread_id)
        if sid is None or self.authority() is not authority:
            return None
        roles = frozenset(str(entry.id) for entry in user.roles)
        return Scope(str(guild.id), str(observed.parent_id), str(thread_id)), sid, thread, roles

    @staticmethod
    def panel_matches(message, thread, bot_id, message_id):
        return (str(message.id) == message_id and message.channel.id == thread.id
                and str(message.author.id) == bot_id and message.flags.components_v2
                and message.webhook_id is None)

    async def publish(self, scope, sid, thread, *, lang: str = EN_DEFAULT):
        reserve, _ = await asyncio.to_thread(self.store.mount, scope, sid, reserve=True)
        if not reserve:
            return
        lang = normalize_locale(lang)
        state = await asyncio.to_thread(self.store.read, scope)
        view = self.layout(self.runtime.discord, thread_panel(state, self.objective_granted(scope),
                                                             restricted_text=True, lang=lang))
        try:
            # discord.py supplies enforce_nonce; never retry an unconfirmed intent ourselves.
            posted = await thread.send(view=view, allowed_mentions=self.runtime.mentions, nonce=secrets.token_hex(12))
            verified = await thread.fetch_message(posted.id)
            message_id = str(posted.id)
            if not self.panel_matches(verified, thread, self.install[0]["bot_id"], message_id):
                raise ValueError("Invalid thread panel readback")
            await asyncio.to_thread(self.store.confirm, scope, sid, message_id)
        finally:
            view.stop()

    async def prepare(self, sid, thread_id, user_id, *, lang: str = EN_DEFAULT):
        """Called only after a native receipt claim; None is fail-closed, never generic chat."""
        lang = normalize_locale(lang)
        async with self.lanes[thread_id % len(self.lanes)]:
            async with asyncio.timeout(10):
                target = await self.fresh(thread_id, user_id, write=True)
            if target is None or target[1] != sid:
                return None
            scope, _, thread, _ = target
            await asyncio.to_thread(self.objectives.recover, scope, granted=self.objective_granted(scope))
            try:
                async with asyncio.timeout(10):
                    await self.publish(scope, sid, thread, lang=lang)
            except (TimeoutError, OSError, ValueError, self.runtime.discord.HTTPException):
                log.warning("DiscordHermesManager: project panel publish could not be confirmed")
            return (await asyncio.to_thread(self.store.read, scope)).mode.value

    async def observe(self, thread_id, result):
        dest = self.pilot.destination
        try:
            await asyncio.to_thread(self.store.record, Scope(str(dest.guild_id), str(dest.forum_id), str(thread_id)),
                                    EventResult(result))
        except Exception:  # Instrumentation cannot change the outcome of the canonical text turn.
            log.warning("DiscordHermesManager: could not record restricted text activity")

    async def plan(self, thread_id, user_id, question, snapshots=(), *, lang: str = EN_DEFAULT):
        """Plan mode only: bounded restricted-text inference with a redacted event trail."""
        lang = normalize_locale(lang)
        async with self.lanes[thread_id % len(self.lanes)]:
            async with asyncio.timeout(10):
                target = await self.fresh(thread_id, user_id, write=False)
            if target is None:
                raise PolicyError(t(lang, "notice.thread_denied"))
            scope, _, _, roles = target
            policy = RunPolicy(self.store, StaticGrants(roles), self.planner,
                               guild_id=scope.guild_id, role_id=self.install[0]["admin_role_id"])
            await asyncio.to_thread(self.store.record, scope, EventResult.STARTED)
            try:
                answer = await asyncio.to_thread(policy.plan, scope, str(user_id),
                                                 PlanInput(question, tuple(snapshots)))
            except PolicyError:
                await asyncio.to_thread(self.store.record, scope, EventResult.BLOCKED)
                raise
            except Exception:
                await asyncio.to_thread(self.store.record, scope, EventResult.FAILED)
                raise
            await asyncio.to_thread(self.store.record, scope, EventResult.SUCCEEDED)
            return answer

    # Views protocol for the thread surface: only the redacted event feed is connected.
    def configuration(self, scope, actor):
        return None

    def kanban(self, scope, actor):
        return None

    def events(self, scope, actor):
        events = list(self.store.events(scope, actor))
        authority = self.authority()
        sid = self.store.session_for(scope)
        if authority is not None and sid is not None:
            try:
                rows = authority.persistence.admissions.list(session_id=sid, pending_only=False)
            except Exception:
                rows = ()
            events.extend(self._project(row) for row in rows)
        return tuple(events)

    @staticmethod
    def _project(row):
        outcome = getattr(row, "outcome", None)
        result = _OUTCOME_RESULT.get(outcome) if isinstance(outcome, str) else None
        if result is None:
            result = EventResult.STARTED if getattr(row, "status", None) == "queued" else EventResult.BLOCKED
        return PublicEvent(EventKind.MODEL, result)

    async def interact(self, interaction):
        rt, p = self.runtime, self.install[0]
        data = interaction.data
        custom = data.get("custom_id") if isinstance(data, dict) else None
        if (interaction.type not in (rt.discord.InteractionType.component,
                                     rt.discord.InteractionType.modal_submit)
                or not isinstance(custom, str) or not custom.startswith(PREFIX)
                or str(interaction.application_id) != p["application_id"]
                or str(interaction.guild_id) != p["guild_id"]
                or not snowflake(str(interaction.channel_id)) or not snowflake(str(interaction.user.id))
                or interaction.message is None or interaction.user.bot or interaction.response.is_done()):
            return
        lang = normalize_locale(getattr(interaction, "locale", None))
        if custom.startswith(f"{PREFIX}{Action.START.value}:"):
            await self._open_objective(interaction, custom, lang=lang)
            return
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except (rt.discord.HTTPException, rt.discord.InteractionResponded):
            return
        attempt = None
        canonical = None
        try:
            async with self.lanes[interaction.channel_id % len(self.lanes)]:
                reply, target = await self._route_interaction(interaction, custom, lang=lang)
                if target is not None and reply["type"] == 7:
                    scope, sid, canonical = target
                    if custom.startswith((f"{PREFIX}{Action.SUBMIT.value}:", f"{PREFIX}{Action.RESUME.value}:")):
                        attempt = await asyncio.to_thread(self.objectives.attempt, scope, str(interaction.id))
                    if not await self._edit_panel(interaction.user.id, scope, sid, canonical, reply["data"],
                                                  objective=attempt is not None):
                        if attempt is not None:
                            await asyncio.to_thread(self.objectives.settle, attempt, Block.DENIED)
                            attempt = None
                        reply = notice(t(lang, "thread.access_changed"))
                    else:
                        reply = notice(t(lang, "thread.updated"))
            if attempt is not None and canonical is not None:
                reply = await self._run_objective(attempt, canonical, lang=lang)
        except Exception:
            if attempt is not None:
                await asyncio.to_thread(self.objectives.settle, attempt, Block.INTERRUPTED)
            log.warning("DiscordHermesManager: project panel operation could not be confirmed")
            reply = notice(t(lang, "thread.unconfirmed"))
        view = self.layout(rt.discord, reply["data"])
        try:
            await interaction.edit_original_response(view=view, allowed_mentions=rt.mentions)
        except rt.discord.HTTPException:
            log.warning("DiscordHermesManager: could not deliver a private thread result")
        finally:
            view.stop()

    async def _open_objective(self, interaction, custom, *, lang: str = EN_DEFAULT):
        sdk = self.runtime.discord
        lang = normalize_locale(lang)
        try:
            # A modal is an initial response and cannot follow a defer.
            async with asyncio.timeout(2.3), self.lanes[interaction.channel_id % len(self.lanes)]:
                reply, _ = await self._route_interaction(interaction, custom, lang=lang)
        except Exception:
            reply = notice(t(lang, "thread.form_unavailable"))
        if reply["type"] == 9:
            data = reply["data"]
            modal = sdk.ui.Modal(title=data["title"], custom_id=data["custom_id"], timeout=300)
            for field in data["components"]:
                spec = field["component"]
                modal.add_item(sdk.ui.Label(text=field["label"], description=field["description"],
                                           component=sdk.ui.TextInput(custom_id=spec["custom_id"],
                                               style=sdk.TextStyle.paragraph, min_length=spec["min_length"],
                                               max_length=spec["max_length"], required=True)))
            try:
                await interaction.response.send_modal(modal)
            except (sdk.HTTPException, sdk.InteractionResponded):
                log.warning("DiscordHermesManager: could not deliver objective form")
            finally:
                modal.stop()  # SDK callbacks never dispatch the submit.
        else:
            view = self.layout(sdk, reply["data"] if reply["type"] == 4 else notice(t(lang, "thread.refresh_first"))["data"])
            try:
                await interaction.response.send_message(ephemeral=True, view=view, allowed_mentions=self.runtime.mentions)
            except (sdk.HTTPException, sdk.InteractionResponded):
                log.warning("DiscordHermesManager: could not deliver objective form status")
            finally:
                view.stop()

    async def _route_interaction(self, interaction, custom, *, lang: str = EN_DEFAULT):
        lang = normalize_locale(lang)
        thread_id, user_id = interaction.channel_id, interaction.user.id
        details = custom.startswith(f"{PREFIX}details:")
        async with asyncio.timeout(10):
            target = await self.fresh(thread_id, user_id, write=not details)
            if target is None:
                return notice(t(lang, "notice.thread_denied")), None
            scope, sid, thread, roles = target
            _, message_id = await asyncio.to_thread(self.store.mount, scope, sid)
            if message_id is None or not self.panel_matches(interaction.message, thread,
                                                            self.install[0]["bot_id"], message_id):
                return notice(t(lang, "notice.thread_denied")), None
            canonical = await thread.fetch_message(int(message_id))
            if not self.panel_matches(canonical, thread, self.install[0]["bot_id"], message_id):
                return notice(t(lang, "notice.thread_denied")), None
        role = self.install[0]["admin_role_id"]  # derived only after the fresh member check
        raw = {"id": str(interaction.id), "type": interaction.type.value, "data": interaction.data,
               "guild_id": scope.guild_id, "channel_id": scope.channel_id, "message": {"id": message_id},
               "member": {"user": {"id": str(user_id)}, "roles": list(roles)}}
        granted = self.objective_granted(scope)
        router = PanelRouter(self.store, {message_id: Binding(scope, Surface.THREAD)}, guild_id=scope.guild_id,
                             role_id=role, views=self, restricted_text=True,
                             objective=(self.objectives, sid) if granted else None)
        if self.authority() is None:
            return notice(t(lang, "notice.thread_denied")), None
        await asyncio.to_thread(self.objectives.recover, scope, granted=granted)
        reply = await asyncio.to_thread(router.route, raw, scope, lang=lang)
        return reply or notice(t(lang, "notice.thread_denied")), (scope, sid, canonical)

    async def _edit_panel(self, user_id, scope, sid, canonical, payload, *, objective=False):
        view = self.layout(self.runtime.discord, payload)
        try:
            async with asyncio.timeout(10):
                current = await self.fresh(int(scope.channel_id), user_id, write=True)
                if current is None or current[:2] != (scope, sid) or (objective and not self.objective_granted(scope)):
                    return False
                await canonical.edit(view=view, allowed_mentions=self.runtime.mentions)
        finally:
            view.stop()
        return True

    async def _authorize_objective(self, attempt, canonical, operation: Operation | DocumentRequest):
        scope, obj = attempt.scope, attempt.objective
        if (not isinstance(operation, (Operation, DocumentRequest))
                or not self.objective_granted(scope) or not self.objectives.current(attempt)):
            raise ObjectiveDenied
        try:
            async with asyncio.timeout(10):
                target = await self.fresh(int(scope.channel_id), int(obj.owner), write=True)
                if target is None or target[:2] != (scope, obj.session_id):
                    raise ObjectiveDenied
                _, _, thread, roles = target
                _, message_id = await asyncio.to_thread(self.store.mount, scope, obj.session_id)
                if message_id != str(canonical.id) or self.install[0]["admin_role_id"] not in roles:
                    raise ObjectiveDenied
                message = await thread.fetch_message(canonical.id)
                if not self.panel_matches(message, thread, self.install[0]["bot_id"], message_id):
                    raise ObjectiveDenied
        except Exception as exc:
            raise ObjectiveDenied from exc
        if not self.objective_granted(scope) or not self.objectives.current(attempt):
            raise ObjectiveDenied
        if isinstance(operation, DocumentRequest) and not await asyncio.to_thread(
                self.objectives.document_authorized, attempt, operation):
            raise ObjectiveDenied

    async def _run_objective(self, attempt, canonical, *, lang: str = EN_DEFAULT):
        lang = normalize_locale(lang)
        obj = attempt.objective
        lane = self.lanes[int(attempt.scope.channel_id) % len(self.lanes)]
        if request := DocumentRequest.parse(obj.goal):
            return await self._run_document(attempt, canonical, lane, request, lang=lang)
        called = False

        async def before_attempt():
            nonlocal called
            if called:
                raise PolicyError("Only one model request is authorized per explicit attempt.")
            async with lane:
                await self._authorize_objective(attempt, canonical, Operation.DRAFT_PLAN)
                called = True

        brief = obj.goal[len(GOAL_PREFIX):]
        result: PlanEvidence | Block
        try:
            if self.pilot.use_profile_text_models:
                async with lane:
                    await self._authorize_objective(attempt, canonical, Operation.DRAFT_PLAN)
            answer = await self.planner._dispatch([{"role": "user", "content": PLAN_INSTRUCTION + brief}],
                                                  before_attempt=before_attempt, local_primary_only=True)
        except ObjectiveDenied:
            await asyncio.to_thread(self.objectives.settle, attempt, Block.DENIED)
            return notice(t(lang, "thread.attempt_stopped"))
        except Exception:
            result = Block.MODEL_UNAVAILABLE
        else:
            try:
                result = PlanEvidence.from_model(answer) if called else Block.MODEL_UNAVAILABLE
            except (ValueError, RecursionError):
                result = Block.INVALID_PLAN
        return await self._finish_objective(attempt, canonical, lane, Operation.RECORD_EVIDENCE, result,
            t(lang, "thread.plan_saved"), lang=lang)

    async def _run_document(self, attempt, canonical, lane, request, *, lang: str = EN_DEFAULT):
        def inspect(*, verify, previous=None):
            if (not self.objectives.document_authorized(attempt, request)
                    or not self.objective_granted(attempt.scope) or not self.objectives.current(attempt)):
                raise ObjectiveDenied
            if verify:
                return self.documents.verify(attempt.scope, request, attempt.objective.document_pin, previous)
            return self.documents.observe(attempt.scope, request)

        try:
            previous = None
            if request.operation is DocumentOperation.READ:
                async with lane:
                    await self._authorize_objective(attempt, canonical, request)
                previous = await asyncio.to_thread(inspect, verify=False)
            async with lane:
                await self._authorize_objective(attempt, canonical, request)
            result = await asyncio.to_thread(inspect, verify=True, previous=previous)
        except ObjectiveDenied:
            await asyncio.to_thread(self.objectives.settle, attempt, Block.DENIED)
            return notice(t(lang, "thread.no_evidence"))
        except DocumentChanged:
            result = Block.DOCUMENT_MISMATCH
        except (OSError, ValueError):
            result = Block.DOCUMENT_UNAVAILABLE
        return await self._finish_objective(attempt, canonical, lane, request, result,
            t(lang, "thread.document_verified"), lang=lang)

    async def _finish_objective(self, attempt, canonical, lane, operation, result, success, *, lang: str = EN_DEFAULT):
        lang = normalize_locale(lang)
        obj = attempt.objective
        async with lane:
            try:
                await self._authorize_objective(attempt, canonical, operation)
            except ObjectiveDenied:
                await asyncio.to_thread(self.objectives.settle, attempt, Block.DENIED)
                return notice(t(lang, "thread.no_evidence"))
            state = await asyncio.to_thread(self.objectives.settle, attempt, result)
            if state is None:
                return notice(t(lang, "thread.attempt_stale"))
            if not await self._edit_panel(int(obj.owner), attempt.scope, obj.session_id, canonical,
                                          thread_panel(state, True, restricted_text=True, lang=lang), objective=True):
                return notice(t(lang, "thread.panel_access_changed"))
        assert state.objective is not None
        if block := state.objective.block:
            return notice(t(lang, "thread.blocked", label=t(lang, "block." + block.name.lower())))
        return notice(success)
