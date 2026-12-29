"""4-channel software isolation: source-level tests without real GPIO."""
import ast
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

SOURCE = (Path(__file__).resolve().parents[1] / "relay_controller.py").read_text()


def isolated_functions():
    tree = ast.parse(SOURCE)
    wanted = {"four_channel_enabled", "pump_enabled", "load_config", "request_relay_lines"}
    selected = [node for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name in wanted]
    if len(selected) != len(wanted):
        raise AssertionError("Missing relay controller functions")
    assignments = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in (
                        "PIN_MAP", "SPARE_PIN_MAP", "COOLER_PIN",
                        "PUMP_PIN", "PUMP2_PIN"):
                    assignments[target.id] = ast.literal_eval(node.value)
    calls = []

    def request_lines(chip, consumer, config):
        calls.append((chip, consumer, config))
        return object()

    namespace = {
        "os": os,
        "load_dotenv": lambda _path: None,
        "FOUR_CHANNEL_FIELDS": frozenset({"co2_status"}),
        "gpiod": SimpleNamespace(
            LineSettings=lambda **kwargs: kwargs,
            request_lines=request_lines),
        "Direction": SimpleNamespace(OUTPUT="output"),
        "Value": SimpleNamespace(ACTIVE="high"),
        **assignments,
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]),
                 filename="relay_controller.py", mode="exec"), namespace)
    return namespace, calls


class FourChannelIsolationTest(TestCase):
    def test_disabled_board_never_claims_any_of_four_gpio_lines(self):
        ns, calls = isolated_functions()
        with patch.dict(os.environ, {
                "RELAY_4CH_ENABLED": "0",
                "PUMP1_ENABLED": "1",
                "PUMP2_ENABLED": "1"}):
            self.assertFalse(ns["pump_enabled"](1))
            self.assertFalse(ns["pump_enabled"](2))
            pins = ns["load_config"]()
            self.assertNotIn("co2_status", pins)
            ns["request_relay_lines"](pins)
        self.assertEqual(len(calls), 1)
        offsets = set(next(iter(calls[0][2].keys())))
        self.assertEqual(offsets, {262, 229, 272, 76, 228})
        self.assertFalse(offsets & {256, 232, 230, 231})

    def test_enabled_board_preserves_existing_gpio_map(self):
        ns, calls = isolated_functions()
        with patch.dict(os.environ, {
                "RELAY_4CH_ENABLED": "1",
                "PUMP1_ENABLED": "1",
                "PUMP2_ENABLED": "1"}):
            self.assertTrue(ns["pump_enabled"](1))
            self.assertTrue(ns["pump_enabled"](2))
            pins = ns["load_config"]()
            ns["request_relay_lines"](pins)
        offsets = set(next(iter(calls[0][2].keys())))
        self.assertEqual(offsets, {256, 262, 229, 272, 76, 228, 232, 230, 231})

    def test_disabled_bool_variants(self):
        ns, _ = isolated_functions()
        for value in ("0", "false", "no", "off"):
            with self.subTest(value=value), patch.dict(
                    os.environ, {"RELAY_4CH_ENABLED": value}):
                self.assertFalse(ns["four_channel_enabled"]())

    def test_cooler_path_is_guarded(self):
        tree = ast.parse(SOURCE)
        main = next(node for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == "main")
        guarded_calls = [
            n for n in ast.walk(main) if isinstance(n, ast.If)
            and isinstance(n.test, ast.Call)
            and isinstance(n.test.func, ast.Name)
            and n.test.func.id == "four_channel_enabled"
        ]
        self.assertGreaterEqual(len(guarded_calls), 2,
                                "Must guard cooler polling and shutdown")
