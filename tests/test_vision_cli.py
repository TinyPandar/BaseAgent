"""view_image CLI options, contracts and end-to-end runs (README plan/vision). Fake models, no provider calls.

V1 | --vision off changes nothing: in a one-shot run, plain continuous chat and main-agent chat with a
worker, the tool list, capability contract, every model request and every event match
``fixtures/vision_off_baseline.json`` (recorded from the code before any vision work, see
vision_baseline.py) -- by default, with an explicit --no-vision and with run.vision=false in --config.
V15 | Tool ownership: in the default chat the agent and its read-only subagents have view_image; with
      --main-agent a read-only worker has it and the main agent (which only dispatches) does not.
Also: option and configuration validation, and what --vision records in the runtime contract.
"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import config_isolation  # noqa: F401 -- no real .env or trust store, also under unittest
import vision_baseline
from vision_helpers import VisionModel, call, png

from baseagent.agent import vision as vision_module
from baseagent.capabilities import assemble_capabilities
from baseagent.config import load_harness_config
from baseagent.main import main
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



class OptionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_cli(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(["--root", str(self.root), "--db", str(self.root / ".state" / "s.sqlite3"),
                             "--session", "demo", *argv, "hi"], model_factory=lambda args: VisionModel(
                                 agent=[{"content": "hello"}]))
            except SystemExit as exc:
                code = exc.code
        return code, stderr.getvalue()

    def test_invalid_combinations_are_argument_errors(self):
        cases = {
            ("--vision-max-images", "2"): "apply to --vision",
            ("--image-detail", "low"): "apply to --vision",
            ("--image-token-cap", "100"): "apply to --vision",
            ("--vision", "--vision-max-images", "0"): "must be 1-20",
            ("--vision", "--vision-max-images", "21"): "must be 1-20",
            ("--vision", "--image-token-cap", "0"): "must be positive",
            ("--vision", "--image-detail", "high"): "invalid choice",
            ("--vision", "--preauthorize-model", "--max-total-tokens", "1000"): "--vision cannot be combined",
            ("--vision", "--estimate-model", "--max-total-tokens", "1000"): "--vision cannot be combined",
        }
        for argv, message in cases.items():
            with self.subTest(argv=argv):
                code, stderr = self.run_cli(*argv)
                self.assertEqual(code, 2)
                self.assertIn(message, stderr)

    def test_configuration_fields(self):
        path = self.root / "harness.json"
        path.write_text(json.dumps({"version": 1, "run": {"vision": True, "vision_max_images": 2, "image_detail": "low",
                                                          "image_token_cap": 999}}), encoding="utf-8")
        self.assertEqual({key: value for key, value in load_harness_config(path).items()},
                         {"vision": True, "vision_max_images": 2, "image_detail": "low", "image_token_cap": 999})
        for bad in ({"vision": "yes"}, {"vision_max_images": 0}, {"vision_max_images": 21}, {"image_detail": "high"},
                    {"image_token_cap": 0}):
            path.write_text(json.dumps({"version": 1, "run": bad}), encoding="utf-8")
            with self.subTest(bad), self.assertRaises(ValueError):
                load_harness_config(path)

    def test_default_image_token_cap(self):
        self.assertEqual(vision_module.default_image_token_cap("https://api.deepseek.com"), 1024)
        self.assertEqual(vision_module.default_image_token_cap("https://api.deepseek.com/v1"), 1024)
        self.assertEqual(vision_module.default_image_token_cap("https://proxy.example/deepseek"), 4096)
        self.assertEqual(vision_module.default_image_token_cap(None), 4096)


class VisionOnContractTests(unittest.TestCase):
    def capture(self, *argv):
        with tempfile.TemporaryDirectory() as temp:
            return vision_baseline.normalize(vision_baseline.run("one_shot", temp, ["--vision", *argv]), temp)

    def test_runtime_contract_records_the_settings(self):
        for argv, expected in ((["--vision"][1:], {"max_images": 4, "detail": "auto", "image_token_cap": 4096}),
                               (["--vision-max-images", "2", "--image-detail", "low", "--image-token-cap", "800"],
                                {"max_images": 2, "detail": "low", "image_token_cap": 800})):
            with self.subTest(argv=argv):
                capture = self.capture(*argv)
                self.assertEqual(capture["exit_code"], 0, capture["stderr"])
                (contract,) = capture["contracts"]["agent"]
                self.assertEqual(contract["runtime"]["vision"], expected)
                self.assertTrue(contract["tools"]["capabilities"]["vision"])
                self.assertIn("view_image", contract["tools"]["retry_safe_tools"])
                names = [tool["function"]["name"] for tool in capture["requests"]["agent"][0]["tools"]]
                self.assertEqual(names[-1], "view_image")

    def test_only_vision_differs_from_the_baseline_without_images(self):
        # With --vision on but no image viewed, requests differ only by the view_image tool, and events only by
        # the bytes of that tool spec in model_started.input_bytes: no probe, nothing attached, nothing else.
        from baseagent.kernel.context import encoded
        expected = vision_baseline.load_fixture()["one_shot"]
        actual = self.capture()
        spec = next(tool for tool in actual["requests"]["agent"][0]["tools"] if tool["function"]["name"] == "view_image")
        for request in actual["requests"]["agent"]:
            request["tools"] = [tool for tool in request["tools"] if tool["function"]["name"] != "view_image"]
        self.assertEqual(actual["requests"], expected["requests"])
        started = 0
        for left, right in zip(expected["events"]["demo"], actual["events"]["demo"]):
            if right["type"] == "model_started":
                self.assertEqual(right["data"]["input_bytes"] - left["data"]["input_bytes"], len(encoded(spec)) + 1)
                right["data"]["input_bytes"] = left["data"]["input_bytes"]
                started += 1
        self.assertEqual(started, 2)
        self.assertEqual(actual["events"], expected["events"])


class ToolOwnershipTests(unittest.TestCase):
    """V15."""

    def chat(self, root, model, *argv):
        lines = iter(["看 a.png", "/wait", "结果？", "/exit"])
        stdout, stderr = io.StringIO(), io.StringIO()
        from unittest.mock import patch
        with patch("builtins.input", side_effect=lambda prompt="": next(lines)), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["--root", str(root), "--db", str(root / ".state" / "s.sqlite3"), "--session", "demo",
                         "--no-stream", "--vision", *argv], model_factory=lambda args: model)
        self.assertEqual(code, 0, stderr.getvalue())

    def test_default_chat_agent_and_its_read_only_subagent_have_view_image(self):
        vision_module._process_probes.clear()
        self.addCleanup(vision_module._process_probes.clear)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            image = png(20, 20)
            (root / "a.png").write_bytes(image)
            # Requests offering delegate_task are the agent's ("main" in VisionModel), the others the subagent's.
            model = VisionModel(images=[image], main=[
                {"content": None, "tool_calls": [call("d1", "delegate_task", {"task": "Look at a.png"})]},
                {"content": "已派出。"}, {"content": "done"}],
                agent=[{"content": None, "tool_calls": [call("v1", "view_image", {"path": "a.png"})]},
                       {"content": "a small noise image"}])
            self.chat(root, model)
            agent_tools = [tool["function"]["name"] for tool in model.requests["main"][0]["tools"]]
            self.assertIn("view_image", agent_tools)                 # the agent works itself
            subagent_tools = [tool["function"]["name"] for tool in model.requests["agent"][0]["tools"]]
            self.assertIn("view_image", subagent_tools)
            self.assertNotIn("write_file", subagent_tools)          # it is a read-only subagent
            self.assertEqual(len(model.probes), 1)
            attached = [message for message in model.requests["agent"][1]["messages"]
                        if message["role"] == "user" and isinstance(message.get("content"), list)]
            self.assertEqual(len(attached), 1)

    def test_read_only_worker_has_view_image_and_the_main_agent_does_not(self):
        vision_module._process_probes.clear()
        self.addCleanup(vision_module._process_probes.clear)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            image = png(20, 20)
            (root / "a.png").write_bytes(image)
            model = VisionModel(images=[image], main=[
                {"content": None, "tool_calls": [call("d1", "delegate_task", {"task": "Look at a.png"})]},
                {"content": "已派出。"}, {"content": "done"}],
                agent=[{"content": None, "tool_calls": [call("v1", "view_image", {"path": "a.png"})]},
                       {"content": "a small noise image"}])
            lines = iter(["看 a.png", "/wait", "结果？", "/exit"])
            stdout, stderr = io.StringIO(), io.StringIO()
            from unittest.mock import patch
            with patch("builtins.input", side_effect=lambda prompt="": next(lines)), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = main(["--root", str(root), "--db", str(root / ".state" / "s.sqlite3"), "--session", "demo",
                             "--no-stream", "--vision", "--main-agent"], model_factory=lambda args: model)
            self.assertEqual(code, 0, stderr.getvalue())
            for request in model.requests["main"]:
                self.assertEqual([tool["function"]["name"] for tool in request["tools"]],
                                 ["delegate_task", "message_worker"])
            worker_tools = [tool["function"]["name"] for tool in model.requests["agent"][0]["tools"]]
            self.assertIn("view_image", worker_tools)
            self.assertNotIn("write_file", worker_tools)            # it is the read-only worker



class SmokeScriptTests(unittest.TestCase):
    """scripts/vision_smoke.py makes no request without --yes-spend-money and a key (no network here)."""

    def test_refuses_without_consent_or_key(self):
        import importlib.util
        import os
        from unittest.mock import patch
        path = Path(__file__).resolve().parents[1] / "scripts" / "vision_smoke.py"
        spec = importlib.util.spec_from_file_location("vision_smoke", path)
        smoke = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(smoke)
        with patch.object(smoke, "OpenAICompatModel", side_effect=AssertionError("no adapter may be built")):
            for argv, environment in (([], {"DEEPSEEK_API_KEY": "x"}), (["--yes-spend-money"], {})):
                with self.subTest(argv=argv), patch.dict(os.environ, environment, clear=False), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    if "DEEPSEEK_API_KEY" not in environment:
                        os.environ.pop("DEEPSEEK_API_KEY", None)
                    self.assertEqual(smoke.main(argv), 2)
                    self.assertIn("no model calls made", out.getvalue())
        from baseagent.tools.images import identify
        self.assertEqual(identify(smoke.halves_png()), ("image/png", 64, 32))


if __name__ == "__main__":
    unittest.main()
