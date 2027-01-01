"""Machine settings and hotwords must work on an empty, portable installation."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"voicedesk"))
from unittest.mock import patch

import local_settings
import voice_terms


class LocalSettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.root / "setup.json"
        self.enterContext(patch.object(local_settings, "ROOT", self.root))
        self.enterContext(patch.object(local_settings, "FILE", self.config))

    def test_defaults_stay_in_the_installation_and_reading_does_not_create_files(self):
        cfg = local_settings.read()
        self.assertEqual([cfg[key] for key in ("models_dir", "auday_cli", "sync_python")], [""] * 3)
        models, cli, python = local_settings.resolve(cfg)
        self.assertEqual(models, self.root / "models")
        self.assertTrue(cli.is_relative_to(self.root))
        self.assertTrue(python.is_relative_to(self.root))
        self.assertFalse(self.config.exists())

    def test_utf8_bom_and_partial_overrides(self):
        model_root = self.root / "custom weights"
        cfg = {"models_dir": str(model_root), "auday_cli": "tools/sync.py", "media_tags": ["示例节目"]}
        self.config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8-sig")
        loaded = local_settings.read()
        self.assertEqual(loaded["media_tags"], cfg["media_tags"])
        self.assertEqual(loaded["sync_python"], "")
        self.assertEqual(local_settings.resolve(loaded)[:2], (model_root, self.root / "tools/sync.py"))


class HotwordTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(voice_terms, "FILE", root / "terms.json"))

    def test_empty_install_and_clear_do_not_inject_any_prompt(self):
        self.assertEqual(voice_terms.fetch(), {"lines": [], "revision": "0"})
        self.assertEqual(voice_terms.params(), {})
        saved = voice_terms.save(["example"], "0")
        voice_terms.save([], saved["revision"])
        self.assertEqual(voice_terms.params(), {})

    def test_normalize_arrows_and_deduplicate_prompt_targets(self):
        lines = ["  ", "示列 -> 示例", "示利 → 示例", "C++"]
        saved = voice_terms.save(lines, "0")
        self.assertEqual(voice_terms.fetch(), saved)
        self.assertEqual(voice_terms.parse(saved["lines"]), {"示列": "示例", "示利": "示例", "C++": "C++"})
        prompt = voice_terms.params()["prompt"]
        self.assertEqual(prompt.count("示例"), 1)
        self.assertIn("C++", prompt)
        self.assertNotIn("示列", prompt)

    def test_stale_edit_cannot_overwrite_existing_words(self):
        first = voice_terms.save(["example"], "0")
        with self.assertRaises(ValueError):
            voice_terms.save(["stale"], "0")
        self.assertEqual(voice_terms.fetch(), first)

    def test_invalid_rules_leave_saved_revision_intact(self):
        first = voice_terms.save(["initial"], "0")
        invalid = [
            ["a->b", "a->c"], ["a->b->c"], ["→missing"], ["a" * 33],
            [str(i) for i in range(51)], [f"{i:02d}" + "x" * 29 for i in range(16)],
        ]
        for lines in invalid:
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                voice_terms.save(lines, first["revision"])
            self.assertEqual(voice_terms.fetch(), first)
