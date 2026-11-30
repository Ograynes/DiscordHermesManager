"""Objective ledger and untrusted text schema, without the optional Hermes runtime."""

import hashlib
import json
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
from dhm_plugin.dhm_panels.objective_documents import DocumentChanged, DocumentRequest, ProjectDocuments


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


class StagedDocumentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.scope = Scope("101", "201", "301")
        self.docs = ProjectDocuments(base)
        directory = base / "objectif-docs" / self.scope.key
        directory.mkdir(parents=True)
        self.grant = directory / "guide.json"
        self.file = directory / "guide.md"
        body = b"# Approved guide\n"
        self.file.write_bytes(body)
        self.digest = hashlib.sha256(body).hexdigest()
        self.manifest = {"owner_id": "501", "sha256": self.digest, "operations": ["document.sha256"]}
        self.grant.write_text(json.dumps(self.manifest), encoding="utf-8")
        self.request = DocumentRequest.parse("Verify: guide")
        assert self.request is not None

    def test_verify_does_not_require_read_grant_and_observes_current_bytes(self):
        self.assertEqual(self.docs.pin(self.scope, "501", self.request), self.digest)
        read = DocumentRequest.parse("Read: guide")
        assert read is not None
        self.assertIsNone(self.docs.pin(self.scope, "501", read))
        self.assertEqual(self.docs.verify(self.scope, self.request, self.digest).sha256, self.digest)
        self.file.write_bytes(b"# Updated guide\n")
        with self.assertRaises(DocumentChanged):
            self.docs.verify(self.scope, self.request, self.digest)

    def test_malformed_or_untrusted_grants_fail_closed(self):
        valid = json.dumps(self.manifest)
        for raw in (valid[:-1] + ', "owner_id": "501"}',
                    json.dumps({**self.manifest, "operations": ["document.sha256", "unknown"]}),
                    json.dumps({**self.manifest, "sha256": self.digest.upper()})):
            with self.subTest(raw=raw):
                self.grant.write_text(raw, encoding="utf-8")
                self.assertIsNone(self.docs.pin(self.scope, "501", self.request))
        self.grant.write_text(valid, encoding="utf-8")
        self.grant.chmod(0o660)
        self.assertIsNone(self.docs.pin(self.scope, "501", self.request))
