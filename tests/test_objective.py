"""Objective ledger and untrusted text schema, without the optional Hermes runtime."""

import sys
import tempfile
import types
import unittest
from pathlib import Path

if "dhm_plugin" not in sys.modules:
    pkg = types.ModuleType("dhm_plugin")
    pkg.__path__ = [str(Path(__file__).resolve().parents[1])]
    sys.modules["dhm_plugin"] = pkg

from dhm_plugin.dhm_panels.modes import Block, Mode, Phase, PolicyError, Scope, ThreadState, ThreadStore, start
from dhm_plugin.dhm_panels.objective import ObjectiveLedger, PlanEvidence


class ObjectiveLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = ThreadStore(Path(tmp.name) / "thread.db")
        self.scope = Scope("101", "201", "301")
        self.ledger = ObjectiveLedger(self.store)
        initial = start(ThreadState(Mode.OBJECTIVE), "401", "501", "Plan: Write a draft", "plan.recorded")
        with self.store.transaction() as tx:
            tx.put(self.scope, tx.read(self.scope), self.ledger.arm(initial, "bound-session", "401"))

    def control(self, action, interaction, *, owner="501", session="bound-session"):
        with self.store.transaction() as tx:
            state = tx.read(self.scope)
            return tx.put(self.scope, state, self.ledger.control(state, session, owner, action, interaction))

    def test_evidence_is_bound_to_authorized_scope_session_and_owner(self):
        self.assertIsNone(self.ledger.attempt(Scope("101", "202", "301"), "401"))
        attempt = self.ledger.attempt(self.scope, "401")
        self.assertIsNotNone(attempt)
        with self.assertRaises(PolicyError):
            self.control("stop", "402", owner="502")
        with self.assertRaises(PolicyError):
            self.control("stop", "403", session="other-session")
        self.ledger.settle(attempt, PlanEvidence.from_model('{"steps":["Write a draft"]}'))
        self.assertEqual(self.ledger.evidence(self.scope, "bound-session", "501"), ("Write a draft",))
        self.assertEqual(self.ledger.evidence(self.scope, "bound-session", "502"), ())
        self.assertEqual(self.ledger.evidence(self.scope, "other-session", "501"), ())
        self.assertEqual(self.store.read(self.scope).objective.verified, (0,))

    def test_persisted_attempt_budget_bounds_manual_resume(self):
        old = self.ledger.attempt(self.scope, "401")
        for i in range(3):
            self.control("pause", f"50{i}")
            self.control("resume", f"60{i}")
        self.assertIsNone(self.ledger.settle(old, PlanEvidence.from_model('{"steps":["Stale"]}')))
        obj = self.store.read(self.scope).objective
        self.assertEqual((obj.phase, obj.block, obj.steps, obj.verified), (Phase.BLOCKED, Block.LIMIT, 3, ()))

    def test_only_plan_data_has_a_valid_schema(self):
        for text in (
            '{"steps":["ok"], "verified":[0]}', '{"steps":["ok"], "steps":["again"]}',
            '{"steps":["a", "A"]}', '{"steps":["line\\nbreak"]}', '{"steps":[{"shell":"test"}]}',
            '{"steps":[]}', 'finished',
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                PlanEvidence.from_model(text)
        self.assertEqual(PlanEvidence.from_model('{"steps":[" Read docs ", "Write summary"]}').steps,
                         ("Read docs", "Write summary"))
