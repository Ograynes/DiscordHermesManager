"""Discord interaction round trips against a real temporary SQLite store."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

from dhm_panels.components import (EPHEMERAL, V2, Action, ConfigSummary, EventKind, EventResult,
                                   KanbanStatus, PublicEvent, config_panel, custom_id, kanban_panel, thread_panel)
from dhm_panels.modes import (Block, Mode, Objective, Phase, PlanInput, PolicyError, RunPolicy, Scope, StepResult,
                             ThreadState, ThreadStore)
from dhm_panels.routes import Binding, PanelRouter, Surface

GUILD, ROLE, USER = "100", "101", "102"
THREAD = Scope(GUILD, "200", "300")
OTHER = Scope(GUILD, "200", "301")
CONFIG = Scope(GUILD, "201")
KANBAN = Scope(GUILD, "202")
BINDINGS = {"400": Binding(THREAD, Surface.THREAD), "401": Binding(OTHER, Surface.THREAD),
            "402": Binding(CONFIG, Surface.CONFIG), "403": Binding(KANBAN, Surface.KANBAN)}


def interaction(number, action, revision=0, *, scope=THREAD, message="400", roles=(ROLE,), user=USER,
                mode=None, form=None, fields=("Ship it", "Tests pass\nDocs updated")):
    data = {"custom_id": form or custom_id(action, revision)}
    if form:
        data["components"] = [{"type": 18, "component": {"type": 4, "custom_id": name, "value": value}}
                              for name, value in zip(("goal", "criteria"), fields)]
    else:
        data["component_type"] = 3 if mode else 2
        if mode:
            data["values"] = [mode]
    return {"id": str(number), "guild_id": scope.guild_id, "channel_id": scope.channel_id,
            "type": 5 if form else 3, "message": {"id": message}, "data": data,
            "member": {"roles": list(roles), "permissions": "8", "user": {"id": user}}}


def text(response):
    return response["data"]["components"][0]["components"][0]["content"]


def objective(state: ThreadState) -> Objective:
    assert state.objective is not None
    return state.objective


class FakeGrants:
    roles = frozenset({ROLE})
    operations = frozenset({"project.edit", "plan.infer", "verify"})

    def roles_for(self, scope, user_id):
        return self.roles if scope == THREAD and user_id == USER else frozenset()

    def allows(self, scope, user_id, operation):
        return operation in self.operations


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "panels.sqlite3"
        self.store = ThreadStore(self.path)
        self.router = self.reopen()
        self.grants = FakeGrants()
        self.policy = RunPolicy(self.store, self.grants, guild_id=GUILD, role_id=ROLE)

    def reopen(self, **kwargs):
        kwargs.setdefault("objective_available", True)
        return PanelRouter(ThreadStore(self.path), BINDINGS, guild_id=GUILD, role_id=ROLE, **kwargs)

    def click(self, number, action, revision=0, *, scope=THREAD, **kwargs):
        callback = self.router.route(interaction(number, action, revision, scope=scope, **kwargs), scope)
        return json.loads(json.dumps(callback))

    def select(self, number, mode):
        state = self.store.read(THREAD)
        return self.click(number, Action.MODE, state.control_revision, mode=mode.value)

    def start_objective(self):
        self.select(500, Mode.OBJECTIVE)
        modal = self.click(501, Action.START, 1)
        self.assertEqual(modal["type"], 9)
        self.assertEqual([18, 18], [x["type"] for x in modal["data"]["components"]])
        self.assertEqual(self.click(502, Action.SUBMIT, form=modal["data"]["custom_id"])["type"], 7)
        return self.store.read(THREAD)

    def assert_private(self, response):
        self.assertEqual(response["type"], 4)
        self.assertEqual(response["data"]["flags"], V2 | EPHEMERAL)
        self.assertEqual(response["data"]["allowed_mentions"], {"parse": []})

    def test_components_wire_payloads_and_mode_round_trip(self):
        for payload in (config_panel(), kanban_panel(), thread_panel(self.store.read(THREAD), True)):
            payload = json.loads(json.dumps(payload))
            self.assertEqual(payload["flags"], 32768)
            self.assertNotIn("content", payload)
            self.assertNotIn("embeds", payload)
            parent, = payload["components"]
            self.assertEqual(parent["type"], 17)
            self.assertEqual(parent["components"][0]["type"], 10)
            for row in parent["components"][1:]:
                self.assertEqual(row["type"], 1)
                self.assertLessEqual(len(row["components"]), 5)
                for control in row["components"]:
                    self.assertLessEqual(len(control["custom_id"]), 100)
        response = self.select(500, Mode.PLAN)
        self.assertEqual(response["type"], 7)
        self.assertIn("· Plan", text(response))
        selected = response["data"]["components"][0]["components"][1]["components"][0]["options"]
        self.assertEqual([option["value"] for option in selected if option["default"]], ["plan"])
        self.assertEqual(ThreadStore(self.path).read(THREAD).mode, Mode.PLAN)
        self.assertEqual(self.store.read(OTHER).mode, Mode.CHAT)

    def test_exact_role_and_all_scope_dimensions(self):
        wrong_guild = Scope("999", THREAD.parent_id, THREAD.thread_id)
        wrong_parent = Scope(GUILD, "999", THREAD.thread_id)
        for scope, roles, message in ((THREAD, ("1010",), "400"), (THREAD, (GUILD,), "400"),
                                      (wrong_guild, (ROLE,), "400"), (wrong_parent, (ROLE,), "400"),
                                      (OTHER, (ROLE,), "400"), (THREAD, (ROLE,), "402"),
                                      (THREAD, (ROLE,), "900")):
            self.assert_private(self.click(500, Action.MODE, mode="plan", scope=scope, roles=roles, message=message))
        other = interaction(501, Action.MODE, mode="plan")
        other["channel_id"] = OTHER.thread_id
        self.assert_private(self.router.route(other, THREAD))
        self.assertEqual(self.store.read(THREAD).mode, Mode.CHAT)
        # Authorization failures did not claim the authenticated, authorized delivery's ID.
        self.assertEqual(self.select(500, Mode.PLAN)["type"], 7)
        self.assertRaises(ValueError, PanelRouter, self.store, BINDINGS, guild_id=GUILD, role_id=GUILD)

    def test_replay_stale_controls_and_namespace(self):
        self.select(500, Mode.PLAN)
        reopened = self.reopen()
        self.assert_private(reopened.route(interaction(500, Action.MODE, mode="chat", revision=1), THREAD))
        stale = reopened.route(interaction(501, Action.MODE, mode="chat"), THREAD)
        assert stale is not None
        self.assertIn("· Plan", text(stale))
        self.assertEqual(self.store.read(THREAD).mode, Mode.PLAN)
        self.assertIsNone(reopened.route({"data": {"custom_id": "foreign:v1:mode:0"}}, THREAD))
        malformed = interaction(502, Action.MODE, mode="not-a-mode")
        self.assert_private(reopened.route(malformed, THREAD))

    def test_modal_ticket_is_bound_to_actor_revision_panel_and_one_use(self):
        self.select(500, Mode.OBJECTIVE)
        modal = self.click(501, Action.START, 1)
        form = modal["data"]["custom_id"]
        self.router = self.reopen()
        self.assert_private(self.click(502, Action.SUBMIT, form=form, user="103"))
        self.assert_private(self.click(503, Action.SUBMIT, form=form.replace(":501", ":555")))
        self.assert_private(self.click(504, Action.SUBMIT, form=form, scope=OTHER, message="401"))
        self.assert_private(self.click(505, Action.SUBMIT, form=form, fields=("Ship", "Tests\ntests")))
        self.assert_private(self.click(506, Action.SUBMIT, form=form))
        self.assertIsNone(self.store.read(THREAD).objective)
        form = self.click(507, Action.START, 1)["data"]["custom_id"]
        self.assertEqual(self.click(508, Action.SUBMIT, form=form)["type"], 7)
        self.assert_private(self.click(508, Action.SUBMIT, form=form))
        obj = objective(ThreadStore(self.path).read(THREAD))
        self.assertEqual((obj.goal, obj.criteria), ("Ship it", ("Tests pass", "Docs updated")))

    def test_plan_has_no_tool_dispatch_and_fails_closed_without_inference(self):
        actions = []
        self.assertEqual(self.policy.chat_action(THREAD, USER, "project.edit", lambda: "edited"), "edited")
        self.select(500, Mode.PLAN)
        with self.assertRaises(PolicyError):
            self.policy.chat_action(THREAD, USER, "project.edit", lambda: actions.append("write"))
        with self.assertRaises(PolicyError):
            self.policy.plan(THREAD, USER, PlanInput("describe"))

        class TextInference:
            def complete(self, inputs):
                self.asserted_input = inputs
                return "1. Review the snapshot."

        planner = TextInference()
        policy = RunPolicy(self.store, self.grants, planner, guild_id=GUILD, role_id=ROLE)
        inputs = PlanInput("describe", ("authorized static snapshot",))
        self.assertEqual(policy.plan(THREAD, USER, inputs), "1. Review the snapshot.")
        self.assertEqual(planner.asserted_input, inputs)
        self.grants.roles = frozenset({"1010"})
        with self.assertRaises(PolicyError):
            policy.plan(THREAD, USER, inputs)
        with self.assertRaises(PolicyError):
            policy.objective_step(THREAD, "forged", self.store.read(THREAD).revision, "verify", lambda: StepResult())
        self.assertEqual(actions, [])

    def test_objective_lifecycle_progress_and_completion(self):
        state = self.start_objective()
        run_id = objective(state).run_id
        progress = self.policy.objective_step(THREAD, run_id, state.revision, "verify", lambda: StepResult((0,)))
        self.assertEqual(objective(progress).verified, (0,))
        self.assertEqual(progress.control_revision, state.control_revision)
        self.assert_private(self.select(503, Mode.PLAN))
        paused = self.click(504, Action.PAUSE, state.control_revision)
        self.assertIn("**Paused** · 1/2 verified", text(paused))
        state = self.store.read(THREAD)
        with self.assertRaises(PolicyError):
            self.policy.objective_step(THREAD, run_id, state.revision, "verify", lambda: StepResult((1,)))
        self.assertIn("**Running**", text(self.click(505, Action.RESUME, state.control_revision)))
        state = self.store.read(THREAD)
        completed = self.policy.objective_step(THREAD, run_id, state.revision, "verify", lambda: StepResult((1,)))
        self.assertEqual(objective(completed).phase, Phase.COMPLETE)
        self.assertIn("**Complete** · 2/2 verified", text(self.click(506, Action.REFRESH)))
        with self.assertRaises(PolicyError):
            self.policy.objective_step(THREAD, run_id, completed.revision, "verify", lambda: StepResult())

    def test_stop_fences_stale_worker_and_reopened_store(self):
        state = self.start_objective()
        self.assertIn("**Stopped**", text(self.click(503, Action.STOP, state.control_revision)))
        restarted = RunPolicy(ThreadStore(self.path), self.grants, guild_id=GUILD, role_id=ROLE)
        for revision in (state.revision, self.store.read(THREAD).revision):
            with self.assertRaises(PolicyError):
                restarted.objective_step(THREAD, objective(state).run_id, revision, "verify", self.fail)

    def test_explicit_block_stops_steps_and_names_criterion(self):
        state = self.start_objective()
        run_id = objective(state).run_id
        blocked = self.policy.objective_step(THREAD, run_id, state.revision, "verify", lambda: StepResult((0,), 1))
        self.assertEqual((objective(blocked).phase, objective(blocked).blocked_on), (Phase.BLOCKED, 1))
        self.assertIn("criterion 2", text(self.click(503, Action.REFRESH)))
        with self.assertRaises(PolicyError):
            self.policy.objective_step(THREAD, run_id, blocked.revision, "verify", self.fail)
        self.assert_private(self.click(504, Action.RESUME, blocked.control_revision))

    def test_revoked_role_blocks_without_invoking(self):
        state = self.start_objective()
        self.grants.roles = frozenset({"999"})
        blocked = self.policy.objective_step(THREAD, objective(state).run_id, state.revision, "verify", self.fail)
        self.assertEqual((objective(blocked).block, objective(blocked).steps), (Block.DENIED, 0))

    def test_ungranted_operation_blocks_without_invoking(self):
        state = self.start_objective()
        blocked = self.policy.objective_step(THREAD, objective(state).run_id, state.revision, "extra", self.fail)
        self.assertEqual((objective(blocked).block, objective(blocked).steps), (Block.DENIED, 0))

    def test_step_budget_blocks_incomplete_run(self):
        state = self.start_objective()
        policy = RunPolicy(self.store, self.grants, guild_id=GUILD, role_id=ROLE, max_steps=1)
        blocked = policy.objective_step(THREAD, objective(state).run_id, state.revision, "verify", lambda: StepResult())
        self.assertEqual((objective(blocked).block, objective(blocked).steps), (Block.LIMIT, 1))

    def test_indeterminate_interrupted_effect_is_not_retried(self):
        state = self.start_objective()
        with self.assertRaises(SystemExit):
            self.policy.objective_step(THREAD, objective(state).run_id, state.revision, "verify", sys_exit)
        reopened = ThreadStore(self.path)
        self.assertTrue(objective(reopened.read(THREAD)).pending)
        policy = RunPolicy(reopened, self.grants, guild_id=GUILD, role_id=ROLE)
        recovered = policy.recover_interrupted(THREAD)
        self.assertEqual((objective(recovered).phase, objective(recovered).block), (Phase.BLOCKED, Block.INTERRUPTED))
        with self.assertRaises(PolicyError):
            policy.objective_step(THREAD, objective(state).run_id, recovered.revision, "verify", self.fail)

    def test_two_workers_cannot_dispatch_same_step(self):
        state = self.start_objective()
        barrier = Barrier(2)
        called = []

        def effect():
            called.append("verified")
            return StepResult((0,))

        def contender():
            barrier.wait(timeout=5)
            try:
                self.policy.objective_step(THREAD, objective(state).run_id, state.revision, "verify", effect)
            except PolicyError:
                return "stale"
            return "dispatched"

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(lambda _: contender(), range(2))), ["stale", "dispatched"])
        self.assertEqual(called, ["verified"])

    def test_busy_control_retries_without_claiming_or_promising_stop(self):
        state = self.start_objective()
        entered, release = Event(), Event()

        def bounded_step():
            entered.set()
            if not release.wait(5):
                raise TimeoutError
            return StepResult((0,))

        with ThreadPoolExecutor(1) as pool:
            running = pool.submit(self.policy.objective_step, THREAD, objective(state).run_id,
                                  state.revision, "verify", bounded_step)
            try:
                self.assertTrue(entered.wait(5))
                self.assertIn("A run is busy", text(self.click(503, Action.STOP, state.control_revision)))
            finally:
                release.set()
            self.assertEqual(objective(running.result(5)).phase, Phase.RUNNING)
        self.assertIn("**Stopped**", text(self.click(503, Action.STOP, state.control_revision)))

    def test_failed_effect_is_blocked_with_redacted_error(self):
        state = self.start_objective()

        def fail():
            raise RuntimeError("secret from a backend exception")

        blocked = self.policy.objective_step(THREAD, objective(state).run_id, state.revision, "verify", fail)
        self.assertEqual((objective(blocked).phase, objective(blocked).block), (Phase.BLOCKED, Block.FAILED))
        self.assertNotIn("secret", text(self.click(503, Action.REFRESH)))

    def test_unwired_controls_do_not_claim_live_runtime(self):
        self.router = self.reopen(objective_available=False)
        self.assertIn("No objective backend", text(self.select(500, Mode.OBJECTIVE)))
        self.assert_private(self.click(501, Action.START, 1))
        self.assertIn("No data source", text(self.click(502, Action.DETAILS)))
        self.assertIsNone(self.store.read(THREAD).objective)

    def test_scoped_redacted_read_views(self):
        calls = []

        class Views:
            def configuration(self, scope, actor):
                calls.append((scope, actor.user_id))
                return ConfigSummary(True, 2)

            def kanban(self, scope, actor):
                calls.append((scope, actor.user_id))
                return (KanbanStatus.READY, KanbanStatus.BLOCKED, KanbanStatus.READY)

            def events(self, scope, actor):
                calls.append((scope, actor.user_id))
                if scope == OTHER:
                    raise ValueError("sensitive private metadata")
                return (PublicEvent(EventKind.COMMAND, EventResult.SUCCEEDED),
                        PublicEvent(EventKind.FALLBACK, EventResult.STARTED))

        self.router = self.reopen(views=Views())
        self.assert_private(self.click(500, Action.DETAILS, roles=("999",)))
        self.assert_private(self.click(501, Action.CONFIG, scope=THREAD, message="402"))
        self.assertEqual(calls, [])
        for number, action, scope, message, expected in (
            (502, Action.CONFIG, CONFIG, "402", "fallback entries: 2"),
            (503, Action.KANBAN, KANBAN, "403", "ready: 2"),
            (504, Action.DETAILS, THREAD, "400", "Model fallback: started"),
            (505, Action.DETAILS, OTHER, "401", "data source could not be read"),
        ):
            reply = self.click(number, action, scope=scope, message=message)
            self.assert_private(reply)
            self.assertIn(expected, text(reply))
            self.assertNotIn("sensitive", text(reply))
        self.assertEqual(calls, [(CONFIG, USER), (KANBAN, USER), (THREAD, USER), (OTHER, USER)])


def sys_exit():
    raise SystemExit(70)
