import gzip
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from baseagent.agent.errors import BudgetExceeded
from baseagent.agent.state import RunStatus
from baseagent.kernel.hooks import ModelRequest
from baseagent.middleware.loop_guard import LoopGuardMiddleware, repeated, tool_rounds
from baseagent.tools.result import ToolResult

FIXTURES = Path(__file__).parent / "fixtures" / "context_replay"


def round_(index, command, output):
    call = {"id": f"c{index}", "type": "function",
            "function": {"name": "run_command", "arguments": json.dumps({"argv": command})}}
    return [{"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": f"c{index}",
             "content": json.dumps(ToolResult(data={"exit_code": 0, "stdout": output, "stderr": ""}).to_dict())}]


def state(rounds):
    messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "task"}]
    for index, (command, output) in enumerate(rounds):
        messages += round_(index, command, output)
    return SimpleNamespace(messages=messages, turn_start=1)


def request(state_):
    return ModelRequest(state_, list(state_.messages), [])


class Recorder:
    def __init__(self):
        self.requests = []

    def __call__(self, request_):
        self.requests.append(request_)
        return "response"


def notes(handler):
    return [m["content"] for m in handler.requests[-1].messages if m["role"] == "system" and m["content"] != "rules"]


class LoopGuardTests(unittest.TestCase):
    def test_identical_rounds_are_noted_then_stopped(self):
        guard = LoopGuardMiddleware()
        self.assertEqual(repeated(tool_rounds(state([("ls", "a")] * 2)), with_results=True), 2)
        handler = Recorder()
        guard.wrap_model_call(request(state([("ls", "a")])), handler)
        self.assertEqual(notes(handler), [])
        guard.wrap_model_call(request(state([("ls", "a")] * 2)), handler)
        self.assertIn("exactly the same result", notes(handler)[0])
        guard.before_model(state([("ls", "a")] * 3))           # still a note, not a stop
        with self.assertRaises(BudgetExceeded) as caught:
            guard.before_model(state([("ls", "a")] * 4))
        self.assertEqual(caught.exception.args[0], RunStatus.TOOL_LOOP_DETECTED)
        self.assertTrue(guard.stats["stopped"])
        self.assertEqual(guard.stats["max_identical_rounds"], 4)

    def test_rerunning_tests_after_an_edit_is_not_a_loop(self):
        guard = LoopGuardMiddleware()
        history = [("pytest", "1 failed"), ("sed -i s/a/b/ x.py", ""), ("pytest", "1 failed"),
                   ("sed -i s/b/c/ x.py", ""), ("pytest", "1 failed"), ("sed -i s/c/d/ x.py", ""), ("pytest", "ok")]
        handler = Recorder()
        for end in range(1, len(history) + 1):
            guard.before_model(state(history[:end]))
            guard.wrap_model_call(request(state(history[:end])), handler)
            self.assertEqual(notes(handler), [])
        self.assertEqual(guard.stats["nudges"] + guard.stats["call_only_nudges"], 0)

    def test_polling_with_changing_output_gets_a_note_but_never_stops(self):
        guard = LoopGuardMiddleware()
        handler = Recorder()
        polls = [("tail -1 build.log", f"step {index}") for index in range(10)]
        for end in range(1, len(polls) + 1):
            guard.before_model(state(polls[:end]))
            guard.wrap_model_call(request(state(polls[:end])), handler)
        self.assertIn("Unless you are waiting", notes(handler)[0])
        self.assertFalse(guard.stats["stopped"])
        self.assertEqual(guard.stats["nudges"], 0)

    def test_thresholds_are_validated(self):
        for kwargs in ({"nudge_after": 1}, {"stop_after": 2, "nudge_after": 2}, {"nudge_calls_after": 1.5}):
            with self.assertRaises(ValueError):
                LoopGuardMiddleware(**kwargs)

    def test_recorded_runs(self):
        """MiniCPM5's recorded repetition is stopped early; Qwen's run without repeats is untouched."""
        expected = {"minicpm5-off__chess-best-move": True, "minicpm5-off__adaptive-rejection-sampler": True,
                    "qwen27b-off__circuit-fibsqrt": False}
        for name, should_stop in expected.items():
            with self.subTest(name):
                with gzip.open(FIXTURES / f"{name}.json.gz", "rt", encoding="utf-8") as handle:
                    messages = json.load(handle)["messages"]
                guard = LoopGuardMiddleware()
                stopped_at = None
                points = [i for i, m in enumerate(messages) if m["role"] == "assistant"]
                for step, point in enumerate(points, 1):
                    try:
                        guard.before_model(SimpleNamespace(messages=messages[:point], turn_start=1))
                    except BudgetExceeded:
                        stopped_at = step
                        break
                self.assertEqual(stopped_at is not None, should_stop, stopped_at)
                if should_stop:
                    self.assertLess(stopped_at, 25)
                    self.assertLess(stopped_at, len(points) // 3)


if __name__ == "__main__":
    unittest.main()
