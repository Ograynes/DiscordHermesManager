"""Routes for an authenticated Discord interaction delivery adapter."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from .components import (PREFIX, Action, ConfigSummary, KanbanStatus, MessageCallback,
                         PublicEvent, Response, config_view, details_view, execution_view, kanban_view,
                         notice, objective_modal, thread_panel)
from .i18n import EN as EN_DEFAULT, normalize_locale, policy_text, t
from .modes import Actor, Mode, PolicyError, Scope, ThreadState, ThreadStore, control, set_mode, snowflake, start
from .objective import ObjectiveLedger


class Surface(str, Enum):
    THREAD = "thread"
    CONFIG = "config"
    KANBAN = "kanban"
    PROJECTS = "projects"
    EXTENSIONS = "extensions"
    EXECUTION = "execution"


@dataclass(frozen=True)
class Binding:
    scope: Scope
    surface: Surface


class Bindings(Protocol):
    def get(self, message_id: str, /) -> Binding | None:
        """Return only canonical plugin panel messages from provisioning/registration."""
        ...


class Views(Protocol):
    def configuration(self, scope: Scope, actor: Actor) -> ConfigSummary | None:
        """Use the configured profile's native model/fallback settings only."""
        ...

    def kanban(self, scope: Scope, actor: Actor) -> tuple[KanbanStatus, ...] | Mapping[KanbanStatus, int] | None:
        """Return status projections for the mapped board; never the global/default board."""
        ...

    def execution(self, scope: Scope, actor: Actor) -> Mapping[str, int] | None:
        """Return redacted review/execution decision counts for the provisioned server, or None."""
        ...

    def events(self, scope: Scope, actor: Actor) -> tuple[PublicEvent, ...] | None:
        """Return only chronological projections of observed events for the mapped session."""
        ...


@dataclass(frozen=True)
class Click:
    id: str
    message_id: str
    actor: Actor
    action: Action
    revision: int
    mode: Mode | None = None
    nonce: str | None = None
    fields: tuple[str, str] | None = None


_REVISION = re.compile(r"(?:0|[1-9][0-9]{0,17})\Z")


def _id(value: object) -> str:
    if not isinstance(value, str) or not snowflake(value):
        raise ValueError("Invalid snowflake")
    return value


def _dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    return value


def _fields(value: object) -> tuple[str, str]:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("Expected two modal labels")
    fields: dict[str, str] = {}
    for raw in value:
        label = _dict(raw)
        if label.get("type") != 18:
            raise ValueError("Expected a label")
        field = _dict(label.get("component"))
        name, text = field.get("custom_id"), field.get("value")
        if (field.get("type") != 4 or not isinstance(name, str) or name not in ("goal", "criteria")
                or name in fields or not isinstance(text, str) or len(text) > 1100):
            raise ValueError("Invalid field")
        fields[name] = text
    return fields["goal"], fields["criteria"]


def _decode(raw: Mapping[str, object], data: dict[str, object], scope: Scope) -> Click:
    if raw.get("guild_id") != scope.guild_id or raw.get("channel_id") != scope.channel_id:
        raise ValueError("Scope mismatch")
    parts = str(data["custom_id"])[len(PREFIX):].split(":")
    if len(parts) not in (2, 3) or not _REVISION.fullmatch(parts[1]):
        raise ValueError("Invalid custom ID")
    action, revision = Action(parts[0]), int(parts[1])
    member = _dict(raw.get("member"))
    roles = member.get("roles")
    if not isinstance(roles, list):
        raise ValueError("Missing guild role data")
    actor = Actor(_id(_dict(member.get("user")).get("id")), frozenset(_id(role) for role in roles))
    interaction_id = _id(raw.get("id"))
    message_id = _id(_dict(raw.get("message")).get("id"))
    if action == Action.SUBMIT:
        if raw.get("type") != 5 or len(parts) != 3:
            raise ValueError("Expected modal submit")
        return Click(interaction_id, message_id, actor, action, revision, nonce=_id(parts[2]),
                     fields=_fields(data.get("components")))
    if raw.get("type") != 3 or len(parts) != 2:
        raise ValueError("Expected message component")
    if action == Action.MODE:
        values = data.get("values")
        if data.get("component_type") != 3 or not isinstance(values, list) or len(values) != 1:
            raise ValueError("Expected one selected mode")
        if not isinstance(values[0], str):
            raise ValueError("Invalid selected mode")
        return Click(interaction_id, message_id, actor, action, revision, mode=Mode(values[0]))
    if data.get("component_type") != 2:
        raise ValueError("Expected button")
    return Click(interaction_id, message_id, actor, action, revision)


_SHARED = {Action.CONFIG: Surface.CONFIG, Action.KANBAN: Surface.KANBAN, Action.EXECUTION: Surface.EXECUTION}
_NO_ACCESS = "These controls are unavailable here or you do not have the configured role."
_NO_VIEW = "No data source is connected for this panel."


class PanelRouter:
    """Pure payload replies plus durable state; neither runs Hermes nor posts to Discord.

    The adapter must authenticate Discord transport and resolve the true parent of
    each thread before calling route. Never use client values to build a binding.
    """

    def __init__(self, store: ThreadStore | None, bindings: Bindings, *, guild_id: str, role_id: str,
                 views: Views | None = None, objective_available: bool = False, restricted_text: bool = False,
                 objective: tuple[ObjectiveLedger, str] | None = None):
        if not snowflake(guild_id) or not snowflake(role_id) or guild_id == role_id:
            raise ValueError("Configure a guild and its exact non-@everyone role ID")
        self.store, self.bindings, self.guild_id, self.role_id = store, bindings, guild_id, role_id
        self.views, self.objective_available = views, objective_available or objective is not None
        self.restricted_text = restricted_text
        self.objective = objective

    def route(self, raw: Mapping[str, object], observed: Scope | None, *, lang: str = EN_DEFAULT) -> Response | None:
        """None means not our namespace; an invalid owned interaction is denied privately.

        `lang` is the Discord locale of the private interaction (or the source message
        language for message-driven replies); persisted keys never depend on it.
        """
        lang = normalize_locale(lang)
        denied, no_view = t(lang, "notice.denied"), t(lang, "notice.no_view")
        data = raw.get("data")
        custom = data.get("custom_id") if isinstance(data, dict) else None
        if not isinstance(custom, str) or not custom.startswith(PREFIX):
            return None
        if observed is None or observed.guild_id != self.guild_id or len(custom) > 100:
            return notice(denied)
        try:
            click = _decode(raw, _dict(data), observed)
        except (KeyError, TypeError, ValueError):
            return notice(t(lang, "notice.invalid"))
        if self.role_id not in click.actor.role_ids:
            return notice(denied)
        binding = self.bindings.get(click.message_id)
        surface = _SHARED.get(click.action, Surface.THREAD)
        if (binding is None or binding.scope != observed or binding.surface != surface
                or (surface == Surface.THREAD and (observed.thread_id is None or self.store is None))
                or (surface in (Surface.CONFIG, Surface.EXECUTION) and observed.thread_id is not None)):
            return notice(denied)
        if self.store is None:
            # Landing views are idempotent reads; no thread state or receipts are required.
            return self._read_view(click, observed, lang)
        try:
            return self._handle(click, observed, lang)
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return notice(t(lang, "notice.busy"))
            raise

    def _handle(self, click: Click, observed: Scope, lang: str) -> Response:
        # No backend work under the SQLite write lock for read-only views.
        store = self.store
        assert store is not None
        with store.transaction(timeout=0.25) as tx:
            if not tx.claim(click.id):
                return notice(t(lang, "notice.already"))
            if click.action not in (Action.CONFIG, Action.KANBAN, Action.EXECUTION, Action.DETAILS):
                state = tx.read(observed)
                if click.action == Action.SUBMIT and state.control_revision != click.revision:
                    return notice(t(lang, "notice.form"))
                if click.action == Action.REFRESH or state.control_revision != click.revision:
                    return self._update(state, lang)
                try:
                    if click.action == Action.START:
                        if not self.objective_available:
                            raise PolicyError("No objective backend is connected.")
                        if state.mode != Mode.OBJECTIVE or state.active:
                            raise PolicyError("Select Objectif and stop any active objective first.")
                        tx.open_form(click.id, observed, click.message_id, click.actor.user_id, click.revision)
                        return objective_modal(click.revision, click.id, lang=lang)
                    if click.action == Action.SUBMIT:
                        if not self.objective_available:
                            raise PolicyError("No objective backend is connected.")
                        if (click.nonce is None or click.fields is None or not tx.consume_form(
                                click.nonce, observed, click.message_id, click.actor.user_id, click.revision)):
                            raise PolicyError("This form is not available. Open Start again.")
                        update = start(state, click.id, click.actor.user_id, *click.fields)
                        if self.objective is not None:
                            ledger, sid = self.objective
                            update = ledger.arm(update, sid, click.id, scope=observed)
                    elif click.action == Action.MODE and click.mode is not None:
                        if self.restricted_text and click.mode == Mode.OBJECTIVE and self.objective is None:
                            raise PolicyError("This thread does not have an objective grant.")
                        update = set_mode(state, click.mode)
                    else:
                        if click.action == Action.RESUME and not self.objective_available:
                            raise PolicyError("No objective backend is connected.")
                        if self.objective is not None:
                            ledger, sid = self.objective
                            update = ledger.control(state, sid, click.actor.user_id, click.action.value, click.id,
                                                    scope=observed)
                        elif self.restricted_text:
                            raise PolicyError("This thread does not have an objective grant.")
                        else:
                            update = control(state, click.action.value)
                    return self._update(tx.put(observed, state, update), lang)
                except PolicyError as exc:
                    return notice(policy_text(lang, str(exc)))
        return self._read_view(click, observed, lang)

    def _update(self, state: ThreadState, lang: str) -> MessageCallback:
        return {"type": 7, "data": thread_panel(state, self.objective_available,
                                                  restricted_text=self.restricted_text, lang=lang)}

    def _read_view(self, click: Click, scope: Scope, lang: str) -> MessageCallback:
        if self.views is None:
            return notice(t(lang, "notice.no_view"))
        try:
            if click.action == Action.CONFIG:
                config = self.views.configuration(scope, click.actor)
                return notice(config_view(config, lang=lang) if config is not None else t(lang, "notice.no_view"))
            if click.action == Action.KANBAN:
                statuses = self.views.kanban(scope, click.actor)
                return notice(kanban_view(statuses, lang=lang) if statuses is not None else t(lang, "notice.no_view"))
            if click.action == Action.EXECUTION:
                counts = self.views.execution(scope, click.actor)
                return notice(execution_view(counts, lang=lang) if counts is not None else t(lang, "notice.no_view"))
            events = self.views.events(scope, click.actor)
            text = details_view(events, lang=lang) if events is not None else t(lang, "notice.no_view")
            if self.objective is not None:
                ledger, sid = self.objective
                evidence = ledger.evidence(scope, sid, click.actor.user_id)
                if evidence:
                    lines = [f"{i}. `{step}`" for i, step in enumerate(
                        (item.replace("`", "'").replace("@", "＠") for item in evidence), 1)]
                    text += f"\n\n{t(lang, 'thread.evidence.plan')}\n" + "\n".join(lines)
                document = ledger.document_evidence(scope, sid, click.actor.user_id, click.revision)
                if document:
                    text += "\n\n" + t(lang, "thread.evidence.document", operation=document.operation.value,
                                       size=document.size, sha256=document.sha256)
            return notice(text)
        except Exception:
            return notice(t(lang, "notice.read_failed"))
