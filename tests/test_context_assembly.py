"""Context engineering (docs/context.md): manifest, layered layout, anchors, batched clearing, history search,
indexed and hybrid summaries, subagent context, the unified budget. Offline, scripted models."""

import argparse
import contextlib
import inspect
import io
import json
import tempfile
import unittest
from pathlib import Path

import config_isolation  # noqa: F401 -- no real .env or trust store

from baseagent.agent import assembly, run_agent
from baseagent.agent.assembly import (ANCHOR_HEADER, INHERITED_HEADER, REFERENCE_HEADER, STATE_HEADER, TokenCounter,
                                      classify, estimate_tokens, inherited_context, manifest, prefix_reuse,
                                      report_lines)
from baseagent.agent.compaction import NOTES_HEADER, HybridSummarizer, StructuredSummarizer
from baseagent.agent.spill import SpillStore
from baseagent.capabilities.assembly import HISTORY_SEARCH, assemble_capabilities
from baseagent.kernel.context import ContextPolicy
from baseagent.llm.response import ModelResponse, TokenUsage
from baseagent.main import derive_context_budget, main
from baseagent.middleware.execution_guidance import TASK_GUIDANCE, ExecutionGuidanceMiddleware
from baseagent.middleware.repository import RepositoryMiddleware
from baseagent.session import SessionStore
from baseagent.tools.context import ToolContext
from baseagent.tools.memory import read_history, search_history
from baseagent.tools.workspace import Workspace


def call(identifier, name, arguments):
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


class Recorder:
    def __init__(self):
        self.requests = []

    def sent(self, state, messages, tools):
        self.requests.append((json.loads(json.dumps(messages)), tools))


class Script:
    """Per turn: a list of replies (dicts or callables of the messages), consumed in order."""

    def __init__(self):
        self.replies = []

    def complete(self, messages, tools):
        reply = self.replies.pop(0) if self.replies else {"content": "ok"}
        return reply(messages) if callable(reply) else reply


def context_of(state):
    return ToolContext(state=state, checkpoint=lambda *args, **kwargs: None)


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "work"
        self.root.mkdir()
        (self.root / "AGENTS.md").write_text("Use tabs in generated code.\n", encoding="utf-8")
        for index in range(4):
            (self.root / f"big{index}.txt").write_text(f"file {index}\n" + ("x" * 90 + "\n") * 60, encoding="utf-8")
        self.db = Path(directory.name) / "s.sqlite3"

    def run_turns(self, turns, *, layout=None, session="s", **options):
        """turns: [(prompt, [replies])]. Returns (final state, recorder)."""
        work = Workspace(self.root, allow_write=True)
        tools = assemble_capabilities(work, extensions=(HISTORY_SEARCH,) if layout == "layered" else ())
        store = SessionStore(self.db)
        recorder, model, state = Recorder(), Script(), None
        runtime = {"context": {"layout": layout}} if layout else None
        for prompt, replies in turns:
            model.replies = list(replies)
            state = run_agent(model, prompt, tools=tools, store=store, session_id=session, workspace_root=self.root,
                              middleware=[ExecutionGuidanceMiddleware(work), RepositoryMiddleware(work)],
                              request_observer=recorder, runtime_config=runtime, **options)
        return state, recorder


class ManifestTests(Case):
    def test_default_requests_are_the_legacy_ones_and_carry_a_manifest(self):
        turns = [("read big0.txt", [{"tool_calls": [call("r1", "read_file", {"path": "big0.txt"})]}, {"content": "done"}])]
        default_state, default = self.run_turns(turns, session="a")
        legacy_state, legacy = self.run_turns(turns, layout="legacy", session="b")
        self.assertEqual([messages for messages, _ in default.requests], [messages for messages, _ in legacy.requests])
        self.assertNotIn("context_config", default_state.metadata)   # nothing stored for the default
        described = default_state.metadata["context"]["manifest"]
        self.assertEqual(described["layout"], "legacy")
        self.assertGreater(described["layers"]["instructions"]["tokens"], 0)
        self.assertIn("tool_clipped", described["sources"])      # 5.5 KB over the default 4000-byte excerpt
        self.assertTrue(described["prefix_reuse"]["previous"])
        self.assertTrue(any("上下文（最近一次请求" in line for line in report_lines(described)))

    def test_headers_match_the_messages_the_stack_inserts(self):
        # The assembler recognises injected messages by header: a renamed header must fail here.
        self.assertTrue(TASK_GUIDANCE.startswith(assembly.GUIDANCE_PREFIX))
        repository = inspect.getsource(RepositoryMiddleware)
        self.assertIn(assembly.REPOSITORY_PREFIX, repository)
        self.assertIn(assembly.PLAN_PREFIX, repository)
        from baseagent.capabilities import skills
        from baseagent.kernel import context
        from baseagent.middleware import loop_guard
        from baseagent.tools import memory
        self.assertIn(assembly.SKILLS_PREFIX, inspect.getsource(skills))
        self.assertIn(assembly.TRIM_NOTICE_PREFIX, inspect.getsource(context))
        self.assertIn(assembly.SUMMARY_PREFIX, inspect.getsource(memory._project_base))
        self.assertEqual(assembly.TURN_SUMMARY_PREFIX, memory.TURN_SUMMARY_PREFIX)
        self.assertIn("Your last {identical} tool rounds", inspect.getsource(loop_guard))
        self.assertIn(assembly.WRAPUP_MARK, inspect.getsource(__import__("baseagent.agent.agent", fromlist=["x"])))
        self.assertIn(assembly.IDENTICAL_NOTE.strip(), inspect.getsource(ExecutionGuidanceMiddleware))
        from baseagent.tools.job_links import REFERENCE_HEADER as JOBS
        self.assertEqual(classify({"role": "user", "content": JOBS + "\n- j1"}, 3), (5, "open_jobs"))
        self.assertEqual(classify({"role": "system", "content": '{"completion_requirements": {}}'}, 2),
                         (5, "completion_requirements"))

    def test_token_estimate_and_prefix_reuse(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertAlmostEqual(estimate_tokens("a" * 4000), 1000, delta=1)
        self.assertAlmostEqual(estimate_tokens("中" * 300), 200, delta=1)
        first = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        self.assertFalse(prefix_reuse("reuse-test", first, [])["previous"])
        second = prefix_reuse("reuse-test", [*first, {"role": "assistant", "content": "a"}], [])
        self.assertEqual(second["messages"], 2)
        changed = prefix_reuse("reuse-test", [{"role": "system", "content": "other"}], [])
        self.assertEqual(changed["messages"], 0)
        self.assertEqual(TokenCounter().method, "heuristic")


class LayeredLayoutTests(Case):
    def plan_turns(self):
        def plan(revision, status):
            return call(f"p{revision}", "update_plan", {"expected_revision": revision, "steps": [
                {"id": "a", "title": "write divide", "status": status}]})
        reads = [("read big%d.txt please" % index, [{"tool_calls": [call(f"r{index}", "read_file", {"path": f"big{index}.txt"})]},
                                                     {"content": f"read {index}"}]) for index in range(4)]
        return [("GOAL: add divide; never edit tests", [{"content": "noted"}]),
                *reads,
                ("make a plan", [{"tool_calls": [plan(0, "pending")]}, {"tool_calls": [plan(1, "in_progress")]},
                                 {"content": "planned"}])]

    def test_layered_requests_keep_a_stable_prefix_and_end_with_the_state(self):
        state, recorder = self.run_turns(self.plan_turns(), layout="layered", compaction_max_chars=6000,
                                         compaction_keep_turns=1, max_context_bytes=60_000)
        self.assertIsNotNone(state.history_summary)
        messages, tools = recorder.requests[-1]
        self.assertEqual([m["role"] for m in messages].count("system"), 1)
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("Context layout:", messages[0]["content"])
        self.assertIn("Follow the user's actual request.", messages[0]["content"])      # guidance merged in
        reference = messages[1]
        self.assertTrue(reference["content"].startswith(REFERENCE_HEADER))
        self.assertIn("Use tabs in generated code.", reference["content"])
        self.assertIn(ANCHOR_HEADER, reference["content"])
        self.assertIn("GOAL: add divide; never edit tests", reference["content"])       # verbatim user words
        self.assertTrue(messages[-1]["content"].startswith(STATE_HEADER))
        self.assertIn("write divide", messages[-1]["content"])                           # the plan, at the end
        self.assertIn("search_history", [tool["function"]["name"] for tool in tools])
        # The plan changed between the last two requests of the turn: only the state block differs.
        earlier, _ = recorder.requests[-2]
        self.assertEqual(messages[:len(earlier) - 1], earlier[:-1])
        self.assertEqual(state.metadata["context"]["manifest"]["layout"], "layered")
        self.assertLessEqual(len(json.dumps(messages, ensure_ascii=False).encode()), 60_000)

    def test_legacy_puts_the_changing_plan_right_after_the_system_prompt(self):
        _, recorder = self.run_turns(self.plan_turns(), compaction_max_chars=6000, compaction_keep_turns=1,
                                     max_context_bytes=60_000)
        messages, _ = recorder.requests[-1]
        earlier, _ = recorder.requests[-2]
        same = next(i for i, (a, b) in enumerate(zip(messages, earlier)) if a != b)
        self.assertLessEqual(same, 3)              # the request already differs near its start

    def test_layout_is_validated_and_kept_by_the_session(self):
        with self.assertRaisesRegex(ValueError, "context.layout"):
            self.run_turns([("hi", [])], layout="sideways")
        state, _ = self.run_turns([("hi", [])], layout="layered", session="keep")
        self.assertEqual(state.metadata["context_config"], {"layout": "layered"})


class ClearingTests(Case):
    def state_with_results(self, count, size):
        from baseagent.agent.state import State
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "go"}]
        for index in range(count):
            messages.append({"role": "assistant", "tool_calls": [call(f"c{index}", "read_file", {"path": f"f{index}"})]})
            messages.append({"role": "tool", "tool_call_id": f"c{index}",
                             "content": json.dumps({"ok": True, "data": f"r{index}:" + "y" * size, "error": None})})
        return State(messages=messages, turn_start=1, session_id="clear", workspace_root=str(self.root),
                     max_context_bytes=60_000)

    def config(self):
        from baseagent.agent.spill import DEFAULT_CONFIG
        return {**DEFAULT_CONFIG, "clear_high_chars": 20_000, "clear_low_chars": 8_000, "clear_keep_recent": 2}

    def test_older_results_are_cleared_in_batches_and_stay_findable(self):
        spill, events = SpillStore(None), []
        state = self.state_with_results(4, 3_000)
        spill.apply(state, self.config(), lambda kind, **data: events.append(data))
        self.assertEqual(events, [])                          # older results 6000 chars: under the high mark
        state = self.state_with_results(10, 3_000)
        spill.apply(state, self.config(), lambda kind, **data: events.append(data))
        cleared = sorted(int(key) for key in state.metadata["spill_replacements"])
        self.assertEqual(len(cleared), 6)                      # 24000 older chars, down to 6000 at once
        self.assertTrue(all(data["reason"] == "clear" for data in events))
        before = dict(state.metadata["spill_replacements"])
        spill.apply(state, self.config(), lambda kind, **data: events.append(data))
        self.assertEqual(state.metadata["spill_replacements"], before)    # no change between batches
        from baseagent.tools.memory import project_history
        projected = project_history(state)
        stub = json.loads(projected[cleared[0]]["content"])["data"]
        self.assertTrue(stub["cleared_result"])
        self.assertEqual(stub["message_index"], cleared[0])
        self.assertLess(len(projected[cleared[0]]["content"]), 600)
        original = read_history(stub["message_index"], max_chars=2000, context=context_of(state))
        self.assertIn("r0:yyy", original["content"])
        # The hard limit never turns a cleared pointer into an omitted marker.
        view = ContextPolicy(12_000, 4_000).build(projected, [], preserve_turns=False)
        kept = [json.loads(m["content"])["data"] for m in view.messages if m["role"] == "tool"]
        self.assertTrue(any(isinstance(data, dict) and data.get("cleared_result") for data in kept))

    def batch_state(self, count, size, limit):
        from baseagent.agent.state import State
        calls = [call(f"b{index}", "read_file", {"path": f"f{index}"}) for index in range(count)]
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "read them all"},
                    {"role": "assistant", "tool_calls": calls}]
        messages += [{"role": "tool", "tool_call_id": f"b{index}",
                      "content": json.dumps({"ok": True, "data": f"file{index}:" + "z" * (size + index), "error": None})}
                     for index in range(count)]
        return State(messages=messages, turn_start=1, session_id="batch", workspace_root=str(self.root),
                     max_context_bytes=limit, max_tool_context_bytes=16_000)

    def test_a_step_whose_results_do_not_fit_stores_the_largest_in_files(self):
        from baseagent.agent.spill import DEFAULT_CONFIG
        from baseagent.tools.memory import project_history
        config = {**DEFAULT_CONFIG, "batch_fit": True}
        state, events, spill = self.batch_state(10, 9_000, 45_000), [], SpillStore(None)
        spill.apply(state, config, lambda kind, **data: events.append(data))
        spilled = sorted(int(key) for key in state.metadata["spill_replacements"])
        self.assertTrue(events and all(data["reason"] == "batch" for data in events))
        self.assertLess(len(spilled), 10)                           # only as many as needed, largest first
        self.assertIn(12, spilled)                                  # the largest result (index 12)
        projected = project_history(state)
        size = sum(len(json.dumps(m, ensure_ascii=False).encode()) for m in projected)
        self.assertLessEqual(size, int(45_000 * 0.75))
        stub = json.loads(projected[spilled[0]]["content"])["data"]
        self.assertTrue(stub["cleared_result"])
        self.assertIn("read it in parts", stub["note"])
        self.assertTrue(Path(self.root, stub["path"]).exists() or Path(stub["path"]).exists())
        # Off by default; a batch that fits is left alone.
        quiet, events = self.batch_state(10, 9_000, 45_000), []
        SpillStore(None).apply(quiet, dict(DEFAULT_CONFIG), lambda kind, **data: events.append(data))
        self.assertEqual(events, [])
        small, events = self.batch_state(3, 2_000, 45_000), []
        SpillStore(None).apply(small, config, lambda kind, **data: events.append(data))
        self.assertEqual(events, [])

    def test_clearing_is_off_without_marks(self):
        from baseagent.agent.spill import DEFAULT_CONFIG
        state, events = self.state_with_results(20, 3_000), []
        SpillStore(None).apply(state, dict(DEFAULT_CONFIG), lambda kind, **data: events.append(data))
        self.assertEqual(events, [])


class BudgeterTests(Case):
    """agent/budget.py: one budget, one ladder, recorded decisions."""

    def state(self, groups, size, limit, *, batch=1):
        from baseagent.agent.state import State
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "work through these"}]
        for group in range(groups):
            count = batch if group == groups - 1 else 1
            calls = [call(f"c{group}_{n}", "read_file", {"path": f"f{group}_{n}"}) for n in range(count)]
            messages.append({"role": "assistant", "tool_calls": calls})
            for n in range(count):
                messages.append({"role": "tool", "tool_call_id": f"c{group}_{n}",
                                 "content": json.dumps({"ok": True, "data": f"r{group}_{n}:" + "q" * size, "error": None})})
        return State(messages=messages, turn_start=1, session_id="budget", workspace_root=str(self.root),
                     max_context_bytes=limit, max_tool_context_bytes=16_000, turn_id="t1")

    def run_budgeter(self, state, spill=None):
        from baseagent.agent.budget import ContextBudgeter
        from baseagent.agent.spill import DEFAULT_CONFIG
        spill = spill or SpillStore(None)
        events, compactions = [], []
        ContextBudgeter(spill).apply(state, dict(DEFAULT_CONFIG), StructuredSummarizer(indexed=True),
                                     lambda kind, **data: events.append((kind, data)),
                                     lambda force: compactions.append(force))
        return events, compactions, spill

    def shown(self, state):
        from baseagent.tools.memory import project_history
        return project_history(state)

    def test_under_the_high_mark_nothing_changes(self):
        state = self.state(4, 2_000, 60_000)
        events, compactions, _ = self.run_budgeter(state)
        self.assertEqual(compactions, [False])               # compaction's own trigger still runs
        self.assertNotIn("spill_replacements", state.metadata)
        self.assertEqual([kind for kind, _ in events], [])

    def test_older_results_become_pointers_before_anything_else(self):
        state = self.state(12, 3_000, 40_000)
        events, _, spill = self.run_budgeter(state)
        (kind, data), = [event for event in events if event[0] == "context_budget"]
        self.assertEqual(list(data["actions"]), ["pointer_older"])
        self.assertLessEqual(data["after"], data["target"])
        reasons = {record["reason"] for record in state.metadata["spill_replacements"].values()}
        self.assertEqual(reasons, {"pointer"})
        self.assertNotIn("turn_summaries", state.metadata)
        before = json.dumps(self.shown(state))
        events, _, _ = self.run_budgeter(state, spill)     # recorded: the next pass changes nothing
        self.assertEqual(json.dumps(self.shown(state)), before)

    def test_a_latest_step_that_does_not_fit_gets_excerpts(self):
        state = self.state(2, 9_000, 30_000, batch=8)
        events, _, _ = self.run_budgeter(state)
        (kind, data), = [event for event in events if event[0] == "context_budget"]
        self.assertIn("latest_step", data["actions"])
        reasons = [record["reason"] for record in state.metadata["spill_replacements"].values()]
        self.assertIn("excerpt", reasons)
        stub = next(json.loads(m["content"])["data"] for m in self.shown(state)
                    if m["role"] == "tool" and '"excerpt": true' in m["content"])
        self.assertTrue(stub["head"].startswith("r1_"))
        self.assertIn("read_file", stub["note"])

    def test_a_very_long_turn_summarizes_its_older_exchanges(self):
        state = self.state(80, 1_500, 30_000)
        events, _, _ = self.run_budgeter(state)
        (kind, data), = [event for event in events if event[0] == "context_budget"]
        self.assertIn("summarize_turn", data["actions"])
        self.assertLessEqual(data["after"], data["budget"])
        shown = self.shown(state)
        summaries = [m for m in shown if m["role"] == "assistant" and m.get("content", "").startswith("In-turn summary")]
        self.assertEqual(len(summaries), 1)
        self.assertTrue(summaries[0]["content"].startswith("In-turn summary of earlier steps #2-"))
        self.assertIn("earlier steps not listed; search_history finds them", summaries[0]["content"])
        self.assertRegex(summaries[0]["content"], r"\[#\d+\] read_file")                # result index kept
        # Still valid: every tool call shown has its result, every result its call; the latest exchanges stay.
        calls = {c["id"] for m in shown if m["role"] == "assistant" for c in m.get("tool_calls") or []}
        results = {m["tool_call_id"] for m in shown if m["role"] == "tool"}
        self.assertEqual(calls, results)
        self.assertIn("c79_0", calls)
        self.assertIn("r0_0:qqq", read_history(3, max_chars=200, context=context_of(state))["content"])
        found = search_history("r0_0", context=context_of(state))["matches"]
        self.assertEqual(found[0]["message_index"], 3)

    def test_turn_summaries_outlive_their_turn_until_compaction_covers_them(self):
        from baseagent.tools.memory import history_digest
        state = self.state(80, 1_500, 30_000)
        self.run_budgeter(state)
        state.messages += [{"role": "assistant", "content": "done"}, {"role": "user", "content": "next"}]
        state.turn_start, state.turn_id = len(state.messages) - 1, "t2"
        self.assertTrue(any(m.get("content", "").startswith("In-turn summary") for m in self.shown(state)))
        end = state.turn_start
        state.history_summary = {"content": "old turns", "through_message": end,
                                 "source_digest": history_digest(state.messages[1:end]), "turn_id": "t2",
                                 "preserve_instructions": True}
        state.compaction_keep_turns = 1
        self.assertFalse(any(m.get("content", "").startswith("In-turn summary") for m in self.shown(state)))


class SpillCleanupTests(Case):
    def spilled_session(self, session):
        model = Script()
        model.replies = [{"tool_calls": [call("r1", "read_file", {"path": "big0.txt"})]}, {"content": "done"}]
        work = Workspace(self.root)
        run_agent(model, "read it", tools=assemble_capabilities(work), store=SessionStore(self.db), session_id=session,
                  workspace_root=self.root, runtime_config={"spill": {"single_chars": 100}})
        directory = self.db.parent / "spill" / session
        self.assertTrue(any(directory.glob("*.txt")))
        return directory

    def test_deleting_a_session_removes_its_stored_outputs(self):
        directory = self.spilled_session("gone")
        other = self.spilled_session("kept")
        SessionStore(self.db).delete_session("gone")
        self.assertFalse(directory.exists())
        self.assertTrue(any(other.glob("*.txt")))                 # another session's files stay

    def test_cleanup_removes_them_too_and_never_follows_a_link(self):
        import os
        from unittest.mock import patch
        directory = self.spilled_session("old")
        with patch("time.time", return_value=__import__("time").time() + 10 * 86400):
            result = SessionStore(self.db).cleanup(86400, dry_run=False)
        self.assertIn("old", result["deleted"])
        self.assertFalse(directory.exists())
        from baseagent.session.maintenance import remove_spill
        outside = self.db.parent / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        link = self.db.parent / "spill" / "linked"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except OSError:
            self.skipTest("symbolic links are not available here")
        self.assertTrue(remove_spill(SessionStore(self.db), "linked"))
        self.assertTrue((outside / "keep.txt").exists())
        self.assertFalse(remove_spill(SessionStore(self.db), "../outside"))


class HistorySearchTests(Case):
    def test_search_finds_summarized_and_tool_text(self):
        from baseagent.agent.state import State
        state = State(messages=[{"role": "system", "content": "s"},
                                {"role": "user", "content": "the codename is BLUE-HERON"},
                                {"role": "assistant", "tool_calls": [call("c1", "read_file", {"path": "notes.md"})]},
                                {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true, "data": "port=8471"}'},
                                {"role": "assistant", "content": "done"}])
        found = search_history("blue heron", context=context_of(state))
        self.assertEqual([hit["message_index"] for hit in found["matches"]], [1])   # every word, any order
        self.assertEqual(search_history("heron green", context=context_of(state))["matches"], [])
        found = search_history("BLUE-HERON", context=context_of(state))
        self.assertEqual(found["matches"][0]["message_index"], 1)
        found = search_history(r"port=\d+", regex=True, roles=["tool"], context=context_of(state))
        self.assertEqual((found["matches"][0]["message_index"], found["matches"][0]["tool_call_id"]), (3, "c1"))
        self.assertEqual(search_history("notes.md", context=context_of(state))["matches"][0]["message_index"], 2)
        from baseagent.tools.result import ToolFailure
        with self.assertRaises(ToolFailure):
            search_history("(", regex=True, context=context_of(state))

    def test_search_history_is_registered_only_when_asked(self):
        plain = assemble_capabilities(Workspace(self.root))
        searching = assemble_capabilities(Workspace(self.root), extensions=(HISTORY_SEARCH,))
        self.assertNotIn("search_history", [spec["function"]["name"] for spec in plain.specs()])
        self.assertIn("search_history", [spec["function"]["name"] for spec in searching.specs()])


class SummaryTests(unittest.TestCase):
    def history(self):
        return [{"role": "user", "content": "fix it"},
                {"role": "assistant", "tool_calls": [call("a", "run_command", {"argv": ["make"]})]},
                {"role": "tool", "tool_call_id": "a", "content": json.dumps(
                    {"ok": False, "data": None, "error": {"code": "execution_failed", "message": "no rule"}})},
                {"role": "assistant", "tool_calls": [call("b", "read_file", {"path": "Makefile"})]},
                {"role": "tool", "tool_call_id": "b", "content": '{"ok": true, "data": "all:", "error": null}'},
                {"role": "assistant", "content": "done"}]

    def test_indexed_summary_marks_steps_and_keeps_failures(self):
        summary = StructuredSummarizer(indexed=True).summarize(self.history(), indices=[1, 2, 3, 4, 5, 6])
        self.assertIn("[#3] run_command", summary)
        self.assertIn("[#5] read_file", summary)
        self.assertIn("Failed attempts:\n- [#3] run_command", summary)
        plain = StructuredSummarizer().summarize(self.history(), indices=[1, 2, 3, 4, 5, 6])
        self.assertNotIn("[#", plain)
        self.assertNotIn("Failed attempts", plain)

    def test_hybrid_summary_adds_validated_notes_or_keeps_the_skeleton(self):
        class Notes:
            def __init__(self, reply):
                self.reply = reply

            def complete(self, messages, tools):
                if isinstance(self.reply, Exception):
                    raise self.reply
                return ModelResponse({"role": "assistant", "content": self.reply}, TokenUsage(10, 5, 15))

        good = HybridSummarizer(Notes('{"decisions": ["use plan B because no cache"], "ruled_out": [], '
                                      '"next_steps": ["add tests"]}'))
        summary = good.summarize(self.history(), indices=[1, 2, 3, 4, 5, 6])
        self.assertIn(NOTES_HEADER, summary)
        self.assertIn("- use plan B because no cache", summary)
        self.assertIn("[#3] run_command", summary)               # the skeleton is still there
        self.assertEqual((good.calls, good.failures, len(good.usage)), (1, 0, 1))
        for reply in ("not json", '{"decisions": "one string"}', RuntimeError("down")):
            hybrid = HybridSummarizer(Notes(reply))
            text = hybrid.summarize(self.history(), indices=[1, 2, 3, 4, 5, 6])
            self.assertNotIn(NOTES_HEADER, text)
            self.assertEqual(hybrid.failures, 1)


class InheritedContextTests(unittest.TestCase):
    def state(self):
        from baseagent.agent.state import State
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "GOAL: keep the API stable"}]
        for index in range(15):
            messages += [{"role": "user", "content": f"turn {index}"}, {"role": "assistant", "content": f"answer {index}"}]
        messages += [{"role": "assistant", "tool_calls": [call("c", "read_file", {"path": "x.py"})]},
                     {"role": "tool", "tool_call_id": "c", "content": '{"ok": true, "data": "big text", "error": null}'}]
        return State(messages=messages, plan=[{"id": "a", "title": "t", "status": "pending", "step": "write it"}])

    def test_modes(self):
        state = self.state()
        self.assertIsNone(inherited_context(state, "none"))
        brief = inherited_context(state, "brief")
        self.assertTrue(brief.startswith(INHERITED_HEADER))
        self.assertIn("GOAL: keep the API stable", brief)        # the first words survive a long session
        self.assertIn("turn 14", brief)
        self.assertNotIn("answer 14", brief)
        recent = inherited_context(state, "recent:1")
        self.assertIn("assistant: answer 14", recent)
        self.assertIn("call read_file", recent)
        self.assertNotIn("big text", recent.split("最近")[1].replace("ok: big text", ""))
        with self.assertRaises(ValueError):
            inherited_context(state, "recent:0")


class BudgetTests(unittest.TestCase):
    def args(self, **values):
        names = ("context_window_tokens", "max_context_bytes", "max_tool_context_bytes", "compaction_window_tokens",
                 "compaction_max_chars", "compaction_reserve_tokens", "compaction_safety_tokens", "spill_total_chars",
                 "max_completion_tokens")
        return argparse.Namespace(**{name: None for name in names} | values)

    def test_window_derives_the_limits_that_are_not_set(self):
        args = self.args(context_window_tokens=65_536, max_completion_tokens=16_384)
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"BASEAGENT_LLM_MAX_TOKENS": ""}):
            derive_context_budget(args)
        self.assertEqual(args.max_context_bytes, int((65_536 - 16_384 - 4_096) * 3.2))
        trigger_chars = (args.compaction_window_tokens - args.compaction_reserve_tokens - args.compaction_safety_tokens) * 4
        self.assertLess(trigger_chars, args.max_context_bytes)    # compaction comes before the hard limit
        self.assertGreater(trigger_chars, args.max_context_bytes * 0.7)
        self.assertEqual(args.max_tool_context_bytes, 14_417)
        explicit = self.args(context_window_tokens=65_536, max_context_bytes=50_000)
        derive_context_budget(explicit)
        self.assertEqual(explicit.max_context_bytes, 50_000)
        untouched = self.args()
        derive_context_budget(untouched)
        self.assertIsNone(untouched.max_context_bytes)


class CliTests(Case):
    def test_layered_one_shot_and_context_report(self):
        model = Script()
        model.replies = [{"tool_calls": [call("r1", "read_file", {"path": "big0.txt"})]}, {"content": "read"}]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = main(["--root", str(self.root), "--db", str(self.db), "--session", "cli", "--context-layout", "layered",
                         "--context-window-tokens", "32768", "read big0.txt"], model_factory=lambda args: model)
        self.assertEqual(code, 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--db", str(self.db), "--session", "cli", "--context-report"]), 0)
        self.assertIn("布局 layered", out.getvalue())
        self.assertIn("窗口 32768 tokens", out.getvalue())
        state = SessionStore(self.db).load("cli")
        self.assertEqual(state.metadata["context_config"]["layout"], "layered")
        self.assertNotIn("clear_high_chars", state.metadata["spill_config"])      # the budgeter decides instead


class ManifestUnitTests(unittest.TestCase):
    def test_layers_and_sources(self):
        messages = [{"role": "system", "content": "prompt"},
                    {"role": "user", "content": REFERENCE_HEADER + "\nrules"},
                    {"role": "user", "content": "question"},
                    {"role": "user", "content": STATE_HEADER + "\n[plan]\n..."}]
        described = manifest(messages, [{"type": "function", "function": {"name": "t"}}], layout="layered")
        self.assertEqual(described["layers"]["project"]["messages"], 1)
        self.assertEqual(described["layers"]["state"]["messages"], 1)
        self.assertEqual(described["first_volatile"], 3)
        self.assertEqual(described["tools"]["count"], 1)


if __name__ == "__main__":
    unittest.main()
