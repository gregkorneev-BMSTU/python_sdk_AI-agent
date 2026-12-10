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
