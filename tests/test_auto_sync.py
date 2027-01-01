"""Exercise the phone watcher with a synthetic discovery service, without a device."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "voicedesk"))
from auday_auto_sync import AutoSync


class WatcherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.services = ["test-phone"]
        self.phone = dict(snapshot="two", access="text-and-audio-read-only")
        self.local = dict(snapshot="one", verified=2, assetCount=2)
        self.syncs, self.processed = [], []
        self.busy = False
        self.watcher = AutoSync(tmp.name, self.cli, self.syncs.append,
                                lambda: self.busy, lambda: self.local,
                                lambda: self.processed.append(True))
        self.watcher.connection.parent.mkdir(parents=True)
        self.watcher.connection.write_text('{"service":"test-phone"}', encoding="utf8")
        self.watcher.configure(True)

    def cli(self, action, *args, **kwargs):
        if action == "discover":
            return dict(services=self.services)
        self.assertEqual(action, "status")
        return dict(phone=self.phone)

    def test_incremental_then_resume_only_missing(self):
        self.watcher.tick(0)
        self.local.update(snapshot="two", verified=1)
        self.watcher.tick(61)
        self.local.update(verified=2)
        self.watcher.tick(122)
        self.assertEqual(self.syncs, ["incremental", "resume-audio"])
        self.assertEqual(self.processed, [True])

    def test_no_duplicate_or_text_only_download(self):
        self.busy = True
        self.watcher.tick(0)
        self.busy = False
        self.phone["access"] = "text"
        self.watcher.tick(61)
        self.assertEqual(self.watcher.status()["state"], "scope_wait")
        self.assertFalse(self.syncs)

    def test_disconnected_only_verified_audio_triggers_processing(self):
        self.services.clear()
        self.local["verified"] = 1
        self.watcher.tick(0)
        self.assertFalse(self.processed)
        self.local["verified"] = 2
        self.watcher.tick(61)
        self.assertEqual(self.processed, [True])
        self.assertFalse(self.syncs)

    def test_opt_out(self):
        self.watcher.configure(False)
        self.watcher.tick(0)
        self.assertFalse(self.syncs)
        self.assertFalse(self.processed)


if __name__ == "__main__":
    unittest.main()
