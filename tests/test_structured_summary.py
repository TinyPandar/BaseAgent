import json
import unittest

from baseagent.agent.compaction import StructuredSummarizer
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


if __name__ == "__main__":
    unittest.main()
