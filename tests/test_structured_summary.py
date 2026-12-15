import json
import unittest

from baseagent.agent.compaction import StructuredSummarizer, compact_history
from baseagent.agent.state import State
from baseagent.tools.result import ErrorCode, ToolResult


def step(index, result):
    call = {"id": f"c{index}", "type": "function",
            "function": {"name": "run_command", "arguments": json.dumps({"argv": f"make step{index}"})}}
    return [{"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": f"c{index}", "content": json.dumps(result.to_dict())}]


def history(steps=40):
    messages = [{"role": "system", "content": "rules"},
                {"role": "user", "content": "Build the parser. Keep the public API stable. " + "detail " * 300}]
    for index in range(steps):
        messages += step(index, ToolResult(data={"exit_code": 0, "stdout": f"build log ... step {index} PASSED",
                                                 "stderr": ""}))
    messages += step(steps, ToolResult.failure(ErrorCode.EXECUTION_FAILED, "tests failed: test_api_stable"))
    messages += [{"role": "assistant", "content": "Should the old delimiter stay?"},
                 {"role": "user", "content": "Never change tests/test_api.py."}]
    return messages


class StructuredSummaryTests(unittest.TestCase):
    def test_keeps_most_recent_steps_with_their_outcomes(self):
        summary = StructuredSummarizer().summarize(history())
        self.assertIn("make step40", summary)
        self.assertIn("error execution_failed: tests failed: test_api_stable", summary)
        self.assertIn("exit 0: ...build log ... step 39 PASSED", summary)
        self.assertNotIn("make step0\"", summary)
        self.assertRegex(summary, r"- \(\d+ earlier steps not listed\)")
        steps = summary.split("Steps already taken:")[1].split("Key files/paths:")[0]
        listed = [int(n) for n in __import__("re").findall(r"make step(\d+)", steps)]
        self.assertEqual(listed, sorted(listed))

    def test_user_constraints_and_questions_survive_the_cap(self):
        for cap in (4000, 1500):
            summary = StructuredSummarizer(cap).summarize(history(200))
            self.assertLessEqual(len(summary), cap)
            self.assertIn("User constraints:", summary)
            self.assertIn("Never change tests/test_api.py.", summary)
            self.assertIn("Should the old delimiter stay?", summary)

    def test_short_history_lists_every_step_without_note(self):
        summary = StructuredSummarizer().summarize(history(2))
        self.assertNotIn("earlier steps not listed", summary)
        for index in range(3):
            self.assertIn(f"make step{index}", summary)

    def test_text_only_history(self):
        summary = StructuredSummarizer().summarize([{"role": "user", "content": "hi"},
                                                    {"role": "assistant", "content": "hello"}])
        self.assertIn("- hello", summary)

    def test_resummarizing_keeps_goal_constraints_and_questions(self):
        first = StructuredSummarizer().summarize(history(200))
        later = [{"role": "assistant", "content": "Recently read files: lib/a.py\n\n" + first},
                 {"role": "user", "content": "Now read lib/b.py."}, *step(900, ToolResult(data="b contents")),
                 {"role": "assistant", "content": "lib/b.py defines two helpers."}]
        second = StructuredSummarizer().summarize(later)
        goal = second.split("Task goal:")[1].split("Steps already taken:")[0]
        self.assertIn("Build the parser. Keep the public API stable.", goal)
        self.assertNotIn("Now read lib/b.py.", goal)
        constraints = second.split("User constraints:")[1]
        self.assertIn("Never change tests/test_api.py.", constraints)
        self.assertIn("Now read lib/b.py.", constraints)
        self.assertIn("Should the old delimiter stay?", second)
        self.assertIn("make step900", second)
        self.assertNotIn("make step199", second)                     # steps stay this pass's rolling window
        self.assertEqual(second.count("Compacted history (reference data"), 1)   # the old text is no step
        self.assertEqual(second.count("Task goal:"), 1)

    def test_a_free_text_previous_summary_is_handled_as_before(self):
        summary = StructuredSummarizer().summarize([{"role": "assistant", "content": "model-written summary"},
                                                    {"role": "user", "content": "next request"}])
        self.assertIn("- next request", summary.split("Task goal:")[1].split("Steps already taken:")[0])
        self.assertIn("- model-written summary", summary)

    def test_repeated_compaction_of_a_long_chat_keeps_the_first_goal(self):
        """compact_history over many turns (each compaction feeds the previous summary back in)."""
        state = State(messages=[{"role": "system", "content": "rules"}], compaction_max_chars=4000,
                      compaction_keep_turns=1)
        events = []
        turns = ["Goal: add divide(a, b) to src/calc.py; never modify test_calc.py; raise ValueError on zero.",
                 *[f"Read lib/mod{i}.py and count its functions." for i in range(1, 9)]]
        for index, text in enumerate(turns):
            state.messages.append({"role": "user", "content": text})
            state.turn_start = len(state.messages) - 1
            compact_history(state, StructuredSummarizer(), lambda kind, **data: events.append(kind))
            call = {"id": f"r{index}", "type": "function",
                    "function": {"name": "read_file", "arguments": json.dumps({"path": f"lib/mod{index}.py"})}}
            state.messages += [{"role": "assistant", "tool_calls": [call]},
                               {"role": "tool", "tool_call_id": f"r{index}",
                                "content": json.dumps({"ok": True, "data": "def helper(value):\n    return value\n" * 40})},
                               {"role": "assistant", "content": f"mod{index} has 40 functions."}]
        self.assertGreaterEqual(events.count("context_compacted"), 2)
        summary = state.history_summary["content"]
        goal = summary.split("Task goal:")[1].split("Steps already taken:")[0]
        self.assertIn("add divide(a, b) to src/calc.py", goal)
        self.assertIn("never modify test_calc.py", summary.split("User constraints:")[1])


if __name__ == "__main__":
    unittest.main()
