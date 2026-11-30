"""Wire-ready Discord API v10 Components V2 messages and modal callbacks."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Literal, NotRequired, TypedDict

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


_MODE_LABELS = {Mode.CHAT: "Chat", Mode.PLAN: "Plan", Mode.OBJECTIVE: "Objectif"}
_MODE_DESCRIPTIONS = {
    Mode.CHAT: "Actions limited to current project permissions.",
    Mode.PLAN: "Text-only planning. No agent tools or project writes.",
    Mode.OBJECTIVE: "Runs against explicit criteria, using only permitted actions.",
}


def thread_panel(state: ThreadState, objective_available: bool, *, restricted_text: bool = False) -> Message:
    revision = state.control_revision
    text = f"## Conversation · {_MODE_LABELS[state.mode]}\n{_MODE_DESCRIPTIONS[state.mode]}"
    if restricted_text and state.mode == Mode.CHAT:
        text = "## Conversation · Chat\nText replies only. No agent tools or project writes."
    obj = state.objective
    if state.mode == Mode.OBJECTIVE:
        if obj:
            text += f"\n**{obj.phase.value.title()}** · {len(obj.verified)}/{len(obj.criteria)} verified · {obj.steps} steps"
            if obj.block:
                criterion = f" (criterion {obj.blocked_on + 1})" if obj.blocked_on is not None else ""
                text += f"\n{obj.block.label.capitalize()}{criterion}."
            if obj.pending:
                text += "\nA step is pending."
        if not objective_available:
            text += "\nNo objective backend is connected."
    menu: Select = {"type": 3, "custom_id": custom_id(Action.MODE, revision), "min_values": 1,
                    "max_values": 1, "options": [
                        {"label": label, "value": mode.value, "default": state.mode == mode}
                        for mode, label in _MODE_LABELS.items()
                        if objective_available or not restricted_text or mode != Mode.OBJECTIVE]}
    buttons = [button("Refresh", Action.REFRESH, revision), button("Details", Action.DETAILS, revision)]
    rows: list[Row] = [{"type": 1, "components": [menu]}]
    if state.mode == Mode.OBJECTIVE:
        running = obj is not None and obj.phase == Phase.RUNNING
        paused = obj is not None and obj.phase == Phase.PAUSED
        pause_blocked = obj is not None and obj.pending and obj.session_id is None
        rows.append({"type": 1, "components": [
            button("Start", Action.START, revision, disabled=not objective_available or state.active, style=1),
            button("Pause", Action.PAUSE, revision, disabled=not running or pause_blocked),
            button("Resume", Action.RESUME, revision, disabled=not paused or not objective_available),
            button("Stop", Action.STOP, revision, disabled=not state.active, style=4),
        ]})
    rows.append({"type": 1, "components": buttons})
    return message(text, *rows)


def objective_modal(revision: int, nonce: str) -> ModalCallback:
    return {"type": 9, "data": {"title": "Start an objective", "custom_id": f"{custom_id(Action.SUBMIT, revision)}:{nonce}",
                                "components": [
        {"type": 18, "label": "Goal", "description": "Plan: <brief>, Read: <approved ID>, or Verify: <approved ID>.", "component": {
            "type": 4, "custom_id": "goal", "style": 2, "min_length": 1, "max_length": 400, "required": True}},
        {"type": 18, "label": "Success criteria", "description": "Use plan.recorded, document.read, or document.sha256, respectively.", "component": {
            "type": 4, "custom_id": "criteria", "style": 2, "min_length": 1, "max_length": 1100, "required": True}},
    ]}}


def config_panel() -> Message:
    return message("## Hermes configuration\nOpen private model and fallback controls for this profile.",
                   {"type": 1, "components": [button("Configuration", Action.CONFIG)]})


def kanban_panel() -> Message:
    return message("## Kanban\nInspect status counts for the linked board. Manage tasks in Hermes.",
                   {"type": 1, "components": [button("Board status", Action.KANBAN)]})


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


def config_view(summary: ConfigSummary) -> str:
    return (f"## Profile configuration\nMain model configured: {'yes' if summary.main_model_set else 'no'}"
            f"\nConfigured fallback entries: {summary.fallback_count}")


def kanban_view(statuses: tuple[KanbanStatus, ...] | Mapping[KanbanStatus, int]) -> str:
    counts = statuses if isinstance(statuses, Mapping) else Counter(statuses)
    if not any(counts.values()):
        return "## Kanban\nNo tasks in the scoped board snapshot."
    return "## Kanban\n" + "\n".join(f"- {status.value}: {counts[status]}"
                                      for status in KanbanStatus if counts.get(status))


def details_view(events: tuple[PublicEvent, ...]) -> str:
    return ("## Redacted execution activity\n" + "\n".join(
        f"- {event.kind.value}: {event.result.value}" for event in events[-20:])) if events else (
        "## Redacted execution activity\nNo recorded events for this thread.")
