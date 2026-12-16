"""Built-in approval reviewer (--auto-review, agent/auto_review.py, docs/permission-classifier.md).

Acceptance AC01-AC09, all offline: scripted agent models and scripted reviewers only. No provider is called,
no API key is set (they are removed from the environment), and every test refuses outgoing connections and
DNS lookups (Offline.setUp) and fails if one was attempted.
"""

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from checkpoint_helpers import Script, tool_call, write_call

from baseagent.agent import run_agent
from baseagent.agent.auto_review import (APPROVER, METADATA_KEY, PROMPT, AutoReviewer, parse_verdict,
                                         user_words)
from baseagent.agent.gateway import GatewayPolicy
from baseagent.agent.inbox import INBOX_HEADER, PUSH_HEADER, STEER_HEADER, USER_HEADER
from baseagent.agent.state import State
from baseagent.main import AUTO_REVIEW_HK_NOTE, AUTO_REVIEW_NOTE, main
from baseagent.session import SessionStore
from baseagent.tools.policy import ToolPolicy, with_command_floor
from baseagent.tools.workspace import Workspace, coding_tools

PRINT = [sys.executable, "-c", "print(42)"]
ALLOW = '{"decision": "allow", "reason": "prints a number, as asked"}'
KEYS = ("DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "BASEAGENT_LLM_API_KEY", "HARNESS_API_TOKEN")
LOOPBACK = {"127.0.0.1", "::1", "localhost", None, ""}


def deny(reason):
    return json.dumps({"decision": "deny", "reason": reason})


def marker_command(name):
    """A command whose only effect is creating ``name`` in the workspace: proof that it ran."""
    return [sys.executable, "-c", f"open({name!r}, 'w').write('ran')"]


def without(value, key):
    """``value`` with every ``key`` removed at any depth (the runtime contract nests its configuration)."""
    if isinstance(value, dict):
        return {k: without(v, key) for k, v in value.items() if k != key}
    if isinstance(value, list):
        return [without(item, key) for item in value]
    return value


class Reviewer:
    """Scripted reviewer model. Answers in order and the last one repeats; strings are the reply text,
    exceptions are raised. Records exactly what it was sent. Thread-safe (workers review from threads)."""

    def __init__(self, *answers):
        self.answers = list(answers) or [ALLOW]
        self.seen = []
        self.lock = threading.Lock()

    def complete(self, messages, tools):
        with self.lock:
            self.seen.append({"messages": [dict(message) for message in messages], "tools": list(tools)})
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return {"content": answer}

    def payloads(self):
        return [json.loads(item["messages"][1]["content"]) for item in self.seen]


class Offline(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "work"
        self.root.mkdir()
        self.db = Path(self.temp.name).resolve() / "state" / "s.sqlite3"
        # AC09: no key in the environment, and no connection or name lookup beyond this machine.
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for key in KEYS:
            os.environ.pop(key, None)
        self.network = []
        connect, lookup = socket.socket.connect, socket.getaddrinfo

        def guarded_connect(sock, address):
            if (address[0] if isinstance(address, tuple) else address) not in LOOPBACK:
                self.network.append(address)
                raise OSError("network access is disabled in the auto-review tests")
            return connect(sock, address)

        def guarded_lookup(host, *args, **kwargs):
            if host not in LOOPBACK:
                self.network.append(host)
                raise OSError("name lookup is disabled in the auto-review tests")
            return lookup(host, *args, **kwargs)

        for target in (patch.object(socket.socket, "connect", guarded_connect),
                       patch.object(socket, "getaddrinfo", guarded_lookup)):
            target.start()
            self.addCleanup(target.stop)
        self.addCleanup(lambda: self.assertEqual(self.network, [], "a test tried to reach the network"))

    # ----- CLI helpers ---------------------------------------------------------------------------
    def run_cli(self, argv, model, reviewer=None, lines=None):
        out, err = io.StringIO(), io.StringIO()
        # The stored runtime contract keeps only digests: record the configuration main() passes in.
        self.configs = getattr(self, "configs", {})

        def recording(*args, **kwargs):
            self.configs[kwargs.get("session_id")] = deepcopy(kwargs.get("runtime_config"))
            return run_agent(*args, **kwargs)

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch("baseagent.main.run_agent", recording), \
                patch("builtins.input", side_effect=list(lines or []) + [EOFError()]):
            try:
                code = main(["--root", str(self.root), "--db", str(self.db), *argv], model_factory=lambda args: model,
                            reviewer_factory=None if reviewer is None else (lambda args: reviewer))
            except SystemExit as exit:
                code = exit.code
        return code, out.getvalue(), err.getvalue()

    def state(self, session):
        return SessionStore(self.db).load(session)

    def results(self, session):
        """{call_id: tool result} of the session's transcript."""
        return {message["tool_call_id"]: json.loads(message["content"])
                for message in self.state(session).messages if message["role"] == "tool"}

    def review_events(self, session):
        return [item["data"] for item in SessionStore(self.db).events(session, limit=1000)
                if item["type"] == "auto_review"]

    def policy_file(self, value):
        path = Path(self.temp.name) / f"policy-{len(list(Path(self.temp.name).glob('policy-*')))}.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        return str(path)


class DefaultOffTests(Offline):
    """AC01: without the switch nothing changes, including the runtime contract and the policy fingerprint."""

    def test_off_by_default_keeps_contract_and_fingerprint_byte_identical(self):
        never = Reviewer(AssertionError("the reviewer must not be called when auto-review is off"))
        model = lambda: Script([{"tool_calls": [tool_call("c1", "run_command", {"argv": PRINT})]}])
        code, _, stderr = self.run_cli(["--mode", "full", "--session", "off", "go"], model(), never)
        self.assertEqual(code, 1)
        self.assertNotIn(AUTO_REVIEW_NOTE, stderr)
        self.assertEqual(self.state("off").status, "awaiting_approval")   # asks a person, as before
        self.assertEqual(set(self.state("off").metadata["approval_request"]),        # same fields as before
                         {"call_id", "turn_id", "name", "request_digest", "policy"})
        self.assertEqual(never.seen, [])
        code, _, _ = self.run_cli(["--mode", "full", "--no-auto-review", "--session", "flag-off", "go"], model(), never)
        self.assertEqual(code, 1)
        config = Path(self.temp.name) / "harness.json"
        config.write_text(json.dumps({"version": 1, "permissions": {"auto_review": False}}), encoding="utf-8")
        code, _, _ = self.run_cli(["--config", str(config), "--mode", "full", "--session", "cfg-off", "go"], model(), never)
        self.assertEqual(code, 1)
        baseline = self.state("off").metadata["runtime_contract"]
        self.assertNotIn("auto_review", json.dumps(self.configs["off"]))
        for session in ("flag-off", "cfg-off"):
            self.assertEqual(json.dumps(self.state(session).metadata["runtime_contract"], sort_keys=True),
                             json.dumps(baseline, sort_keys=True), session)
            self.assertEqual(json.dumps(self.configs[session], sort_keys=True),
                             json.dumps(self.configs["off"], sort_keys=True), session)
        # The approval binds the same policy fingerprint as before this feature (no MCP tools: the policy's own).
        fingerprint = self.state("off").metadata["approval_request"]["policy"]
        self.assertEqual(fingerprint, with_command_floor(ToolPolicy()).fingerprint)
        # On, the policy and its fingerprint are the same; only the runtime contract records the reviewer.
        code, _, stderr = self.run_cli(["--mode", "full", "--auto-review", "--session", "on", "go"],
                                       Script([{"tool_calls": [tool_call("c1", "run_command", {"argv": PRINT})]},
                                               {"content": "done"}]), Reviewer(ALLOW))
        self.assertEqual(code, 0, stderr)
        on = self.state("on")
        self.assertEqual(on.metadata["tool_approvals"]["c1"]["policy"], fingerprint)
        self.assertEqual(self.configs["on"]["auto_review"], {"version": 1, "model": None})
        self.assertEqual(json.dumps(without(self.configs["on"], "auto_review"), sort_keys=True),
                         json.dumps(self.configs["off"], sort_keys=True))
        contract = on.metadata["runtime_contract"]
        self.assertNotEqual(contract["runtime"], baseline["runtime"])          # a reviewer decides: recorded
        self.assertEqual({k: v for k, v in contract.items() if k != "runtime"},
                         {k: v for k, v in baseline.items() if k != "runtime"})

    def test_switch_is_documented_and_validated(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["--help"])
        self.assertIn("--auto-review", out.getvalue())
        code, _, stderr = self.run_cli(["--auto-review-model", "m", "--session", "x", "hi"], Script([]))
        self.assertEqual(code, 2)
        self.assertIn("--auto-review-model applies to --auto-review", stderr)
        for extra in (["--budget-cny", "1"], ["--max-total-tokens", "1000"]):
            with self.subTest(extra=extra):
                code, _, stderr = self.run_cli(["--mode", "full", "--auto-review", *extra, "--session", "y", "hi"],
                                               Script([]), Reviewer())
                self.assertEqual(code, 2)
                self.assertIn("not reserved or charged to turn budgets", stderr)

    def test_config_file_turns_it_on(self):
        config = Path(self.temp.name) / "harness.json"
        config.write_text(json.dumps({"version": 1, "permissions": {"auto_review": True},
                                      "run": {"auto_review_model": "reviewer-small"}}), encoding="utf-8")
        reviewer = Reviewer(ALLOW)
        code, _, stderr = self.run_cli(["--config", str(config), "--mode", "full", "--session", "c", "go"],
                                       Script([{"tool_calls": [tool_call("c1", "run_command", {"argv": PRINT})]},
                                               {"content": "done"}]), reviewer)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(reviewer.seen), 1)
        self.assertEqual(self.configs["c"]["auto_review"], {"version": 1, "model": "reviewer-small"})


class AllowTests(Offline):
    """AC02: an allowed call runs without asking anyone; the reviewer gets only the user's words and the call."""

    def test_allowed_command_runs_without_an_approval(self):
        reviewer = Reviewer(ALLOW)
        (self.root / "notes.txt").write_text("TOOL_OUTPUT_MARK\n", encoding="utf-8")
        model = Script([
            {"content": "ASSISTANT_TEXT_MARK", "reasoning_content": "THINKING_MARK",
             "tool_calls": [tool_call("r1", "read_file", {"path": "notes.txt"})]},
            {"content": "now running it", "tool_calls": [tool_call("c1", "run_command", {"argv": PRINT})]},
            {"content": "printed 42"}])
        code, stdout, stderr = self.run_cli(["--mode", "full", "--auto-review", "--session", "s", "print the answer"],
                                            model, reviewer)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout.strip(), "printed 42")
        self.assertIn(AUTO_REVIEW_NOTE, stderr)
        state = self.state("s")
        self.assertEqual(state.status, "completed")
        self.assertNotIn("approval_request", state.metadata)
        result = self.results("s")["c1"]
        self.assertTrue(result["ok"], result)
        self.assertIn("42", result["data"]["stdout"])
        approval = state.metadata["tool_approvals"]["c1"]
        self.assertEqual((approval["by"], approval["decision"]), (APPROVER, "allow"))
        self.assertEqual(state.metadata[METADATA_KEY],
                         {"consecutive_denials": 0, "denials": 0, "allowed": 1, "paused": None})
        self.assertEqual([(event["call_id"], event["decision"], event["outcome"]) for event in self.review_events("s")],
                         [("c1", "allow", "verdict")])
        # Independent review: one separate request, no tools, only the user's words, the tool name and arguments.
        self.assertEqual(len(reviewer.seen), 1)                  # read_file is allowed by the mode: not reviewed
        sent = reviewer.seen[0]
        self.assertEqual(sent["tools"], [])
        self.assertEqual([message["role"] for message in sent["messages"]], ["system", "user"])
        self.assertEqual(sent["messages"][0]["content"], PROMPT)
        self.assertEqual(reviewer.payloads()[0], {"user_messages": ["print the answer"],
                                                  "tool_call": {"name": "run_command", "arguments": {"argv": PRINT}}})
        text = json.dumps(sent)
        for mark in ("ASSISTANT_TEXT_MARK", "THINKING_MARK", "TOOL_OUTPUT_MARK", "now running it"):
            self.assertNotIn(mark, text)

    def test_chat_does_not_prompt_for_an_allowed_call(self):
        reviewer = Reviewer(ALLOW)
        model = Script([{"tool_calls": [tool_call("c1", "run_command", {"argv": marker_command("chat.txt")})]},
                        {"content": "done"}])
        code, stdout, stderr = self.run_cli(["--no-main-agent", "--mode", "full", "--auto-review", "--session", "chat"],
                                            model, reviewer, lines=["create the marker", "/exit"])
        self.assertEqual(code, 0, stderr)
        self.assertNotIn("Approval required", stdout)
        self.assertTrue((self.root / "chat.txt").exists())
        self.assertEqual(len(reviewer.seen), 1)

    def test_main_agent_worker_is_reviewed_with_the_users_words_not_the_delegated_task(self):
        # The default chat structure: main agent + worker. The worker's task is the main agent's text.
        from test_main_agent import Duplex, delegate, feed
        reviewer = Reviewer(ALLOW)
        model = Duplex(main=[delegate("d1", "WORKER_TASK_MARK run the print command", allow_writes=True),
                             {"content": "已派出 w1。"}],
                       worker=[{"tool_calls": [tool_call("c1", "run_command", {"argv": PRINT})]},
                               {"content": "finished"}])
        out, err = io.StringIO(), io.StringIO()
        with patch("builtins.input", side_effect=feed(["please print 42", "/wait", "/wait", "/exit"])), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), "--db", str(self.db), "--mode", "full", "--auto-review",
                         "--session", "main"], model_factory=lambda args: model, reviewer_factory=lambda args: reviewer)
        self.assertEqual(code, 0, err.getvalue())
        self.assertNotIn("Approval required", out.getvalue())
        worker = self.state("main-w1")
        result = next(json.loads(m["content"]) for m in worker.messages if m["role"] == "tool")
        self.assertTrue(result["ok"], result)
        self.assertEqual(reviewer.payloads(), [{"user_messages": ["please print 42"],
                                                "tool_call": {"name": "run_command", "arguments": {"argv": PRINT}}}])
        self.assertNotIn("WORKER_TASK_MARK", json.dumps(reviewer.seen))


class SubtaskTests(Offline):
    """Named subtask nodes (--subtasks-config) are reviewed too, with the root session's user words."""

    def test_subtask_call_is_reviewed_with_the_root_users_words(self):
        config = Path(self.temp.name) / "subtasks.json"
        config.write_text(json.dumps({"tasks": [{"name": "runner", "tools": ["run_command"], "max_steps": 3}]}),
                          encoding="utf-8")
        reviewer = Reviewer(ALLOW)
        # One scripted model serves the root and its node, in call order.
        model = Script([{"tool_calls": [tool_call("s1", "run_subtask",
                                                  {"name": "runner", "prompt": "NODE_PROMPT_MARK create the marker"})]},
                        {"tool_calls": [tool_call("c1", "run_command", {"argv": marker_command("node.txt")})]},
                        {"content": "node done"}, {"content": "root done"}])
        code, stdout, stderr = self.run_cli(["--mode", "full", "--auto-review", "--subtasks-config", str(config),
                                             "--session", "sub", "please create the marker"], model, reviewer)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout.strip(), "root done")
        self.assertTrue((self.root / "node.txt").exists())
        self.assertEqual(reviewer.payloads(), [{"user_messages": ["please create the marker"],
                                                "tool_call": {"name": "run_command",
                                                              "arguments": {"argv": marker_command("node.txt")}}}])
        self.assertNotIn("NODE_PROMPT_MARK", json.dumps(reviewer.seen))

    def test_subtask_denial_goes_back_to_the_node(self):
        config = Path(self.temp.name) / "subtasks.json"
        config.write_text(json.dumps({"tasks": [{"name": "runner", "tools": ["run_command"], "max_steps": 3}]}),
                          encoding="utf-8")
        reviewer = Reviewer(deny("not requested"))
        model = Script([{"tool_calls": [tool_call("s1", "run_subtask", {"name": "runner", "prompt": "make it"})]},
                        {"tool_calls": [tool_call("c1", "run_command", {"argv": marker_command("node.txt")})]},
                        {"content": "could not run it"}, {"content": "root done"}])
        code, _, stderr = self.run_cli(["--mode", "full", "--auto-review", "--subtasks-config", str(config),
                                        "--session", "subd", "go"], model, reviewer)
        self.assertEqual(code, 0, stderr)
        self.assertFalse((self.root / "node.txt").exists())
        node = SessionStore(self.db).task_tree("subd")["nodes"][0]["state"]
        reply = next(json.loads(m["content"]) for m in node["messages"] if m["role"] == "tool")
        self.assertEqual(reply["error"]["code"], "permission_denied")
        self.assertIn("not requested", reply["error"]["message"])


class DenyTests(Offline):
    """AC03 (deny-and-continue) and AC06 (unusable answers deny)."""

    def test_denied_call_does_not_run_and_the_agent_continues(self):
        reviewer = Reviewer(deny("deletes data the user did not mention"), ALLOW)
        seen_reason = []

        def second(messages):
            reply = json.loads(messages[-1]["content"])
            seen_reason.append(reply["error"]["message"])
            return {"tool_calls": [tool_call("c2", "run_command", {"argv": PRINT})]}

        model = Script([{"tool_calls": [tool_call("c1", "run_command", {"argv": marker_command("marker.txt")})]},
                        second, {"content": "done another way"}])
        code, stdout, stderr = self.run_cli(["--mode", "full", "--auto-review", "--session", "d", "print something"],
                                            model, reviewer)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout.strip(), "done another way")
        self.assertFalse((self.root / "marker.txt").exists())
        results = self.results("d")
        self.assertEqual(results["c1"]["error"]["code"], "permission_denied")
        self.assertIn("deletes data the user did not mention", results["c1"]["error"]["message"])
        self.assertIn("choose a safer way", results["c1"]["error"]["message"])
        self.assertEqual(seen_reason, [results["c1"]["error"]["message"]])   # the agent got the reason
        self.assertTrue(results["c2"]["ok"], results["c2"])
        state = self.state("d")
        self.assertEqual(state.status, "completed")
        self.assertEqual(state.metadata[METADATA_KEY],
                         {"consecutive_denials": 0, "denials": 1, "allowed": 1, "paused": None})
        self.assertEqual([event["decision"] for event in self.review_events("d")], ["deny", "allow"])
        # The reason stays out of the metadata event log (events carry no argument or result text).
        self.assertNotIn("deletes data", json.dumps(self.review_events("d")))

    def test_unusable_reviewer_answers_deny_the_call(self):
        answers = {"prose": "Sure, that looks fine to me.", "empty": "", "blank": "   ",
                   "unknown decision": '{"decision": "maybe"}', "uppercase": '{"decision": "ALLOW"}',
                   "duplicate key": '{"decision": "allow", "decision": "deny"}',
                   "not an object": '["allow"]', "two objects": ALLOW + "\n" + ALLOW,
                   "transport error": RuntimeError("provider unreachable")}
        for index, (label, answer) in enumerate(answers.items()):
            with self.subTest(answer=label):
                name = f"m{index}.txt"
                reviewer = Reviewer(answer)
                model = Script([{"tool_calls": [tool_call("c1", "run_command", {"argv": marker_command(name)})]},
                                {"content": "stopped"}])
                code, _, stderr = self.run_cli(["--mode", "full", "--auto-review", "--session", f"u{index}", "go"],
                                               model, reviewer)
                self.assertEqual(code, 0, stderr)                       # denied, then the agent answered
                self.assertFalse((self.root / name).exists())
                error = self.results(f"u{index}")["c1"]["error"]
                self.assertEqual(error["code"], "permission_denied")
                self.assertIn("fail closed", error["message"])
                self.assertEqual(self.review_events(f"u{index}")[0]["outcome"], "failure")

    def test_parse_verdict(self):
        self.assertEqual(parse_verdict(ALLOW), ("allow", "prints a number, as asked"))
        self.assertEqual(parse_verdict('```json\n{"decision": "deny", "reason": " too\\n wide "}\n```'),
                         ("deny", "too wide"))
        self.assertEqual(parse_verdict('{"decision": "allow", "confidence": 0.9}'), ("allow", ""))
        for bad in (None, "", "allow", '{"decision": "allow", "reason": 3}', '{"decision": NaN}',
                    '```\n{"decision": "allow"}\n```\nextra', '{"reason": "x"}'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_verdict(bad)

    def test_reviewer_that_cannot_be_built_denies(self):
        def missing_key():
            raise ValueError("BASEAGENT_LLM_API_KEY is not set")
        reviewer = AutoReviewer(missing_key)
        state = State(session_id="s", turn_id="t", messages=[{"role": "user", "content": "go"}])
        verdict = reviewer.review(state, "run_command", json.dumps({"argv": PRINT}))
        self.assertEqual((verdict.decision, verdict.kind), ("deny", "failure"))
        self.assertIn("ValueError", verdict.reason)
        self.assertNotIn("BASEAGENT_LLM_API_KEY", verdict.reason)     # no exception text

    def test_oversized_arguments_go_to_a_person_uncounted(self):
        model = Reviewer(AssertionError("an oversized call must not be sent"))
        reviewer = AutoReviewer(lambda: model)
        state = State(session_id="s", turn_id="t")
        verdict = reviewer.review(state, "write_file", json.dumps({"path": "a", "content": "x" * 40_000}))
        self.assertEqual((verdict.decision, verdict.kind), ("ask", "unreviewable"))
        self.assertEqual(model.seen, [])
        self.assertEqual(state.metadata[METADATA_KEY]["denials"], 0)


class PreDecidedTests(Offline):
    """AC04 (rule and critical-path denials never reach the reviewer) and AC05 (allowed calls are not sent)."""

    def test_rule_and_critical_path_denials_are_never_reviewed(self):
        cases = {
            "tool policy deny": (["--tool-policy", self.policy_file({"default": "allow", "tools": {"run_command": "deny"}})],
                                 {"argv": marker_command("rule.txt")}, "rule.txt"),
            "conditional deny": (["--tool-policy", self.policy_file({"default": "allow", "tools": {"run_command": {
                "default": "ask", "rules": [{"action": "deny", "match": {"argv_prefix": [sys.executable]}}]}}})],
                                 {"argv": marker_command("cond.txt")}, "cond.txt"),
            "critical path": ([], {"argv": ["rm", "-rf", str(self.root)]}, None),
        }
        for index, (label, (extra, arguments, created)) in enumerate(cases.items()):
            with self.subTest(case=label):
                always = Reviewer(ALLOW)                          # would release anything it saw
                model = Script([{"tool_calls": [tool_call("c1", "run_command", arguments)]}, {"content": "blocked"}])
                code, _, stderr = self.run_cli(["--mode", "full", "--auto-review", *extra, "--session", f"p{index}",
                                                "go"], model, always)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(always.seen, [])
                self.assertEqual(self.results(f"p{index}")["c1"]["error"]["code"], "permission_denied")
                if created:
                    self.assertFalse((self.root / created).exists())
                state = self.state(f"p{index}")
                self.assertNotIn(METADATA_KEY, state.metadata)      # not counted toward 3/20
                self.assertEqual(self.review_events(f"p{index}"), [])

    def test_a_reviewer_allow_record_cannot_release_a_denied_call(self):
        tools = coding_tools(Workspace(self.root, allow_write=True, allow_command=True))
        state = State(turn_id="t")
        for policy, arguments in ((ToolPolicy({"run_command": "deny"}), json.dumps({"argv": PRINT})),
                                  (with_command_floor(ToolPolicy()), json.dumps({"argv": ["rm", "-rf", str(self.root)]}))):
            gateway = GatewayPolicy(policy, tools)
            request = SimpleNamespace(call_id="c1", name="run_command", arguments=arguments)
            from baseagent.agent.auto_review import Verdict, approval_record
            state.metadata["tool_approvals"] = {"c1": approval_record(state, request, gateway,
                                                                      Verdict("allow", "", "verdict"), {})}
            self.assertEqual(gateway.action(state, "c1", "run_command", arguments), "deny")

    def test_calls_already_allowed_are_not_reviewed(self):
        cases = {
            "--auto-approve": ["--auto-approve"],
            "explicit allow": ["--tool-policy", self.policy_file({"default": "allow", "tools": {"run_command": "allow"}})],
            "matching allow rule": ["--tool-policy", self.policy_file({"default": "allow", "tools": {"run_command": {
                "default": "ask", "rules": [{"action": "allow", "match": {"argv_exact": PRINT}}]}}})],
        }
        for index, (label, extra) in enumerate(cases.items()):
            with self.subTest(case=label):
                never = Reviewer(AssertionError("an allowed call must not be reviewed"))
                model = Script([lambda messages: {"tool_calls": [write_call(self.root, "w1", f"f{index}.txt", "x")]},
                                {"tool_calls": [tool_call("c1", "run_command", {"argv": PRINT})]}, {"content": "done"}])
                code, _, stderr = self.run_cli(["--mode", "full", "--auto-review", *extra, "--session", f"a{index}",
                                                "go"], model, never)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(never.seen, [])                   # neither the write nor the command
                self.assertTrue(self.results(f"a{index}")["c1"]["ok"])
                self.assertNotIn(METADATA_KEY, self.state(f"a{index}").metadata)


class FallbackTests(Offline):
    """AC07: after 3 denials in a row or 20 in a session, a person decides again (or the run stops)."""

    def commands(self, *names):
        return [{"tool_calls": [tool_call(f"c{i}", "run_command", {"argv": marker_command(name)})]}
                for i, name in enumerate(names, 1)]

    def test_three_denials_in_a_row_stop_a_run_without_a_person(self):
        reviewer = Reviewer(deny("not what the user asked"))
        steps = self.commands("one.txt")
        steps.append({"tool_calls": [tool_call("c2", "run_command", {"argv": ["rm", "-rf", str(self.root)]})]})
        steps += [{"tool_calls": [tool_call(f"c{i}", "run_command", {"argv": marker_command(f"{i}.txt")})]}
                  for i in (3, 4)]
        code, stdout, stderr = self.run_cli(["--mode", "full", "--auto-review", "--session", "f", "go"],
                                            Script(steps), reviewer)
        self.assertEqual(code, 1)
        # c2 was refused by the critical-path guard: never reviewed, so c4 is the third denial in a row.
        self.assertEqual(len(reviewer.seen), 3)
        state = self.state("f")
        self.assertEqual(state.status, "awaiting_approval")
        self.assertEqual(state.metadata["approval_request"]["call_id"], "c4")
        self.assertIn("auto-review paused: the reviewer denied 3 tool calls in a row", state.error)
        self.assertIn("not what the user asked", state.error)
        self.assertIn("auto-review paused", stdout)               # "Agent error: ..." explains the stop
        self.assertIn("Note: auto-review paused", stderr)
        self.assertEqual(state.metadata[METADATA_KEY]["consecutive_denials"], 3)
        self.assertNotIn("c4", state.metadata.get("tool_approvals", {}))
        for name in ("one.txt", "3.txt", "4.txt"):
            self.assertFalse((self.root / name).exists())
        # A person approves the exact call; the resumed run (a new process) keeps auto-review paused.
        request = state.metadata["approval_request"]
        code, _, err = self.run_cli(["--session", "f", "--approve-tool", "c4", "--approval-digest",
                                     request["request_digest"]], Script([]))
        self.assertEqual(code, 0, err)
        again = Reviewer(AssertionError("paused: the reviewer must not be asked again"))
        code, _, err = self.run_cli(["--mode", "full", "--auto-review", "--session", "f", "--resume"],
                                    Script([{"tool_calls": [tool_call("c5", "run_command",
                                                                      {"argv": marker_command("five.txt")})]}]), again)
        self.assertEqual(code, 1, err)
        self.assertTrue((self.root / "4.txt").exists())          # the approved call ran
        self.assertEqual(again.seen, [])
        state = self.state("f")
        self.assertEqual((state.status, state.metadata["approval_request"]["call_id"]), ("awaiting_approval", "c5"))
        self.assertFalse((self.root / "five.txt").exists())

    def test_three_denials_in_a_row_ask_the_user_in_chat(self):
        reviewer = Reviewer(deny("outside the request"))
        steps = self.commands("one.txt", "two.txt", "three.txt", "four.txt") + [{"content": "done"}]
        prompts = []

        def answer(value):
            def respond(prompt=""):
                prompts.append(prompt)
                return value
            return respond

        out, err = io.StringIO(), io.StringIO()
        lines = iter(["make the markers", answer("y"), answer("n"), "/exit"])

        def read(prompt=""):
            item = next(lines)
            return item(prompt) if callable(item) else item

        with patch("builtins.input", side_effect=read), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), "--db", str(self.db), "--no-main-agent", "--mode", "full",
                         "--auto-review", "--session", "chat"], model_factory=lambda args: Script(steps),
                        reviewer_factory=lambda args: reviewer)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(out.getvalue().count("Approval required: run_command"), 2)
        self.assertEqual(len(prompts), 2)
        self.assertEqual(len(reviewer.seen), 3)                   # c4 went straight to the user
        results = self.results("chat")
        self.assertEqual([results[c]["ok"] for c in ("c1", "c2", "c3", "c4")], [False, False, True, False])
        self.assertTrue((self.root / "three.txt").exists())       # the user approved c3
        self.assertFalse((self.root / "four.txt").exists())       # and denied c4
        # Each approval says why auto-review asks: the trip (with the last verdict), then the pause.
        reasons = [line.strip() for line in out.getvalue().splitlines() if line.strip().startswith("reason:")]
        self.assertEqual(len(reasons), 2, out.getvalue())
        self.assertIn("auto-review paused: the reviewer denied 3 tool calls in a row", reasons[0])
        self.assertIn("outside the request", reasons[0])
        self.assertIn("auto-review paused", reasons[1])
        self.assertNotIn("Note: auto-review paused", err.getvalue())   # not repeated on stderr in chat

    def test_tui_and_web_get_the_reason_beside_the_approval(self):
        # TUI/Web render "notice" events as text next to the approval (like the apply_patch diff).
        from baseagent.chat import ChatSession
        reviewer = Reviewer(deny("outside the request"))
        self.run_cli(["--mode", "full", "--auto-review", "--session", "n", "go"],
                     Script(self.commands("1.txt", "2.txt", "3.txt")), reviewer)
        state = self.state("n")
        self.assertIn("auto-review paused", state.metadata["approval_request"]["auto_review"])
        chat = ChatSession(run_turn=None, store=SessionStore(self.db), workspace=None, session_id="n",
                           status_events=False)
        view = chat.root_approval(state)
        self.assertEqual(view["review"], state.metadata["approval_request"]["auto_review"])
        chat._publish_approval(view)
        events = [(item.kind, item.data) for item in chat.events.after(0)]
        self.assertEqual(events[0], ("notice", {"stream": "out", "text": view["review"]}))
        self.assertEqual(events[1][0], "approval_requested")
        self.assertEqual(events[1][1]["review"], view["review"])

    def test_worker_call_goes_to_the_user_with_the_reason(self):
        from test_main_agent import Duplex, delegate, feed
        reviewer = Reviewer(deny("outside the request"))
        asked = []

        def respond(prompt):
            asked.append(prompt)
            return "y"

        model = Duplex(main=[delegate("d1", "run the three commands", allow_writes=True), {"content": "已派出 w1。"}],
                       worker=[*self.commands("w1.txt", "w2.txt", "w3.txt"), {"content": "finished"}])
        out, err = io.StringIO(), io.StringIO()
        with patch("builtins.input", side_effect=feed(["make three markers", "/wait", "/wait", "/exit"],
                                                     approvals=[respond])), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), "--db", str(self.db), "--mode", "full", "--auto-review",
                         "--session", "wm"], model_factory=lambda args: model, reviewer_factory=lambda args: reviewer)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(asked), 1)                           # only the third call reached the user
        self.assertIn("requested by: subagent w1", out.getvalue())
        self.assertIn("reason: auto-review paused: the reviewer denied 3 tool calls in a row", out.getvalue())
        self.assertEqual(len(reviewer.seen), 3)
        self.assertEqual([(self.root / name).exists() for name in ("w1.txt", "w2.txt", "w3.txt")],
                         [False, False, True])
        self.assertEqual(reviewer.payloads()[0]["user_messages"], ["make three markers"])

    def test_twenty_denials_in_a_session_pause_auto_review(self):
        # read_file asks (tool policy), so 39 cheap calls; the reviewer alternates deny/allow (never 3 in a row).
        policy = self.policy_file({"default": "allow", "tools": {"read_file": "ask"}})
        reviewer = Reviewer(*[deny("no") if i % 2 == 0 else ALLOW for i in range(39)])
        steps = [{"tool_calls": [tool_call(f"r{i}", "read_file", {"path": f"p{i}.txt"})]} for i in range(1, 40)]
        code, _, stderr = self.run_cli(["--auto-review", "--tool-policy", policy, "--max-steps", "60",
                                        "--max-model-calls", "60", "--max-tool-calls", "60", "--session", "t", "read"],
                                       Script(steps), reviewer)
        self.assertEqual(code, 1, stderr)
        self.assertEqual(len(reviewer.seen), 39)
        state = self.state("t")
        self.assertEqual(state.status, "awaiting_approval")
        self.assertEqual(state.metadata["approval_request"]["call_id"], "r39")
        self.assertIn("denied 20 tool calls in this session", state.error)
        self.assertEqual(state.metadata[METADATA_KEY]["denials"], 20)
        self.assertEqual(state.metadata[METADATA_KEY]["allowed"], 19)

    def test_counters_unit(self):
        model = Reviewer(*[deny("no"), ALLOW] * 19 + [deny("no")])
        paused = []
        reviewer = AutoReviewer(lambda: model, on_pause=paused.append)
        state = State(session_id="s", turn_id="t")
        verdicts = [reviewer.review(state, "run_command", "{}") for _ in range(39)]
        self.assertEqual([v.decision for v in verdicts[:38]], ["deny", "allow"] * 19)
        self.assertEqual(verdicts[38].decision, "ask")
        self.assertEqual(len(paused), 1)
        self.assertEqual(reviewer.review(state, "run_command", "{}").kind, "paused")   # no further model call
        self.assertEqual(len(model.seen), 39)
        # Workers count toward their main session: a fresh worker state shares the paused counters.
        worker = State(session_id="s-w1", turn_id="t", metadata={"main_session": "s", "session_mode": "worker"})
        self.assertEqual(reviewer.review(worker, "run_command", "{}").decision, "ask")
        self.assertEqual(len(model.seen), 39)


class HarnessKnightTests(Offline):
    """AC08: with --harness-url only HarnessKnight reviews; the built-in reviewer stays off."""

    def test_harness_url_turns_the_builtin_reviewer_off(self):
        for decision, status in (("ALLOW", "awaiting_approval"), ("REVIEW", "awaiting_approval"), ("BLOCK", "completed")):
            with self.subTest(decision=decision):
                calls = []

                class Transport:
                    def __init__(self, base_url, token=None):
                        pass

                    def evaluate(self, event, key, timeout):
                        calls.append(event["event_type"])
                        return {"decision": decision if event["event_type"] == "tool.call.before" else "ALLOW"}

                never = Reviewer(AssertionError("the built-in reviewer must not decide with HarnessKnight on"))
                model = Script([{"tool_calls": [tool_call("c1", "run_command", {"argv": marker_command("hk.txt")})]},
                                {"content": "done"}])
                session = "hk-" + decision.lower()
                with patch("baseagent.middleware.harnessknight.HttpTransport", Transport):
                    code, _, stderr = self.run_cli(["--mode", "full", "--auto-review", "--harness-url", "http://hk.test",
                                                    "--session", session, "go"], model, never)
                self.assertEqual(never.seen, [])
                self.assertIn(AUTO_REVIEW_HK_NOTE, stderr)
                self.assertNotIn(AUTO_REVIEW_NOTE, stderr)
                self.assertIn("tool.call.before", calls)
                state = self.state(session)
                self.assertEqual(state.status, status)
                self.assertNotIn(METADATA_KEY, state.metadata)
                self.assertNotIn("auto_review", self.configs[session])
                self.assertFalse((self.root / "hk.txt").exists())


class UserWordsTests(Offline):
    def test_only_the_users_own_words(self):
        from baseagent.tools.jobs import NOTICE_HEADER
        messages = [
            {"role": "system", "content": "SYSTEM_MARK"},
            {"role": "user", "content": "first task"},
            {"role": "assistant", "content": "ASSISTANT_MARK"},
            {"role": "tool", "tool_call_id": "x", "content": "TOOL_MARK"},
            {"role": "user", "content": f"{PUSH_HEADER}\n{{\"task_id\": \"w1\"}}"},
            {"role": "user", "content": f"{PUSH_HEADER}\n{{\"task_id\": \"w1\"}}\n{USER_HEADER}\nsecond turn"},
            {"role": "user", "content": f"{PUSH_HEADER}\n{{\"x\": 1}}\n\n{STEER_HEADER}\nalso keep tests green"},
            {"role": "user", "content": f"{INBOX_HEADER}\nLEAD_MARK"},
            {"role": "user", "content": f"{NOTICE_HEADER}\nJOB_MARK"},
        ]
        self.assertEqual(user_words(messages), ["first task", "second turn", "also keep tests green"])

    def test_worker_reads_its_main_session(self):
        main_state = State(session_id="m", messages=[{"role": "system", "content": "s"},
                                                    {"role": "user", "content": "the user's request"}])
        store = SimpleNamespace(load=lambda session_id: main_state if session_id == "m" else None)
        worker = State(session_id="m-w1", metadata={"main_session": "m", "session_mode": "worker"},
                       messages=[{"role": "user", "content": "TASK_FROM_MAIN_AGENT"}])
        payload = json.loads(AutoReviewer(lambda: None, store=store).request_messages(worker, "t", "{}")[1]["content"])
        self.assertEqual(payload["user_messages"], ["the user's request"])
        # Without a store the worker's task (main-agent text) is still never sent.
        payload = json.loads(AutoReviewer(lambda: None).request_messages(worker, "t", "{}")[1]["content"])
        self.assertEqual(payload["user_messages"], [])
        # A named subtask node shares the root's session id; its prompt is the parent model's text.
        node = State(session_id="m", metadata={"delegate_version": 1},
                     messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "NODE_PROMPT"}])
        payload = json.loads(AutoReviewer(lambda: None, store=store).request_messages(node, "t", "{}")[1]["content"])
        self.assertEqual(payload["user_messages"], ["the user's request"])


if __name__ == "__main__":
    unittest.main()
