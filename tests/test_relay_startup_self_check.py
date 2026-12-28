"""Offline tests: boot safety must never activate a physical GPIO line.

Extract pure gate/hold code from relay_controller.py rather than importing
gpiod, opening an I2C device, or starting any service on the CI runner.
"""
import ast
from pathlib import Path
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "relay_controller.py").read_text(encoding="utf-8")


def load_gate():
    tree = ast.parse(SOURCE)
    gate = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                and node.name == "RelayStartupGate")
    hold = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                and node.name == "hold_aquarium_outputs_off")
    scope = {
        "time": types.SimpleNamespace(monotonic=lambda: 0.0),
        "RELAY_PREFLIGHT_READS": 3,
        "RELAY_BOOT_WAIT_SECONDS": 60,
        "Value": types.SimpleNamespace(ACTIVE="HIGH_OFF")
    }
    exec(compile(ast.Module(body=[gate, hold], type_ignores=[]),
                 "relay-gate", "exec"), scope)
    return scope


class Recorder:
    def __init__(self):
        self.writes = []
    def set_value(self, line, value):
        self.writes.append((line, value))


class FakePump:
    def __init__(self, pin, active):
        self.apply = True
        self.pin = (0, pin)
        self.active = active
        self.stop_calls = 0
    def off(self, status):
        self.stop_calls += 1
        self.active = False


class BootGateTests(unittest.TestCase):
    def test_boot_is_off_until_sixty_seconds_and_three_checks(self):
        g = load_gate()["RelayStartupGate"](started=100.0)
        self.assertFalse(g.permitted(True, 160.0))
        g.healthy()
        g.healthy()
        self.assertFalse(g.permitted(True, 160.0))
        g.healthy()
        self.assertFalse(g.permitted(True, 159.99))
        self.assertFalse(g.permitted(False, 180.0))
        self.assertTrue(g.permitted(True, 160.0))

    def test_fault_resets_healthy_wait_and_disallows_stale_arm(self):
        g = load_gate()["RelayStartupGate"](started=0.0)
        for _ in range(3):
            g.healthy()
        self.assertTrue(g.permitted(True, 61.0))
        g.fault(72.0)
        self.assertFalse(g.permitted(True, 131.0))
        for _ in range(3):
            g.healthy()
        self.assertFalse(g.permitted(True, 131.99))
        self.assertTrue(g.permitted(True, 132.0))

    def test_auto_resume_is_opt_in_and_still_requires_stable_health(self):
        g = load_gate()["RelayStartupGate"](auto_resume=True, started=0.0)
        self.assertFalse(g.permitted(False, 100.0))
        for _ in range(3):
            g.healthy()
        self.assertFalse(g.permitted(False, 59.0))
        self.assertTrue(g.permitted(False, 60.0))

    def test_hold_outputs_high_and_stop_active_pumps_except_cpu_cooler(self):
        hold = load_gate()["hold_aquarium_outputs_off"]
        r = Recorder()
        p1, p2 = FakePump(230, True), FakePump(231, False)
        hold(r, {"co2_status": (29, 256), "UV_status": (18, 228)},
             (p1, p2))
        self.assertEqual(p1.stop_calls, 1)
        self.assertEqual(p2.stop_calls, 0)
        self.assertEqual(r.writes, [(256, "HIGH_OFF"), (228, "HIGH_OFF"),
                                    (230, "HIGH_OFF"), (231, "HIGH_OFF")])
        self.assertNotIn((232, "HIGH_OFF"), r.writes)

    def test_no_output_claim_when_pump_disabled(self):
        hold = load_gate()["hold_aquarium_outputs_off"]
        r = Recorder()
        p2 = FakePump(231, False)
        p2.apply = False
        hold(r, {"co2_status": (29, 256)}, (p2,))
        self.assertEqual(r.writes, [(256, "HIGH_OFF")])

    def test_source_enforces_scheduler_db_arm_and_off_on_fault(self):
        self.assertIn('["systemctl", "is-active", "--quiet", "aquacore-scheduler.service"]', SOURCE)
        self.assertIn("rows = get_status(pins)", SOURCE)
        self.assertIn("validate_relay_preflight(pins)", SOURCE)
        self.assertIn("disarm_for_new_worker(RELAY_ARM_FILE)", SOURCE)
        self.assertIn("hold_aquarium_outputs_off(request, pins, (pump, pump2))", SOURCE)
        self.assertIn("if not permitted:", SOURCE)
        self.assertIn('os.getenv("RELAY_AUTO_RESUME", "0")', SOURCE)
        self.assertIn("if pump2.apply:", SOURCE)
        self.assertIn("is_armed()", SOURCE)  # separate Pump 2 gate


if __name__ == "__main__":
    unittest.main()
