import unittest
from dataclasses import replace

from metagraph_sdk.agents.consolidation import MemoryConsolidator, provenance
from metagraph_sdk.agents.lifecycle import exclusion_reason
from metagraph_sdk.agents.memory import RunMemory, RunScope
from test_integration import running_mock


def rules(client, user="u"):
    return MemoryConsolidator(RunMemory(client, RunScope(user, "s", "t"), "run"), "planner")


REVIEW = dict(author="operator", reason="verified against schedule")


class ConsolidationTests(unittest.TestCase):
    def test_review_history_and_expiry(self):
        with running_mock() as client:
            c = rules(client)
            for batch, value in [("mon", "Friday"), ("tue", "Monday")]:
                for _ in range(2):
                    c.observe(batch, "deadline", value)
            old = c.analyze("mon")[0]
            self.assertIsNone(c.current("deadline"))
            first = c.confirm(old, **REVIEW)
            self.assertEqual(provenance(first)["sources"], [list(pair) for pair in old.sources])
            self.assertEqual(c.confirm(c.analyze("mon")[0], **REVIEW), first)
            new = c.analyze("tue")[0]
            with self.assertRaises(ValueError):
                c.confirm(new, **REVIEW)
            second = c.confirm(new, replace=True, expires_at=100, **REVIEW)
            self.assertEqual(provenance(second)["previous"], [first.id, first.revision])
            self.assertEqual(c.current("deadline", first.revision), first)
            self.assertEqual(rules(client).current("deadline"), second)
            self.assertIsNone(exclusion_reason(second, 99))
            self.assertEqual(exclusion_reason(second, 100), "expired")
            for tag in ("archived", "superseded", "unverified", "expires:nan", "expires:x"):
                self.assertTrue(exclusion_reason(replace(first, tags=(tag,))))

    def test_forgery_conflict_and_foreign_review(self):
        with running_mock() as client:
            c = rules(client)
            c.observe("one", "room", "red")
            with self.assertRaises(ValueError):
                c.confirm(c.analyze("one")[0], **REVIEW)
            c.observe("one", "room", "red")
            candidate = c.analyze("one")[0]
            with self.assertRaises(ValueError):
                rules(client, "other").confirm(candidate, **REVIEW)
            with self.assertRaises(ValueError):
                c.confirm(replace(candidate, value="blue"), **REVIEW)
            c.observe("one", "room", "blue")
            for row in [candidate, *c.analyze("one")]:
                with self.assertRaises(ValueError):
                    c.confirm(row, replace=True, **REVIEW)
            self.assertIsNone(c.current("room"))

    def test_observation_waits_for_publication_in_same_process(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch

        with running_mock() as client, ThreadPoolExecutor(2) as pool:
            c = rules(client)
            for _ in range(2):
                c.observe("batch", "day", "Monday")
            candidate, = c.analyze("batch")
            writing, release, started = Event(), Event(), Event()
            original = client.put_memory

            def intercept(scope, kind, *args, **kwargs):
                if kind.value == "Semantic":
                    writing.set()
                    self.assertTrue(release.wait(5))
                return original(scope, kind, *args, **kwargs)

            def conflict():
                started.set()
                return rules(client).observe("batch", "day", "Friday")

            with patch.object(client, "put_memory", side_effect=intercept):
                confirmation = pool.submit(c.confirm, candidate, **REVIEW)
                self.assertTrue(writing.wait(5))
                other = pool.submit(conflict)
                try:
                    self.assertTrue(started.wait(5))
                    self.assertFalse(other.done())
                finally:
                    release.set()
                self.assertLess(confirmation.result().revision, other.result().revision)

    def test_batch_is_bounded_before_mutation(self):
        from metagraph_sdk.agents.memory import MemoryAccessError
        with running_mock() as client:
            c = rules(client)
            for _ in range(100):
                c.observe("full", "day", "Monday")
            head = client.get_head_revision()
            with self.assertRaises(MemoryAccessError):
                c.observe("full", "day", "Tuesday")
            self.assertEqual(client.get_head_revision(), head)
            self.assertEqual(len(c.analyze("full")[0].sources), 100)
