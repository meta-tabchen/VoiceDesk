"""Speaker eligibility tests using manufactured coordinate vectors only."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"voicedesk"))
from unittest.mock import patch

import numpy as np
import auto_reference


class AutoReferenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.history = self.root / "history.sqlite"
        self.vector = np.zeros((2, 192), dtype=np.float32)
        self.vector[:, 0] = 1
        self.enterContext(patch.object(auto_reference, "_extract", return_value=(0, 1.0, self.vector)))

    def accept(self, sid, *sources):
        return auto_reference.accept(self.history, sid, [
            dict(sha=source, start=0, end=5, path=str(self.root / f"{source}.wav"))
            for source in sources
        ])

    def test_repeated_source_does_not_activate_profile(self):
        result = self.accept("a", "clip-a", "clip-a")
        self.assertEqual((result["active"], result["pending"]), (0, 1))
        self.assertIsNone(auto_reference.match(self.history, self.vector))
        self.assertEqual(self.accept("a", "clip-b")["active"], 2)
        self.assertEqual(auto_reference.match(self.history, self.vector)["sid"], "a")

    def test_query_source_and_ineligible_identities_are_excluded(self):
        self.accept("a", "clip-a", "clip-b")
        self.assertIsNone(auto_reference.match(self.history, self.vector, exclude_sha="clip-a"))
        self.assertIsNone(auto_reference.match(self.history, self.vector, allowed={"b"}))
        self.assertEqual(auto_reference.match(self.history, self.vector, exclude_sha="clip-c")["votes"], 2)

    def test_conflicting_registration_and_forget(self):
        self.accept("a", "clip-a", "clip-b")
        conflict = self.accept("b", "clip-c", "clip-d")
        self.assertEqual(conflict["active"], 0)
        self.assertEqual(conflict["conflicts"], ["a"])
        self.assertEqual(auto_reference.forget(self.history, "a"), 2)
        self.assertNotIn("a", auto_reference.summary(self.history))
        self.assertIsNone(auto_reference.match(self.history, self.vector))

    def test_malformed_and_disagreeing_vectors_do_not_match(self):
        self.accept("a", "clip-a", "clip-b")
        matcher = auto_reference.make_matcher(self.history)
        disagree = self.vector.copy()
        disagree[1, :] *= -1
        for vector in (None, [0], np.zeros_like(self.vector), np.full_like(self.vector, np.nan), disagree):
            with self.subTest(vector=type(vector).__name__):
                self.assertIsNone(matcher(vector))
