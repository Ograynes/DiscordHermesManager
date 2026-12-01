"""Wire-ready Discord API v10 Components V2 messages and modal callbacks."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Literal, NotRequired, TypedDict

from .i18n import EN as EN_DEFAULT, normalize_locale, t
from .modes import Mode, Phase, ThreadState

V2 = 1 << 15
EPHEMERAL = 1 << 6
PREFIX = "dhm:v1:"


class Text(TypedDict):
    type: Literal[10]
    content: str


class Button(TypedDict):
    type: Literal[2]
    style: Literal[1, 2, 4]
    label: str
    custom_id: str
    disabled: bool


class Option(TypedDict):
    label: str
    value: str
    default: bool


class Select(TypedDict):
    type: Literal[3]
    custom_id: str
    min_values: Literal[1]
    max_values: Literal[1]
    options: list[Option]
    placeholder: NotRequired[str]


class Row(TypedDict):
    type: Literal[1]
    components: list[Button] | list[Select]


class Container(TypedDict):
    type: Literal[17]
    components: list[Text | Row]


class Mentions(TypedDict):
    parse: list[str]


class Message(TypedDict):
    flags: int
    components: list[Container]
    allowed_mentions: Mentions


class Input(TypedDict):
    type: Literal[4]
    custom_id: str
    style: Literal[2]
    min_length: Literal[1]
    max_length: int
    required: Literal[True]


class Label(TypedDict):
    type: Literal[18]
    label: str
    description: str
    component: Input


class Modal(TypedDict):
    custom_id: str
    title: str
    components: list[Label]


class ModalCallback(TypedDict):
    type: Literal[9]
    data: Modal


class MessageCallback(TypedDict):
    type: Literal[4, 7]
    data: Message


Response = ModalCallback | MessageCallback


class Action(str, Enum):
    MODE = "mode"
    START = "start"
    SUBMIT = "goal"
    PAUSE = "pause"
    RESUME = "resume"
    STOP = "stop"
    REFRESH = "refresh"
    DETAILS = "details"
    CONFIG = "config"
    KANBAN = "kanban"
    EXECUTION = "execution"


def custom_id(action: Action, revision: int = 0) -> str:
    return f"{PREFIX}{action.value}:{revision}"


def button(label: str, action: Action, revision: int = 0, *, disabled: bool = False,
           style: Literal[1, 2, 4] = 2) -> Button:
    return {"type": 2, "style": style, "label": label, "custom_id": custom_id(action, revision),
            "disabled": disabled}


def message(text: str, *rows: Row, private: bool = False) -> Message:
    return {"flags": V2 | (EPHEMERAL if private else 0), "allowed_mentions": {"parse": []},
            "components": [{"type": 17, "components": [{"type": 10, "content": text}, *rows]}]}


def notice(text: str) -> MessageCallback:
    return {"type": 4, "data": message(text, private=True)}


_MODE_KEY = {Mode.CHAT: "chat", Mode.PLAN: "plan", Mode.OBJECTIVE: "objective"}


def _mode_label(lang: str, mode: Mode) -> str:
    return t(lang, f"mode.{_MODE_KEY[mode]}.label")


def _mode_description(lang: str, mode: Mode) -> str:
    return t(lang, f"mode.{_MODE_KEY[mode]}.desc")


def thread_panel(state: ThreadState, objective_available: bool, *, restricted_text: bool = False,
                 lang: str = EN_DEFAULT) -> Message:
    lang = normalize_locale(lang)
    revision = state.control_revision
    if restricted_text and state.mode == Mode.CHAT:
        text = f"{t(lang, 'thread.title')} · {_mode_label(lang, Mode.CHAT)}\n{t(lang, 'mode.chat.restricted')}"
    else:
        text = f"{t(lang, 'thread.title')} · {_mode_label(lang, state.mode)}\n{_mode_description(lang, state.mode)}"
    obj = state.objective
    if state.mode == Mode.OBJECTIVE:
        if obj:
            text += "\n" + t(lang, "thread.objective.line", phase=t(lang, f"phase.{obj.phase.value}"),
                             verified=len(obj.verified), total=len(obj.criteria), steps=obj.steps)
            if obj.block:
                criterion = (t(lang, "thread.objective.criterion", index=obj.blocked_on + 1)
                             if obj.blocked_on is not None else "")
                text += f"\n{t(lang, 'block.' + obj.block.name.lower()).capitalize()}{criterion}."
            if obj.pending:
                text += f"\n{t(lang, 'thread.objective.pending')}"
        if not objective_available:
            text += f"\n{t(lang, 'thread.objective.no_backend')}"
    menu: Select = {"type": 3, "custom_id": custom_id(Action.MODE, revision), "min_values": 1,
                    "max_values": 1, "options": [
                        {"label": _mode_label(lang, mode), "value": mode.value, "default": state.mode == mode}
                        for mode in Mode
                        if objective_available or not restricted_text or mode != Mode.OBJECTIVE]}
    buttons = [button(t(lang, "thread.button.refresh"), Action.REFRESH, revision),
               button(t(lang, "thread.button.details"), Action.DETAILS, revision)]
    rows: list[Row] = [{"type": 1, "components": [menu]}]
    if state.mode == Mode.OBJECTIVE:
        running = obj is not None and obj.phase == Phase.RUNNING
        paused = obj is not None and obj.phase == Phase.PAUSED
        pause_blocked = obj is not None and obj.pending and obj.session_id is None
        rows.append({"type": 1, "components": [
            button(t(lang, "thread.button.start"), Action.START, revision,
                   disabled=not objective_available or state.active, style=1),
            button(t(lang, "thread.button.pause"), Action.PAUSE, revision, disabled=not running or pause_blocked),
            button(t(lang, "thread.button.resume"), Action.RESUME, revision,
                   disabled=not paused or not objective_available),
            button(t(lang, "thread.button.stop"), Action.STOP, revision, disabled=not state.active, style=4),
        ]})
    rows.append({"type": 1, "components": buttons})
    return message(text, *rows)


def objective_modal(revision: int, nonce: str, *, lang: str = EN_DEFAULT) -> ModalCallback:
    lang = normalize_locale(lang)
    return {"type": 9, "data": {"title": t(lang, "modal.title"), "custom_id": f"{custom_id(Action.SUBMIT, revision)}:{nonce}",
                                "components": [
        {"type": 18, "label": t(lang, "modal.goal.label"), "description": t(lang, "modal.goal.desc"), "component": {
            "type": 4, "custom_id": "goal", "style": 2, "min_length": 1, "max_length": 400, "required": True}},
        {"type": 18, "label": t(lang, "modal.criteria.label"), "description": t(lang, "modal.criteria.desc"), "component": {
            "type": 4, "custom_id": "criteria", "style": 2, "min_length": 1, "max_length": 1100, "required": True}},
    ]}}


def config_panel(*, lang: str = EN_DEFAULT) -> Message:
    lang = normalize_locale(lang)
    return message(f"{t(lang, 'panel.config.title')}\n{t(lang, 'panel.config.body')}",
                   {"type": 1, "components": [button(t(lang, "panel.config.button"), Action.CONFIG)]})


def kanban_panel(*, lang: str = EN_DEFAULT) -> Message:
    lang = normalize_locale(lang)
    return message(f"{t(lang, 'panel.kanban.title')}\n{t(lang, 'panel.kanban.body')}",
                   {"type": 1, "components": [button(t(lang, "panel.kanban.button"), Action.KANBAN)]})


def execution_panel(*, lang: str = EN_DEFAULT) -> Message:
    lang = normalize_locale(lang)
    return message(f"{t(lang, 'panel.execution.title')}\n{t(lang, 'panel.execution.body')}",
                   {"type": 1, "components": [button(t(lang, "panel.execution.button"), Action.EXECUTION)]})


@dataclass(frozen=True)
class ConfigSummary:
    # Deliberately no raw config, secret values, or arbitrary strings.
    main_model_set: bool
    fallback_count: int


class KanbanStatus(str, Enum):
    TRIAGE = "triage"
    TODO = "todo"
    SCHEDULED = "scheduled"
    READY = "ready"
    RUNNING = "running"
    BLOCKED = "blocked"
    REVIEW = "review"
    DONE = "done"
    ARCHIVED = "archived"
    OTHER = "other statuses"


class EventKind(str, Enum):
    COMMAND = "Command"
    TOOL = "Tool"
    SUBAGENT = "Subagent"
    MODEL = "Model"
    FALLBACK = "Model fallback"


class EventResult(str, Enum):
    STARTED = "started"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class PublicEvent:
    """Project an observed runtime event onto these closed, non-sensitive fields.

    Never instantiate from model text, prompts, tool arguments or raw traces.
    Even authorized viewers get no command strings, tokens or private reasoning.
    """
    kind: EventKind
    result: EventResult


def config_view(summary: ConfigSummary, *, lang: str = EN_DEFAULT) -> str:
    lang = normalize_locale(lang)
    return (f"{t(lang, 'view.config.title')}\n"
            + t(lang, "view.config.main", value=t(lang, "yes" if summary.main_model_set else "no"))
            + f"\n{t(lang, 'view.config.fallbacks', count=summary.fallback_count)}")


def kanban_view(statuses: tuple[KanbanStatus, ...] | Mapping[KanbanStatus, int], *, lang: str = EN_DEFAULT) -> str:
    lang = normalize_locale(lang)
    counts = statuses if isinstance(statuses, Mapping) else Counter(statuses)
    if not any(counts.values()):
        return f"{t(lang, 'panel.kanban.title')}\n{t(lang, 'view.kanban.empty')}"
    return (f"{t(lang, 'panel.kanban.title')}\n" + "\n".join(
        t(lang, "view.count", label=t(lang, "view.kanban.status." + status.value), count=counts[status])
        for status in KanbanStatus if counts.get(status)))


def details_view(events: tuple[PublicEvent, ...], *, lang: str = EN_DEFAULT) -> str:
    lang = normalize_locale(lang)
    title = t(lang, "view.details.title")
    if not events:
        return f"{title}\n{t(lang, 'view.details.empty')}"
    return title + "\n" + "\n".join(
        t(lang, "view.event", kind=t(lang, "event.kind." + event.kind.value),
          result=t(lang, "event.result." + event.result.value))
        for event in events[-20:])


# États persistés de la file d'approbation (prompt-approvals.sqlite) ; jamais localisés
# comme clés, seulement comme libellés affichés.
APPROVAL_STATES = ("pending", "reply_only", "execution", "rejected",
                   "claimed_reply", "claimed_execution", "purged")


def execution_view(counts: Mapping[str, int], *, lang: str = EN_DEFAULT) -> str:
    """Projection expurgée des décisions de revue : états et compteurs, jamais de contenu."""
    lang = normalize_locale(lang)
    title = t(lang, "view.execution.title")
    if not any(counts.values()):
        return f"{title}\n{t(lang, 'view.execution.empty')}"
    return title + "\n" + "\n".join(
        t(lang, "view.count", label=t(lang, "review.state." + state), count=counts[state])
        for state in APPROVAL_STATES if counts.get(state))
