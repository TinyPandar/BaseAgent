"""view_image CLI options, contracts and end-to-end runs (README plan/vision). Fake models, no provider calls.

V1 | --vision off changes nothing: in a one-shot run, plain continuous chat and main-agent chat with a
worker, the tool list, capability contract, every model request and every event match
``fixtures/vision_off_baseline.json`` (recorded from the code before any vision work, see
vision_baseline.py) -- by default, with an explicit --no-vision and with run.vision=false in --config.
"""

import json
import tempfile
import unittest
from pathlib import Path

import config_isolation  # noqa: F401 -- no real .env or trust store, also under unittest
import vision_baseline

from baseagent.capabilities import assemble_capabilities
from baseagent.tools.workspace import Workspace, coding_tools


class VisionOffMatchesBaselineTests(unittest.TestCase):
    """V1 at the CLI: every scenario is compared field by field with the pre-vision capture."""

    @classmethod
    def setUpClass(cls):
        cls.baseline = vision_baseline.load_fixture()

    def assertMatchesBaseline(self, extra_argv=()):
        self.assertEqual(set(self.baseline), set(vision_baseline.SCENARIOS))
        for name in vision_baseline.SCENARIOS:
            with self.subTest(scenario=name):
                expected = self.baseline[name]
                self.assertEqual(expected["exit_code"], 0, "the baseline itself must be a successful run")
                actual = vision_baseline.capture(name, extra_argv)
                # A run that stopped early differs everywhere; its exit code and stderr say why.
                reason = (actual["stderr"].strip().splitlines() or [""])[-1]
                self.assertEqual(actual["exit_code"], 0, f"{name} failed: {reason}")
                difference = vision_baseline.first_difference(expected, actual)
                self.assertIsNone(difference, f"--vision off changed {name}: {difference}")

    def test_default_run_is_unchanged(self):
        self.assertMatchesBaseline()

    def test_explicit_no_vision_is_unchanged(self):
        self.assertMatchesBaseline(["--no-vision"])

    def test_config_vision_false_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "harness.json"
            config.write_text(json.dumps({"version": 1, "run": {"vision": False}}), encoding="utf-8")
            self.assertMatchesBaseline(["--config", str(config)])

    def test_baseline_covers_the_three_cases_and_pasted_image_text(self):
        # Guards the fixture itself: if a scenario stopped exercising what V1 is about, the comparison
        # above would still pass without proving anything.
        one_shot, chat, worker = (self.baseline[name] for name in ("one_shot", "chat", "worker"))
        self.assertEqual(len(one_shot["requests"]["agent"]), 2)
        self.assertEqual([message["role"] for message in one_shot["requests"]["agent"][1]["messages"]][-3:],
                         ["assistant", "tool", "tool"])
        self.assertEqual(len(chat["requests"]["agent"]), 3)                     # two turns of one session
        self.assertEqual(len(worker["requests"]["main"]), 3)
        self.assertEqual(len(worker["requests"]["agent"]), 2)
        self.assertEqual(set(worker["events"]), {"demo", "demo-w1"})
        self.assertEqual([tool["function"]["name"] for tool in worker["requests"]["main"][0]["tools"]],
                         ["delegate_task", "message_worker"])
        for capture in self.baseline.values():
            for requests in capture["requests"].values():
                for request in requests:
                    self.assertNotIn("view_image", [tool["function"]["name"] for tool in request["tools"]])
            for contracts in capture["contracts"].values():
                for contract in contracts:
                    self.assertNotIn("vision", contract["tools"].get("capabilities", {}))
        pasted = self.baseline["one_shot_pasted"]["requests"]["agent"][0]["messages"][-1]
        self.assertEqual(pasted, {"role": "user", "content": vision_baseline.PASTED_PROMPT})


class VisionOffLibraryContractTests(unittest.TestCase):
    """V1 for library callers: Workspace(vision=False) is the default and registers exactly the same tools."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_vision_false_equals_default(self):
        default, disabled = Workspace(self.root), Workspace(self.root, vision=False)
        self.assertFalse(disabled.vision)
        self.assertFalse(default.vision)
        self.assertEqual(coding_tools(disabled).contract(), coding_tools(default).contract())
        self.assertEqual(assemble_capabilities(disabled).contract(), assemble_capabilities(default).contract())
        for packages in (["coding"], ["memory"], ["coding", "memory", "shared-memory"]):
            self.assertEqual(assemble_capabilities(disabled, packages=packages).contract(),
                             assemble_capabilities(default, packages=packages).contract())

    def test_off_has_no_view_image_and_no_vision_contract_key(self):
        workspace = Workspace(self.root, vision=False)
        for tools in (coding_tools(workspace), assemble_capabilities(workspace)):
            self.assertNotIn("view_image", {spec["function"]["name"] for spec in tools.specs()})
            self.assertNotIn("vision", tools.capability_contract)
        self.assertEqual(coding_tools(workspace).execute("view_image", {"path": "x.png"}).error.code, "unknown_tool")


if __name__ == "__main__":
    unittest.main()
