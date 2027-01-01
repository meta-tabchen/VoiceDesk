"""No real GPU, drivers or model downloads required."""
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "voicedesk"))
import idle_hardware as hw


class IdleHardwareTests(unittest.TestCase):
    def setUp(self):
        hw.idle_hardware.cache_clear()
        self.addCleanup(hw.idle_hardware.cache_clear)
        self.enterContext(patch.dict(os.environ, {"VOICEDESK_OSS_CPU": "0"}))
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        self.build = self.enterContext(patch.object(hw, "version", return_value="2.11+cu128"))
        self.smi = self.enterContext(patch.object(hw.subprocess, "check_output", return_value="Sample GPU\n"))

    def test_cpu_and_disabled_devices_skip_probe(self):
        for key, value in (("VOICEDESK_OSS_CPU", "1"), ("CUDA_VISIBLE_DEVICES", ""),
                           ("CUDA_VISIBLE_DEVICES", "-1")):
            hw.idle_hardware.cache_clear()
            with patch.dict(os.environ, {key: value}):
                self.assertEqual(hw.idle_hardware(), (True, None))
        self.smi.assert_not_called()

    def test_no_torch_or_cpu_wheel(self):
        self.build.return_value = "2.11+cpu"
        self.assertEqual(hw.idle_hardware(), (True, None))
        hw.idle_hardware.cache_clear()
        self.build.side_effect = hw.PackageNotFoundError("torch")
        self.assertEqual(hw.idle_hardware(), (False, None))
        self.smi.assert_not_called()

    def test_repeat_calls_only_query_once_and_respect_device(self):
        os.environ["CUDA_VISIBLE_DEVICES"] = "2,1"
        for _ in range(5):
            self.assertEqual(hw.idle_hardware(), (True, "Sample GPU"))
        self.smi.assert_called_once()
        self.assertIn("--id=2", self.smi.call_args.args[0])

    def test_failed_probe_is_nonfatal(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("nvidia-smi", 3),
                      subprocess.CalledProcessError(1, "nvidia-smi")):
            hw.idle_hardware.cache_clear()
            self.smi.side_effect = error
            self.assertEqual(hw.idle_hardware(), (True, None))
