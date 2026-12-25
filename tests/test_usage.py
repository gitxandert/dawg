"""Run with: python3 -m unittest discover tests"""
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import dawgd


class ClaudeUsage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("STATE_DIR", Path(tmp.name)), ("USAGE_FILE", Path(tmp.name) / "usage.json")):
            self.addCleanup(setattr, dawgd, name, getattr(dawgd, name))
            setattr(dawgd, name, value)
        self.now = time.time()

    def report(self, **limits):
        """Save one session's report of {window: (used, seconds until reset)}; return what's stored."""
        windows = dawgd.claude_windows({key: {"used_percentage": used, "resets_at": self.now + left}
                                        for key, (used, left) in limits.items()})
        dawgd.save_service_usage("claude", windows, {"usage_alerts": [80, 95]})
        return [(w["key"], w["used"]) for w in dawgd.load_usage()["services"]["claude"]["windows"]]

    def test_idle_session_does_not_erase_five_hour(self):
        self.report(five_hour=(60, 6000), seven_day=(25, 20000))
        self.assertEqual(self.report(seven_day=(26, 20000)), [("five_hour", 60), ("seven_day", 26)])
        self.assertEqual(self.report(five_hour=(10, -9000), seven_day=(26, 20000)),
                         [("five_hour", 60), ("seven_day", 26)])

    def test_new_window_replaces_the_old_one(self):
        self.report(five_hour=(60, 6000), seven_day=(25, 20000))
        self.assertEqual(self.report(five_hour=(1, 18000), seven_day=(26, 20000)),
                         [("five_hour", 1), ("seven_day", 26)])

    def test_five_hour_comes_first_whenever_it_arrives(self):
        self.report(seven_day=(25, 20000))
        self.assertEqual(self.report(five_hour=(1, 18000)), [("five_hour", 1), ("seven_day", 25)])


if __name__ == "__main__":
    unittest.main()
