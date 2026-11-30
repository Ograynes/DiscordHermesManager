"""Durable thread policy. No Discord client or Hermes runtime dependencies."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Protocol, TypeVar

from .objective_documents import DocumentEvidence, DocumentOperation

class Mode(str, Enum):
    CHAT = "chat"
    PLAN = "plan"
    OBJECTIVE = "objectif"


class Phase(str, Enum):
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"
    BLOCKED = "blocked"
    COMPLETE = "complete"


class Block(str, Enum):
    DENIED = "action no longer permitted"
    FAILED = "action failed; check its effects before retrying"
    NO_PROGRESS = "no further authorized step or verification"
    LIMIT = "step limit reached with unverified criteria"
    INTERRUPTED = "interrupted step; its effects need reconciliation"
    UNSUPPORTED_GOAL = "only a 'Plan: …' goal can run without project tools"
    UNSUPPORTED_CRITERION = "only 'plan.recorded' is a verifiable criterion in this backend"
    INVALID_PLAN = "the model did not return a valid plan; no evidence was recorded"
    MODEL_UNAVAILABLE = "the restricted model request failed; no evidence was recorded"
    WORKER_REPLACED = "the worker was replaced; no inference or evidence will be retried automatically"
    DOCUMENT_UNAVAILABLE = "the approved document could not be read safely"
    DOCUMENT_MISMATCH = "the document did not match the approved SHA-256"

    @property
    def label(self) -> str:
        if self is Block.UNSUPPORTED_GOAL:
            return "use Plan: with a brief, or Read: or Verify: with an approved document ID"
        if self is Block.UNSUPPORTED_CRITERION:
            return "use exactly the criterion for the selected operation"
        return self.value


class PolicyError(Exception):
    pass


_ID = re.compile(r"[1-9][0-9]{0,19}\Z")


def snowflake(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None and int(value) < (1 << 64)


@dataclass(frozen=True)
class Scope:
    guild_id: str
    parent_id: str
    thread_id: str | None = None

    @property
    def channel_id(self) -> str:
        return self.thread_id if self.thread_id is not None else self.parent_id

    @property
    def key(self) -> str:
        return f"{self.guild_id}/{self.parent_id}/{self.thread_id or '-'}"


@dataclass(frozen=True)
class Actor:
    user_id: str
    role_ids: frozenset[str]


@dataclass(frozen=True)
class Objective:
    run_id: str
    owner: str
    goal: str
    criteria: tuple[str, ...]
    phase: Phase = Phase.RUNNING
    verified: tuple[int, ...] = ()
    steps: int = 0
    block: Block | None = None
    pending: bool = False
    blocked_on: int | None = None
    session_id: str | None = None
    attempt_id: str | None = None
    worker_id: str | None = None
    plan: tuple[str, ...] = ()
    document_pin: str | None = None
    document_evidence: DocumentEvidence | None = None


@dataclass(frozen=True)
class ThreadState:
    mode: Mode = Mode.CHAT
    revision: int = 0
    objective: Objective | None = None
    control_revision: int = 0

    @property
    def control_state(self) -> tuple[Mode, str | None, Phase | None]:
        return (self.mode, self.objective.run_id if self.objective else None,
                self.objective.phase if self.objective else None)

    @property
    def active(self) -> bool:
        return self.objective is not None and self.objective.phase in (Phase.RUNNING, Phase.PAUSED)


def set_mode(state: ThreadState, mode: Mode) -> ThreadState:
    if mode == state.mode:
        return state
    if state.active:
        raise PolicyError("Stop the current objective before changing modes.")
    return replace(state, mode=mode)


def start(state: ThreadState, run_id: str, owner: str, goal: str, criteria: str) -> ThreadState:
    lines = tuple(line.strip() for line in criteria.splitlines() if line.strip())
    goal = goal.strip()
    if state.mode != Mode.OBJECTIVE or state.active:
        raise PolicyError("Select Objectif and stop any active objective first.")
    if not (1 <= len(goal) <= 400 and 1 <= len(criteria) <= 1100
            and 1 <= len(lines) <= 5 and all(len(line) <= 200 for line in lines)
            and len({line.casefold() for line in lines}) == len(lines)):
        raise PolicyError("Enter a goal and 1–5 distinct criteria, one per line (200 characters each).")
    return replace(state, objective=Objective(run_id, owner, goal, lines))


_TRANSITIONS = {
    "pause": {Phase.RUNNING: Phase.PAUSED},
    "resume": {Phase.PAUSED: Phase.RUNNING},
    "stop": {Phase.RUNNING: Phase.STOPPED, Phase.PAUSED: Phase.STOPPED},
}


def control(state: ThreadState, action: str) -> ThreadState:
    obj = state.objective
    phase = _TRANSITIONS.get(action, {}).get(obj.phase) if obj else None
    if state.mode != Mode.OBJECTIVE or obj is None or phase is None:
        raise PolicyError("This action is not available in the current state.")
    if obj.pending and action != "stop":
        raise PolicyError("A step is pending; wait or stop and reconcile it.")
    return replace(state, objective=replace(obj, phase=phase, pending=False,
                                            block=Block.INTERRUPTED if obj.pending else None))


class Transaction:
    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def read(self, scope: Scope) -> ThreadState:
        row = self._db.execute("SELECT state FROM panel_threads WHERE scope = ?", (scope.key,)).fetchone()
        if row is None:
            return ThreadState()
        data = json.loads(row[0])
        obj = data["objective"]
        if obj is not None:
            obj["criteria"] = tuple(obj["criteria"])
            obj["verified"] = tuple(obj["verified"])
            obj["plan"] = tuple(obj.get("plan", ()))
            if evidence := obj.get("document_evidence"):
                evidence["operation"] = DocumentOperation(evidence["operation"])
                obj["document_evidence"] = DocumentEvidence(**evidence)
            obj["phase"] = Phase(obj["phase"])
            obj["block"] = Block(obj["block"]) if obj["block"] else None
        return ThreadState(Mode(data["mode"]), data["revision"], Objective(**obj) if obj else None,
                           data["control_revision"])

    def put(self, scope: Scope, state: ThreadState, update: ThreadState) -> ThreadState:
        if update == state:
            return state
        update = replace(update, revision=state.revision + 1,
                         control_revision=state.control_revision + int(update.control_state != state.control_state))
        self._db.execute(
            "INSERT INTO panel_threads VALUES (?, ?) ON CONFLICT(scope) DO UPDATE SET state = excluded.state",
            (scope.key, json.dumps(asdict(update))),
        )
        if update.control_revision != state.control_revision:
            self._db.execute("DELETE FROM panel_forms WHERE scope = ?", (scope.key,))
        return update

    def claim(self, interaction_id: str) -> bool:
        return self._db.execute("INSERT OR IGNORE INTO panel_receipts VALUES (?)", (interaction_id,)).rowcount == 1

    def open_form(self, nonce: str, scope: Scope, message_id: str, user_id: str, revision: int) -> None:
        self._db.execute("DELETE FROM panel_forms WHERE scope = ? AND message = ? AND user = ?",
                         (scope.key, message_id, user_id))
        self._db.execute("INSERT INTO panel_forms VALUES (?, ?, ?, ?, ?)",
                         (nonce, scope.key, message_id, user_id, revision))

    def consume_form(self, nonce: str, scope: Scope, message_id: str, user_id: str, revision: int) -> bool:
        return self._db.execute(
            "DELETE FROM panel_forms WHERE nonce = ? AND scope = ? AND message = ? AND user = ? AND revision = ?",
            (nonce, scope.key, message_id, user_id, revision),
        ).rowcount == 1


class ThreadStore:
    """Use a persistent server-private path; each transaction is process-safe."""

    def __init__(self, path: Path):
        self.path = path
        with self.transaction() as tx:
            tx._db.execute("CREATE TABLE IF NOT EXISTS panel_threads (scope TEXT PRIMARY KEY, state TEXT NOT NULL)")
            tx._db.execute("CREATE TABLE IF NOT EXISTS panel_receipts (id TEXT PRIMARY KEY NOT NULL)")
            tx._db.execute("CREATE TABLE IF NOT EXISTS panel_forms (nonce TEXT PRIMARY KEY NOT NULL, scope TEXT NOT NULL, "
                           "message TEXT NOT NULL, user TEXT NOT NULL, revision INTEGER NOT NULL)")

    @contextmanager
    def transaction(self, *, timeout: float = 5) -> Iterator[Transaction]:
        db = sqlite3.connect(self.path, timeout=timeout)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield Transaction(db)
        finally:
            db.close()

    def read(self, scope: Scope) -> ThreadState:
        db = sqlite3.connect(self.path)
        try:
            return Transaction(db).read(scope)
        finally:
            db.close()


@dataclass(frozen=True)
class PlanInput:
    question: str
    # Caller-provided, already authorized snapshot data, never capability handles.
    snapshots: tuple[str, ...] = ()


class TextOnlyPlanner(Protocol):
    def complete(self, data: PlanInput) -> str:
        """Dedicated text-only inference; no agent, tools, callbacks, or session writes."""
        ...


class Grants(Protocol):
    def roles_for(self, scope: Scope, user_id: str) -> frozenset[str]:
        """Resolve live guild roles; return no roles for an unmapped/inaccessible thread."""
        ...

    def allows(self, scope: Scope, user_id: str, operation: str) -> bool:
        """Recheck the current project operation grant. No implicit permission from mode."""
        ...


@dataclass(frozen=True)
class StepResult:
    # A trusted adapter marks criteria only after observing verification evidence.
    verified: tuple[int, ...] = ()
    blocked_on: int | None = None


T = TypeVar("T")


class RunPolicy:
    """Only trusted adapters call these gates, never the model directly.

    Commands must use bounded synchronous callbacks with no detached work or store
    re-entry. A running callback is not preempted; a committed pause/stop fences
    all subsequent callbacks. Never route an unrestricted agent through one callback.
    """

    def __init__(self, store: ThreadStore, grants: Grants, planner: TextOnlyPlanner | None = None,
                 *, guild_id: str, role_id: str, max_steps: int = 20):
        if max_steps < 1 or not snowflake(guild_id) or not snowflake(role_id) or guild_id == role_id:
            raise ValueError("Configure an exact guild role and positive step limit")
        self.store, self.grants, self.planner, self.max_steps = store, grants, planner, max_steps
        self.guild_id, self.role_id = guild_id, role_id

    def _thread(self, scope: Scope) -> bool:
        return scope.thread_id is not None and scope.guild_id == self.guild_id

    def _allowed(self, scope: Scope, user_id: str, operation: str) -> bool:
        try:
            return self.role_id in self.grants.roles_for(scope, user_id) and self.grants.allows(scope, user_id, operation)
        except Exception:
            return False

    def plan(self, scope: Scope, user_id: str, data: PlanInput) -> str:
        if (not self._thread(scope) or self.store.read(scope).mode != Mode.PLAN
                or self.planner is None or not self._allowed(scope, user_id, "plan.infer")):
            raise PolicyError("Text-only planning is unavailable.")
        return self.planner.complete(data)

    def chat_action(self, scope: Scope, user_id: str, operation: str, invoke: Callable[[], T]) -> T:
        with self.store.transaction() as tx:
            if (not self._thread(scope) or tx.read(scope).mode != Mode.CHAT
                    or not self._allowed(scope, user_id, operation)):
                raise PolicyError("Action is not allowed in this mode or project.")
            return invoke()

    def objective_step(self, scope: Scope, run_id: str, revision: int, operation: str,
                       invoke: Callable[[], StepResult]) -> ThreadState:
        with self.store.transaction() as tx:
            state = tx.read(scope)
            obj = state.objective
            if (not self._thread(scope) or state.mode != Mode.OBJECTIVE or obj is None
                    or obj.phase != Phase.RUNNING or obj.pending or obj.run_id != run_id
                    or state.revision != revision):
                raise PolicyError("Objective is no longer runnable at this revision.")
            if obj.steps >= self.max_steps:
                return self._block(tx, scope, state, obj, Block.LIMIT)
            reserved = tx.put(scope, state, replace(state, objective=replace(obj, pending=True)))

        # The reservation persists even if the process dies after dispatch.
        with self.store.transaction() as tx:
            state = tx.read(scope)
            if state != reserved or state.objective is None:
                raise PolicyError("Objective changed before dispatch.")
            obj = state.objective
            try:
                if not self._allowed(scope, obj.owner, operation):
                    return self._block(tx, scope, state, obj, Block.DENIED)
                result = invoke()
                if any(type(index) is not int or not 0 <= index < len(obj.criteria)
                       for index in result.verified):
                    raise ValueError("Invalid criterion index")
                verified = tuple(sorted(set(obj.verified + result.verified)))
                if result.blocked_on is not None and (type(result.blocked_on) is not int
                        or not 0 <= result.blocked_on < len(obj.criteria) or result.blocked_on in verified):
                    raise ValueError("Invalid blocked criterion index")
            except Exception:
                return self._block(tx, scope, state, replace(obj, steps=obj.steps + 1), Block.FAILED)
            obj = replace(obj, verified=verified, steps=obj.steps + 1, pending=False)
            if result.blocked_on is not None:
                return tx.put(scope, state, replace(state, objective=replace(
                    obj, phase=Phase.BLOCKED, block=Block.NO_PROGRESS, blocked_on=result.blocked_on)))
            if len(verified) == len(obj.criteria):
                obj = replace(obj, phase=Phase.COMPLETE)
            elif obj.steps >= self.max_steps:
                return self._block(tx, scope, state, obj, Block.LIMIT)
            return tx.put(scope, state, replace(state, objective=obj))

    def recover_interrupted(self, scope: Scope) -> ThreadState:
        """Supervisor-only restart reconciler; never automatically retry a reserved effect."""
        if not self._thread(scope):
            raise PolicyError("Invalid objective thread.")
        with self.store.transaction() as tx:
            state = tx.read(scope)
            obj = state.objective
            return self._block(tx, scope, state, obj, Block.INTERRUPTED) if obj and obj.pending else state

    @staticmethod
    def _block(tx: Transaction, scope: Scope, state: ThreadState, obj: Objective,
               reason: Block) -> ThreadState:
        return tx.put(scope, state, replace(state, objective=replace(
            obj, phase=Phase.BLOCKED, block=reason, pending=False)))
