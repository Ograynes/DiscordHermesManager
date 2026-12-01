from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from dhm_install.prompt_approvals import Decision, Grant, PromptApprovals, ReviewMessage, SourceMessage


class PromptApprovalTests(unittest.TestCase):
    owner = "400"
    source = SourceMessage("100", "200", "201", "401")
    review = ReviewMessage("100", "300", "301")
    text = "synthetic private message"
    audience = "a" * 64

    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.path = Path(root) / "approvals.sqlite"
        self.queue = PromptApprovals(self.path)

    def offer(self):
        return self.queue.offer(self.source, self.text, review_channel=self.review.channel_id, now=10, expires=20, audience=self.audience)

    def prepare(self):
        self.assertTrue(self.offer())
        self.assertTrue(self.queue.bind(self.source, self.review, now=11))

    def decide(self, decision=Decision.APPROVE_REPLY, *, review=None, actor=None, now=12, fetched_text=None):
        return self.queue.decide(review or self.review, decision, actor_id=actor or self.owner,
                                 current_owner_id=self.owner, now=now, fetched_text=fetched_text or self.text,
                                 audience=self.audience)

    def claim(self, source, text, *, now):
        return self.queue.claim(source, text, now=now, audience=self.audience)

    def test_owner_approves_one_exact_prompt_even_after_restart(self):
        self.prepare()
        self.assertFalse(self.offer())
        self.assertFalse(self.claim(self.source, self.text, now=11))
        self.assertIsNone(self.decide(actor="402"))
        self.assertIsNone(self.decide(review=ReviewMessage("999", "300", "301")))
        self.assertIsNone(self.decide(review=ReviewMessage("100", "302", "301")))
        self.assertIsNone(self.decide(review=ReviewMessage("100", "300", "302")))
        self.queue = PromptApprovals(self.path)
        self.assertEqual(self.decide(), self.source)
        self.assertIsNone(self.decide(Decision.APPROVE_EXECUTION))
        self.assertIsNone(self.decide(Decision.REJECT))
        self.assertFalse(self.claim(self.source, self.text + " edited", now=13))
        other = SourceMessage("100", "200", "202", self.source.author_id)
        self.assertFalse(self.claim(other, self.text, now=13))
        self.assertIs(self.claim(self.source, self.text, now=13), Grant.REPLY_ONLY)
        self.assertFalse(PromptApprovals(self.path).claim(self.source, self.text, now=14, audience=self.audience))
        self.assertNotIn(self.text.encode(), self.path.read_bytes())

    def test_rejection_and_expiration_never_release_text(self):
        self.prepare()
        self.assertEqual(self.decide(Decision.REJECT), self.source)
        self.assertIsNone(self.decide())
        self.assertFalse(self.claim(self.source, self.text, now=13))
        nxt = SourceMessage("100", "200", "202", "401")
        review = ReviewMessage("100", "300", "302")
        self.assertTrue(self.queue.offer(nxt, self.text, review_channel="300", now=10, expires=20, audience=self.audience))
        self.assertTrue(self.queue.bind(nxt, review, now=11))
        self.assertEqual(self.decide(review=review, now=19), nxt)
        self.assertFalse(self.claim(nxt, self.text, now=20))

    def test_unbound_expired_or_same_channel_card_cannot_approve(self):
        self.assertFalse(self.queue.offer(self.source, self.text, review_channel="200", now=10, expires=20, audience=self.audience))
        self.assertTrue(self.offer())
        self.assertIsNone(self.decide())
        self.assertFalse(self.queue.bind(self.source, self.review, now=20))
        self.assertIsNone(self.decide(now=20))

    def test_concurrent_clicks_and_dispatchers_only_win_once(self):
        self.prepare()
        with ThreadPoolExecutor(max_workers=8) as pool:
            decided = list(pool.map(lambda _: self.decide(Decision.APPROVE_EXECUTION), range(16)))
            claimed = list(pool.map(lambda _: self.claim(self.source, self.text, now=13), range(16)))
        self.assertEqual(decided.count(self.source), 1)
        self.assertEqual(claimed.count(Grant.EXECUTION), 1)
        self.assertEqual(claimed.count(None), 15)

    def test_purge_revokes_unclaimed_grants_and_blocks_replays(self):
        self.prepare()
        self.assertEqual(self.decide(Decision.APPROVE_EXECUTION), self.source)
        other = SourceMessage("100", "200", "202", "402")
        other_review = ReviewMessage("100", "300", "302")
        self.assertTrue(self.queue.offer(other, self.text, review_channel="300", now=10, expires=20, audience=self.audience))
        self.assertTrue(self.queue.bind(other, other_review, now=11))
        self.assertEqual(self.queue.purge("100", actor_id="402", current_owner_id=self.owner), ())
        self.assertEqual(self.queue.purge("100", actor_id=self.owner, current_owner_id=self.owner,
                                          author_id=self.source.author_id), (self.review,))
        self.assertFalse(self.claim(self.source, self.text, now=13))
        self.assertFalse(self.offer())
        self.assertEqual(self.queue.purge("100", actor_id=self.owner, current_owner_id=self.owner), (other_review,))
        self.assertIsNone(self.decide(review=other_review))
    def prepare_execution(self):
        self.prepare()
        self.assertEqual(self.decide(Decision.APPROVE_EXECUTION), self.source)
        self.assertIs(self.queue.claim(self.source, self.text, now=13, audience=self.audience,
                                       expected=Grant.EXECUTION), Grant.EXECUTION)

    def test_execution_grant_activity_close_and_no_replay(self):
        self.prepare_execution()
        now = 14
        self.assertTrue(self.queue.active_execution(self.source, self.text, now=now, revision="", audience=self.audience))
        # Restart durability: a fresh handle still sees the in-flight execution.
        self.assertTrue(PromptApprovals(self.path).active_execution(self.source, self.text, now=now, revision="",
                                                                    audience=self.audience))
        self.queue.finish_execution(self.source)
        restarted = PromptApprovals(self.path)
        self.assertFalse(restarted.active_execution(self.source, self.text, now=now, revision="", audience=self.audience))
        self.assertIsNone(restarted.claim(self.source, self.text, now=now, audience=self.audience))
        self.assertFalse(restarted.offer(self.source, self.text, review_channel="300", now=now, expires=now + 10,
                                         audience=self.audience))
        with restarted._transaction() as db:
            row = db.execute("SELECT state, digest FROM prompt_approvals WHERE guild = '100' AND message = '201'").fetchone()
        self.assertEqual(row[0], "claimed_execution")
        self.assertIsNone(row[1])

    def test_purge_and_invalidation_stop_inflight_execution(self):
        self.prepare_execution()
        now = 14
        self.assertTrue(self.queue.active_execution(self.source, self.text, now=now, revision="", audience=self.audience))
        self.assertEqual(self.queue.purge("100", actor_id="402", current_owner_id=self.owner), ())
        self.assertTrue(self.queue.active_execution(self.source, self.text, now=now, revision="", audience=self.audience))
        self.assertEqual(self.queue.purge("100", actor_id=self.owner, current_owner_id=self.owner), (self.review,))
        self.assertFalse(self.queue.active_execution(self.source, self.text, now=now, revision="", audience=self.audience))
        self.assertIsNone(self.queue.claim(self.source, self.text, now=now, audience=self.audience))
        self.assertFalse(self.queue.offer(self.source, self.text, review_channel="300", now=now, expires=now + 10,
                                          audience=self.audience))
        # Same coverage for source invalidation (edit/delete) while claimed.
        other = SourceMessage("100", "200", "202", "402")
        review = ReviewMessage("100", "300", "302")
        self.assertTrue(self.queue.offer(other, self.text, review_channel="300", now=10, expires=40,
                                         revision="", audience=self.audience))
        self.assertTrue(self.queue.bind(other, review, now=11))
        self.assertEqual(self.queue.decide(review, Decision.APPROVE_EXECUTION, actor_id=self.owner,
                                           current_owner_id=self.owner, now=12, fetched_text=self.text,
                                           audience=self.audience), other)
        self.assertIs(self.queue.claim(other, self.text, now=13, audience=self.audience, expected=Grant.EXECUTION),
                      Grant.EXECUTION)
        self.assertTrue(self.queue.active_execution(other, self.text, now=14, revision="", audience=self.audience))
        self.queue.invalidate_source("100", "200", ("202",))
        self.assertFalse(self.queue.active_execution(other, self.text, now=14, revision="", audience=self.audience))
        self.assertIsNone(self.queue.claim(other, self.text, now=14, audience=self.audience))

    def test_execution_activity_requires_exact_text_audience_revision_and_expiry(self):
        self.prepare_execution()
        self.assertFalse(self.queue.active_execution(self.source, self.text + " edited", now=14, revision="",
                                                     audience=self.audience))
        self.assertFalse(self.queue.active_execution(self.source, self.text, now=14, revision="",
                                                     audience="b" * 64))
        self.assertFalse(self.queue.active_execution(self.source, self.text, now=14, revision="other",
                                                     audience=self.audience))
        self.assertFalse(self.queue.active_execution(self.source, self.text, now=21, revision="",
                                                     audience=self.audience))
        self.assertTrue(self.queue.active_execution(self.source, self.text, now=19, revision="",
                                                    audience=self.audience))
        # A reply claim on an execution grant must not succeed and vice versa.
        self.assertIsNone(self.queue.claim(self.source, self.text, now=14, audience=self.audience,
                                           expected=Grant.REPLY_ONLY))
