"""Single-turn context trimming: older tool output first, then whole exchanges, newest kept longest.

The replay cases are real Terminal-Bench transcripts (2026-12-10) that stopped with
``context_limit`` because, with compaction enabled, nothing could shrink the active turn.
"""

import gzip
import json
from pathlib import Path
import tempfile
import unittest

from baseagent.kernel.context import ContextLimitExceeded, ContextPolicy
from baseagent.kernel.messages import check_tool_pairing
from baseagent.tools.result import ErrorCode, ToolResult
from baseagent.tools.workspace import Workspace, coding_tools

FIXTURES = Path(__file__).parent / "fixtures" / "context_replay"


def call(identifier, arguments="{}"):
    return {"id": identifier, "type": "function", "function": {"name": "run_command", "arguments": arguments}}


def reply(identifier, data):
    return {"role": "tool", "tool_call_id": identifier, "content": json.dumps(ToolResult(data=data).to_dict())}


def single_turn(outputs, *, output_bytes=2_000):
    messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "task"}]
    for index in range(outputs):
        messages += [{"role": "assistant", "tool_calls": [call(f"c{index}", json.dumps({"argv": f"step {index}"}))]},
                     reply(f"c{index}", f"{index}:" + "x" * output_bytes)]
    return messages


def data_of(view, identifier):
    message = next(m for m in view.messages if m.get("tool_call_id") == identifier)
    return json.loads(message["content"])["data"]


class TrimmingOrderTests(unittest.TestCase):
    def test_compaction_enabled_still_trims_the_active_turn(self):
        messages = single_turn(30)
        with self.assertRaises(ContextLimitExceeded):
            # The old projection refused to touch the active turn; the new one must not.
            ContextPolicy(20_000, 4_000).build(messages[:2] + [{"role": "user", "content": "x" * 30_000}], [],
                                               preserve_turns=True)
        view = ContextPolicy(20_000, 4_000).build(messages, [], preserve_turns=True)
        self.assertLessEqual(view.input_bytes, 20_000)
        check_tool_pairing(view.messages, allow_pending=False)

    def test_old_outputs_are_omitted_before_any_call_is_removed(self):
        messages = single_turn(30)
        view = ContextPolicy(30_000, 4_000).build(messages, [], preserve_turns=True)
        self.assertEqual(view.removed_messages, 0)
        self.assertGreater(view.omitted_tool_results, 0)
        calls = [c["id"] for m in view.messages if m["role"] == "assistant" for c in m.get("tool_calls") or []]
        self.assertEqual(calls, [f"c{i}" for i in range(30)])
        omitted = data_of(view, "c0")
        self.assertTrue(omitted["context_omitted"])
        self.assertEqual(omitted["original_data_bytes"], len(json.dumps(f"0:" + "x" * 2_000)))
        # Oldest first: the earliest output goes before a later one.
        self.assertTrue(all(isinstance(data_of(view, f"c{i}"), dict) for i in range(view.omitted_tool_results)))
        self.assertIn("context_omitted", next(m for m in view.messages if m["role"] == "system" and m is not messages[0]
                                              and "omitted" in m["content"])["content"])

    def test_latest_exchanges_keep_their_output(self):
        view = ContextPolicy(12_000, 4_000, keep_recent_exchanges=3).build(single_turn(30), [], preserve_turns=True)
        for identifier in ("c27", "c28", "c29"):
            self.assertIsInstance(data_of(view, identifier), str)

    def test_whole_exchanges_go_only_when_omitting_output_is_not_enough(self):
        messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "task"}]
        for index in range(10):  # large calls, small outputs: omitting output cannot help
            messages += [{"role": "assistant", "tool_calls": [call(f"c{index}", json.dumps({"argv": "y" * 2_000}))]},
                         reply(f"c{index}", "ok")]
        view = ContextPolicy(9_000, 4_000).build(messages, [], preserve_turns=True)
        self.assertGreater(view.removed_messages, 0)
        self.assertEqual(view.omitted_tool_results, 0)
        self.assertEqual(view.messages[-1]["tool_call_id"], "c9")
        self.assertIn({"role": "user", "content": "task"}, view.messages)

    def test_preserve_turns_still_keeps_completed_turns_whole(self):
        messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "old" * 2_000},
                    {"role": "assistant", "content": "answer"}, {"role": "user", "content": "current"}]
        with self.assertRaises(ContextLimitExceeded):
            ContextPolicy(2_000, 512).build(messages, [], preserve_turns=True)
        self.assertEqual(ContextPolicy(2_000, 512).build(messages, []).removed_messages, 2)

    def test_failed_result_keeps_its_error_when_output_is_omitted(self):
        failure = ToolResult.failure(ErrorCode.EXECUTION_FAILED, "exit 2", data={"stdout": "z" * 3_000})
        messages = single_turn(6)
        messages[3] = {"role": "tool", "tool_call_id": "c0", "content": json.dumps(failure.to_dict())}
        view = ContextPolicy(9_000, 4_000).build(messages, [], preserve_turns=True)
        result = ToolResult.from_dict(json.loads(next(m for m in view.messages if m.get("tool_call_id") == "c0")["content"]))
        self.assertEqual(result.error, failure.error)
        self.assertTrue(result.data["context_omitted"])

    def test_remaining_excerpts_shrink_oldest_first(self):
        messages = [{"role": "user", "content": "task"},
                    {"role": "assistant", "tool_calls": [call("a")]}, reply("a", "a" * 3_000),
                    {"role": "assistant", "tool_calls": [call("b")]}, reply("b", "b" * 3_000)]
        view = ContextPolicy(4_800, 4_000).build(messages, [], preserve_turns=True)
        self.assertTrue(data_of(view, "a")["context_truncated"])
        self.assertEqual(data_of(view, "b"), "b" * 3_000)

    def test_no_change_when_input_fits(self):
        messages = single_turn(3)
        view = ContextPolicy(96_000, 4_000).build(messages, [], preserve_turns=True)
        self.assertEqual(view.messages, messages)
        self.assertEqual((view.removed_messages, view.clipped_tool_results, view.omitted_tool_results), (0, 0, 0))

    def test_recent_exchange_count_is_validated(self):
        for bad in (0, -1, 1.5, True):
            with self.assertRaises(ValueError):
                ContextPolicy(keep_recent_exchanges=bad)


class RecordedTranscriptReplayTests(unittest.TestCase):
    """Every request of the recorded runs must now fit, with the newest output intact."""

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Workspace(directory, allow_write=True, allow_command=True, max_command_timeout=600,
                                  shell_string_argv=True)
            cls.tools = coding_tools(workspace).specs()

    def test_fixtures_present(self):
        self.assertEqual(len(list(FIXTURES.glob("*.json.gz"))), 5)

    def test_recorded_context_limit_runs_now_fit(self):
        for path in sorted(FIXTURES.glob("*.json.gz")):
            with self.subTest(path.name):
                with gzip.open(path, "rt", encoding="utf-8") as handle:
                    record = json.load(handle)
                messages = record["messages"]
                limits = record["limits"]
                policy = ContextPolicy(limits["max_context_bytes"], limits["max_tool_context_bytes"])
                points = [i for i, m in enumerate(messages) if m["role"] == "assistant"] + [len(messages)]
                for point in points:
                    view = policy.build(messages[:point], self.tools, preserve_turns=True)
                    self.assertLessEqual(view.input_bytes, limits["max_context_bytes"])
                check_tool_pairing(view.messages, allow_pending=False)
                self.assertEqual(view.messages[0], messages[0])
                self.assertIn(next(m for m in messages if m["role"] == "user"), view.messages)
                for message in [m for m in messages if m["role"] == "tool"][-3:]:
                    data = data_of(view, message["tool_call_id"])
                    self.assertFalse(isinstance(data, dict) and data.get("context_omitted"))
                kept = sum(len(m.get("tool_calls") or []) for m in view.messages if m["role"] == "assistant")
                total = sum(len(m.get("tool_calls") or []) for m in messages if m["role"] == "assistant")
                self.assertGreaterEqual(kept / total, 0.75)


if __name__ == "__main__":
    unittest.main()
