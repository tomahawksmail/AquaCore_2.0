"""Software-only Pump 2 reboot interlock regression checks.

No hardware is energized by these tests. They also document the important
limitation: GPIO cannot be held OFF before the kernel/worker claims its line.
"""
import os
from pathlib import Path
import tempfile
import unittest

from pump2_boot_safety import disarm_for_new_worker, is_armed

ROOT = Path(__file__).resolve().parents[1]


class Pump2RebootSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file = str(Path(self.tmp.name) / "control" / "pump2-armed")
        self.uid = os.getuid()

    def test_worker_reset_requires_explicit_new_arm(self):
        disarm_for_new_worker(self.file, owner_uid=self.uid)
        self.assertFalse(is_armed(self.file, owner_uid=self.uid))
        Path(self.file).touch(mode=0o600)
        os.chmod(self.file, 0o600)
        self.assertTrue(is_armed(self.file, owner_uid=self.uid))
        disarm_for_new_worker(self.file, owner_uid=self.uid)
        self.assertFalse(is_armed(self.file, owner_uid=self.uid))

    def test_unsafe_markers_do_not_arm(self):
        disarm_for_new_worker(self.file, owner_uid=self.uid)
        Path(self.file).touch()
        os.chmod(self.file, 0o644)
        self.assertFalse(is_armed(self.file, owner_uid=self.uid))
        os.chmod(self.file, 0o600)
        self.assertTrue(is_armed(self.file, owner_uid=self.uid))
        os.chmod(Path(self.file).parent, 0o755)
        self.assertFalse(is_armed(self.file, owner_uid=self.uid))

    def test_symlink_not_allowed(self):
        disarm_for_new_worker(self.file, owner_uid=self.uid)
        target = Path(self.tmp.name) / "target"
        target.write_text("", encoding="ascii")
        os.chmod(target, 0o600)
        os.symlink(target, self.file)
        self.assertFalse(is_armed(self.file, owner_uid=self.uid))

    def test_source_does_not_poll_pump2_until_armed_and_stable(self):
        source = (ROOT / "relay_controller.py").read_text(encoding="utf8")
        self.assertIn("disarm_for_new_worker()", source)
        self.assertIn("armed = is_armed()", source)
        self.assertIn("if not armed:", source)
        self.assertIn("pump2.off(status=\"interrupted\")", source)
        self.assertIn("elif time.monotonic() - worker_started >= PUMP2_STARTUP_LOCK_SECONDS:", source)
        self.assertIn("PUMP2_STARTUP_LOCK_SECONDS = 60", source)
        self.assertIn("pump2.poll()", source)
        self.assertIn("fertilizer_manual_processed_id=GREATEST(", source)
        self.assertIn("fertilizer_pulse_state IN ('queued','stop_requested')", source)
        self.assertIn('default = "1" if number == 1 else "0"', source)
        self.assertIn("output_value=Value.ACTIVE", source)  # GPIO HIGH on claim


if __name__ == "__main__":
    unittest.main()
